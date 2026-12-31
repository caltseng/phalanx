// phalanx-server is explicitly selected by the existing deployment supervisor.
package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/caltseng/phalanx/server/internal/application"
	"github.com/caltseng/phalanx/server/internal/cloudtasks"
	"github.com/caltseng/phalanx/server/internal/httpapi"
	"github.com/caltseng/phalanx/server/internal/postgres"
	"github.com/caltseng/phalanx/server/internal/sqlite"
	"github.com/caltseng/phalanx/server/internal/storage"
)

var revision = "unversioned"

type configuration struct {
	database, owner, runner, assets, host string
	boardRevision                         string
	forwardedAllowIPs                     string
	home                                  *string
	port                                  int
	localBoard                            bool
	storage, postgresDSN                  string
	pgMaxConnections                      int
	container                             bool
	google                                *httpapi.GoogleSignIn
	googleIntake                          *httpapi.GoogleIntake
	maintenance                           *maintenanceSettings
}

type maintenanceSettings struct {
	audience, queue string
	task, scheduler httpapi.GoogleIdentity
	auditEpoch      int64 // positive enables external maintenance instead of local loops
}

var maintenanceNames = []string{"PHALANX_MAINTENANCE_AUDIENCE", "PHALANX_MAINTENANCE_QUEUE",
	"PHALANX_MAINTENANCE_TASK_IDENTITY", "PHALANX_MAINTENANCE_SCHEDULER_IDENTITY"}

var (
	cloudQueue     = regexp.MustCompile(`^projects/([a-z][a-z0-9-]{4,28}[a-z0-9])/locations/[a-z][a-z0-9-]*[a-z0-9]/queues/[A-Za-z0-9-]{1,100}$`)
	serviceAccount = regexp.MustCompile(`^[a-z][a-z0-9-]{4,28}[a-z0-9]@([a-z][a-z0-9-]{4,28}[a-z0-9])\.iam\.gserviceaccount\.com$`)
	runOrigin      = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\.run\.app$`)
)

// configureMaintenance is off unless PHALANX_MAINTENANCE_RECEIVER=1, and then
// requires every setting; any setting without the switch is a partial configuration.
func configureMaintenance(getenv func(string) string, container bool) (*maintenanceSettings, error) {
	var external bool
	switch getenv("PHALANX_MAINTENANCE_MODE") {
	case "", "receiver-only":
	case "external":
		external = true
	default:
		return nil, errors.New("PHALANX_MAINTENANCE_MODE must be receiver-only or external")
	}
	epoch := getenv("PHALANX_MAINTENANCE_AUDIT_EPOCH")
	if !external && epoch != "" {
		return nil, errors.New("PHALANX_MAINTENANCE_AUDIT_EPOCH requires external maintenance mode")
	}
	switch getenv("PHALANX_MAINTENANCE_RECEIVER") {
	case "", "0":
		if getenv("PHALANX_MAINTENANCE_MODE") != "" {
			return nil, errors.New("PHALANX_MAINTENANCE_MODE requires PHALANX_MAINTENANCE_RECEIVER=1")
		}
		for _, name := range maintenanceNames {
			if getenv(name) != "" {
				return nil, errors.New(name + " requires PHALANX_MAINTENANCE_RECEIVER=1")
			}
		}
		return nil, nil
	case "1":
	default:
		return nil, errors.New("PHALANX_MAINTENANCE_RECEIVER must be 1 to enable the maintenance receiver, or 0 or unset")
	}
	if !container {
		return nil, errors.New("The maintenance receiver requires container listen mode with PostgreSQL storage")
	}
	for _, name := range maintenanceNames {
		if getenv(name) == "" {
			return nil, errors.New("The maintenance receiver requires all of " + strings.Join(maintenanceNames, ", "))
		}
	}
	audience := getenv("PHALANX_MAINTENANCE_AUDIENCE")
	origin, err := url.Parse(audience)
	if err != nil || origin.Scheme != "https" || !runOrigin.MatchString(origin.Host) || origin.String() != "https://"+origin.Host {
		return nil, errors.New("PHALANX_MAINTENANCE_AUDIENCE must be the canonical https://<service>.run.app origin")
	}
	queue := cloudQueue.FindStringSubmatch(getenv("PHALANX_MAINTENANCE_QUEUE"))
	if queue == nil {
		return nil, errors.New("PHALANX_MAINTENANCE_QUEUE must be projects/<project>/locations/<location>/queues/<queue>")
	}
	settings := &maintenanceSettings{audience: audience, queue: queue[0]}
	if external {
		settings.auditEpoch, err = strconv.ParseInt(epoch, 10, 64)
		if err != nil || settings.auditEpoch <= 0 {
			return nil, errors.New("External maintenance requires a positive PHALANX_MAINTENANCE_AUDIT_EPOCH")
		}
	}
	for _, identity := range []struct {
		name   string
		target *httpapi.GoogleIdentity
	}{{"PHALANX_MAINTENANCE_TASK_IDENTITY", &settings.task}, {"PHALANX_MAINTENANCE_SCHEDULER_IDENTITY", &settings.scheduler}} {
		email, subject, _ := strings.Cut(getenv(identity.name), "=")
		account := serviceAccount.FindStringSubmatch(email)
		if account == nil || account[1] != queue[1] || !httpapi.ValidSubject(subject) {
			return nil, errors.New(identity.name + " must be a same-project service account as email=google-subject")
		}
		*identity.target = httpapi.GoogleIdentity{Email: email, Subject: subject}
	}
	if settings.task.Email == settings.scheduler.Email || settings.task.Subject == settings.scheduler.Subject {
		return nil, errors.New("PHALANX_MAINTENANCE_TASK_IDENTITY and PHALANX_MAINTENANCE_SCHEDULER_IDENTITY must be separate identities")
	}
	return settings, nil
}

var googleSettings = []string{"PHALANX_GOOGLE_CLIENT_ID", "PHALANX_GOOGLE_CLIENT_SECRET",
	"PHALANX_GOOGLE_REDIRECT_URL", "PHALANX_GOOGLE_ALLOWED_EMAILS", "PHALANX_SESSION_SECRET"}

// configureGoogle enables Scribe Google sign-in only when every setting is present.
func configureGoogle(getenv func(string) string, validToken *regexp.Regexp, tokens ...string) (*httpapi.GoogleSignIn, error) {
	present := 0
	for _, name := range googleSettings {
		if getenv(name) != "" {
			present++
		}
	}
	if present == 0 {
		if getenv("PHALANX_GOOGLE_VIEWER_EMAILS") != "" {
			return nil, errors.New("PHALANX_GOOGLE_VIEWER_EMAILS requires Google sign-in: set all of " + strings.Join(googleSettings, ", "))
		}
		return nil, nil
	}
	if present != len(googleSettings) {
		return nil, errors.New("Google sign-in requires all of " + strings.Join(googleSettings, ", "))
	}
	redirect, err := url.Parse(getenv("PHALANX_GOOGLE_REDIRECT_URL"))
	loopback := err == nil && redirect.Scheme == "http" && (redirect.Hostname() == "localhost" ||
		net.ParseIP(redirect.Hostname()) != nil && net.ParseIP(redirect.Hostname()).IsLoopback())
	if err != nil || (redirect.Scheme != "https" && !loopback) || redirect.Host == "" ||
		redirect.Path != "/operator/auth/google/callback" || redirect.RawQuery != "" || redirect.Fragment != "" || redirect.User != nil {
		return nil, errors.New("PHALANX_GOOGLE_REDIRECT_URL must be an https (or loopback http) URL ending in /operator/auth/google/callback")
	}
	secret := getenv("PHALANX_SESSION_SECRET")
	if !validToken.MatchString(secret) {
		return nil, errors.New("PHALANX_SESSION_SECRET requires at least 32 URL-safe characters")
	}
	for _, token := range tokens {
		if secret == token {
			return nil, errors.New("PHALANX_SESSION_SECRET must differ from the owner and runner tokens")
		}
	}
	allowed, subjects := map[string]bool{}, map[string]string{}
	if err := parseGoogleEmails(getenv("PHALANX_GOOGLE_ALLOWED_EMAILS"), "PHALANX_GOOGLE_ALLOWED_EMAILS", allowed, subjects); err != nil {
		return nil, err
	}
	if len(allowed) == 0 {
		return nil, errors.New("PHALANX_GOOGLE_ALLOWED_EMAILS must name at least one email address")
	}
	viewers := map[string]bool{}
	if err := parseGoogleEmails(getenv("PHALANX_GOOGLE_VIEWER_EMAILS"), "PHALANX_GOOGLE_VIEWER_EMAILS", viewers, subjects); err != nil {
		return nil, err
	}
	for email := range viewers {
		if allowed[email] {
			return nil, errors.New("PHALANX_GOOGLE_VIEWER_EMAILS must not repeat an email from PHALANX_GOOGLE_ALLOWED_EMAILS")
		}
	}
	return &httpapi.GoogleSignIn{ClientID: getenv("PHALANX_GOOGLE_CLIENT_ID"),
		ClientSecret: getenv("PHALANX_GOOGLE_CLIENT_SECRET"), RedirectURL: redirect.String(),
		Allowed: allowed, Viewers: viewers, Subjects: subjects, SessionSecret: []byte(secret)}, nil
}

// configureGoogleIntake enables Google access-token intake only when both settings are present.
func configureGoogleIntake(getenv func(string) string) (*httpapi.GoogleIntake, error) {
	clientID, emails := getenv("PHALANX_GOOGLE_INTAKE_CLIENT_ID"), getenv("PHALANX_GOOGLE_INTAKE_EMAILS")
	if clientID == "" && emails == "" {
		return nil, nil
	}
	if clientID == "" || emails == "" {
		return nil, errors.New("Google intake requires both PHALANX_GOOGLE_INTAKE_CLIENT_ID and PHALANX_GOOGLE_INTAKE_EMAILS")
	}
	if len(clientID) > 255 || strings.ContainsAny(clientID, " \t\r\n,") {
		return nil, errors.New("PHALANX_GOOGLE_INTAKE_CLIENT_ID must be one Google OAuth client ID")
	}
	allowed, subjects := map[string]bool{}, map[string]string{}
	if err := parseGoogleEmails(emails, "PHALANX_GOOGLE_INTAKE_EMAILS", allowed, subjects); err != nil {
		return nil, err
	}
	if len(allowed) == 0 {
		return nil, errors.New("PHALANX_GOOGLE_INTAKE_EMAILS must name at least one email address")
	}
	return &httpapi.GoogleIntake{ClientID: clientID, Allowed: allowed, Subjects: subjects}, nil
}

// parseGoogleEmails adds comma-separated email or email=google-subject entries to emails
// and their pins to subjects.
func parseGoogleEmails(value, name string, emails map[string]bool, subjects map[string]string) error {
	for _, raw := range strings.Split(value, ",") {
		entry := strings.TrimSpace(raw)
		if entry == "" {
			continue
		}
		// An entry may pin the account's Google subject as email=sub; domains never contain '='.
		email, subject, pinned := entry, "", false
		if at := strings.Index(entry, "@"); at >= 0 {
			if eq := strings.Index(entry[at:], "="); eq >= 0 {
				email, subject, pinned = entry[:at+eq], entry[at+eq+1:], true
			}
		}
		email = strings.ToLower(email)
		if local, domain, found := strings.Cut(email, "@"); !found || local == "" || domain == "" || strings.ContainsAny(email, " \t\n") ||
			pinned && !httpapi.ValidSubject(subject) {
			return errors.New(name + " must be comma-separated email addresses, each optionally email=google-subject")
		}
		emails[email] = true
		if pinned {
			subjects[email] = subject
		}
	}
	return nil
}

func configureStorage(config *configuration, lookup func(string) (string, bool)) error {
	getenv := func(key string) string { value, _ := lookup(key); return value }
	config.database = getenv("PHALANX_DB")
	config.storage = getenv("PHALANX_STORAGE")
	if config.storage == "" {
		config.storage = "sqlite"
	}
	config.postgresDSN = getenv("PHALANX_POSTGRES_DSN")
	config.pgMaxConnections = postgres.DefaultMaxConnections
	switch config.storage {
	case "sqlite":
		if err := sqliteConflict(getenv); err != nil {
			return err
		}
		if !filepath.IsAbs(config.database) {
			return errors.New("Server requires an explicit absolute PHALANX_DB")
		}
	case "postgres":
		if config.database != "" {
			return errors.New("PHALANX_DB conflicts with PostgreSQL storage selection")
		}
		if config.postgresDSN == "" {
			return errors.New("PostgreSQL storage requires PHALANX_POSTGRES_DSN")
		}
		if value, present := lookup("PHALANX_PG_MAX_CONNECTIONS"); present {
			cap, err := strconv.Atoi(value)
			if err != nil || cap < 1 {
				return errors.New("PHALANX_PG_MAX_CONNECTIONS must be a positive integer")
			}
			config.pgMaxConnections = cap
		}
	default:
		return errors.New("PHALANX_STORAGE must be sqlite or postgres")
	}
	return nil
}

func checkStorage(lookup func(string) (string, bool)) error {
	var config configuration
	if err := configureStorage(&config, lookup); err != nil {
		return err
	}
	if config.storage == "sqlite" {
		info, err := os.Stat(config.database)
		if err != nil || !info.Mode().IsRegular() {
			return errors.New("Recorded absolute PHALANX_DB must exist as a regular file; check never initializes it")
		}
	}
	return nil
}

func configure(host string, port int, assets string, lookup func(string) (string, bool)) (configuration, error) {
	getenv := func(key string) string { value, _ := lookup(key); return value }
	config := configuration{host: host, port: port, assets: assets,
		owner: getenv("PHALANX_OWNER_TOKEN"), runner: getenv("PHALANX_RUNNER_TOKEN"),
		forwardedAllowIPs: "127.0.0.1"}
	if err := configureStorage(&config, lookup); err != nil {
		return config, err
	}
	if value, present := lookup("FORWARDED_ALLOW_IPS"); present {
		config.forwardedAllowIPs = value
	}
	switch getenv("PHALANX_LISTEN_MODE") {
	case "", "local":
		if host != "127.0.0.1" && host != "::1" && host != "localhost" {
			return config, errors.New("Server host must be loopback; retain the existing TLS proxy")
		}
	case "container":
		config.container = true
		if config.storage != "postgres" {
			return config, errors.New("Container listen mode requires PostgreSQL storage")
		}
		if host != "" || port != 0 {
			return config, errors.New("Container listen mode rejects --host and --port; configure PORT instead")
		}
		config.host, config.port = "0.0.0.0", 8080
		if value, present := lookup("PORT"); present {
			parsed, err := strconv.ParseUint(value, 10, 16)
			if err != nil || parsed == 0 {
				return config, errors.New("PORT must be an integer between 1 and 65535")
			}
			config.port = int(parsed)
		}
	default:
		return config, errors.New("PHALANX_LISTEN_MODE must be local or container")
	}
	if config.port < 1 || config.port > 65535 {
		return config, errors.New("Server port must be between 1 and 65535")
	}
	validToken := regexp.MustCompile(`^[A-Za-z0-9_-]{32,}$`)
	for _, role := range []struct{ name, token string }{{"OWNER", config.owner}, {"RUNNER", config.runner}} {
		if !validToken.MatchString(role.token) {
			return config, fmt.Errorf("PHALANX_%s_TOKEN requires at least 32 URL-safe characters", role.name)
		}
	}
	if config.owner == config.runner {
		return config, errors.New("Owner and runner tokens must be distinct")
	}
	var googleErr error
	if config.google, googleErr = configureGoogle(getenv, validToken, config.owner, config.runner); googleErr != nil {
		return config, googleErr
	}
	if config.googleIntake, googleErr = configureGoogleIntake(getenv); googleErr != nil {
		return config, googleErr
	}
	if config.maintenance, googleErr = configureMaintenance(getenv, config.container); googleErr != nil {
		return config, googleErr
	}
	switch getenv("PHALANX_LOCAL_BOARD") {
	case "", "0":
	case "1":
		if config.container {
			return config, errors.New("Container listen mode refuses trusted-local board authority")
		}
		config.localBoard = true
	default:
		return config, errors.New("PHALANX_LOCAL_BOARD must be 1 to open the local board, or 0 or unset")
	}
	var err error
	config.home, err = configuredHome(getenv("PHALANX_HOME"), lookup)
	if err != nil {
		return config, fmt.Errorf("Cannot resolve PHALANX_HOME: %w", err)
	}
	if !filepath.IsAbs(assets) {
		return config, errors.New("Server requires an absolute packaged assets directory")
	}
	digest := sha256.New()
	for _, name := range requiredScribeAssets {
		info, err := os.Stat(filepath.Join(assets, name))
		if err != nil || !info.Mode().IsRegular() {
			return config, fmt.Errorf("Missing packaged Scribe asset: %s", name)
		}
		content, err := os.ReadFile(filepath.Join(assets, name))
		if err != nil {
			return config, fmt.Errorf("Read packaged Scribe asset %s: %w", name, err)
		}
		fmt.Fprintf(digest, "%s:%d:", name, len(content))
		digest.Write(content)
	}
	config.boardRevision = fmt.Sprintf("%x", digest.Sum(nil))
	return config, nil
}

var requiredScribeAssets = [...]string{
	"operator-board.html", "operator-board.js", "operator-board.css", "operator-helpers.js",
	"operator-format.js", "operator-rows.js", "operator-detail.js",
	"operator-http.js", "operator-markdown.js", "operator-shell.js", "phalanx-brand.svg",
}

func main() {
	host := flag.String("host", "", "existing supervisor's loopback bind host")
	port := flag.Int("port", 0, "existing supervisor's port")
	assets := flag.String("assets", "", "absolute versioned package assets directory")
	version := flag.Bool("version", false, "print credential-free build identity and exit")
	check := flag.Bool("check-storage", false, "validate storage settings without opening the store or starting the server")
	flag.Parse()
	if os.Getenv("PHALANX_LISTEN_MODE") == "container" {
		flag.Visit(func(f *flag.Flag) {
			if f.Name == "host" || f.Name == "port" {
				slog.Error("Container listen mode rejects explicit --host and --port")
				os.Exit(1)
			}
		})
	}
	if flag.NArg() != 0 {
		if flag.NFlag() != 0 {
			slog.Error("Administration commands take no flags; " + adminUsage)
			os.Exit(1)
		}
		if err := runAdmin(flag.Args(), os.Getenv, os.Stdout); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	if *version {
		if err := json.NewEncoder(os.Stdout).Encode(map[string]any{
			"revision": revision, "go": runtime.Version(), "os": runtime.GOOS, "arch": runtime.GOARCH,
			"schema": sqlite.SchemaVersion, "application_id": sqlite.ApplicationID,
		}); err != nil {
			slog.Error("Cannot write build identity", "error", err)
			os.Exit(1)
		}
		return
	}
	if *check {
		if err := checkStorage(os.LookupEnv); err != nil {
			slog.Error("Storage check failed", "error", err)
			os.Exit(1)
		}
		return
	}
	config, err := configure(*host, *port, *assets, os.LookupEnv)
	if err == nil {
		err = foregroundPriority()
	}
	if err == nil {
		ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		defer stop()
		err = serve(ctx, config, maintenanceDependencies{})
	}
	if err != nil {
		slog.Error("Phalanx server failed", "error", err)
		os.Exit(1)
	}
}

type maintenanceDependencies struct {
	clock      func() time.Time
	keyClient  *http.Client
	dispatcher application.WakeDispatcher
}

func (d maintenanceDependencies) receiver(settings *maintenanceSettings) *httpapi.MaintenanceReceiver {
	dispatcher := d.dispatcher
	if dispatcher == nil {
		dispatcher = &cloudtasks.Dispatcher{Queue: settings.queue, Audience: settings.audience,
			Target: settings.audience + httpapi.MaintenancePath, ServiceAccount: settings.task.Email}
	}
	return &httpapi.MaintenanceReceiver{Audience: settings.audience, Queue: settings.queue,
		Task: settings.task, Scheduler: settings.scheduler, Keys: &httpapi.GoogleKeys{Client: d.keyClient, Now: d.clock},
		External: settings.auditEpoch > 0, Dispatcher: dispatcher}
}

func serve(ctx context.Context, config configuration, deps maintenanceDependencies) (result error) {
	var store interface {
		storage.Store
		Close() error
	}
	var err error
	if config.storage == "postgres" {
		if config.container {
			store, err = postgres.OpenContainer(ctx, config.postgresDSN, config.pgMaxConnections)
		} else {
			store, err = postgres.Open(ctx, config.postgresDSN, config.pgMaxConnections)
		}
	} else {
		lock, lockErr := sqlite.Lock(config.database)
		if lockErr != nil {
			return fmt.Errorf("Cannot acquire sole server ownership: %w", lockErr)
		}
		defer func() { result = errors.Join(result, lock.Close()) }()
		store, err = sqlite.Open(config.database)
	}
	if err != nil {
		return err
	}
	defer func() {
		if config.container {
			closed := make(chan error, 1)
			go func() { closed <- store.Close() }()
			select {
			case err := <-closed:
				result = errors.Join(result, err)
			case <-time.After(time.Second):
				result = errors.Join(result, errors.New("PostgreSQL pool close exceeded container shutdown budget"))
			}
		} else {
			result = errors.Join(result, store.Close())
		}
	}()
	app := application.New(store)
	settings := config.maintenance
	external := settings != nil && settings.auditEpoch > 0
	if external {
		if deps.clock != nil {
			app.Clock = deps.clock
		}
		err = app.StartMaintenanceReconciliation(ctx, settings.auditEpoch)
	} else {
		err = app.StartReconciliation(ctx)
	}
	if err != nil {
		return err
	}
	listener, err := net.Listen("tcp", net.JoinHostPort(config.host, strconv.Itoa(config.port)))
	if err != nil {
		return err
	}
	handler := &httpapi.Handler{App: app, Owner: config.owner, Runner: config.runner,
		Logger: slog.Default(), Home: config.home, LocalBoard: config.localBoard, AssetsDirectory: config.assets, Google: config.google,
		GoogleIntake: config.googleIntake, BoardRevision: config.boardRevision}
	if settings != nil {
		handler.Maintenance = deps.receiver(settings)
		if external {
			handler.Maintenance.HintStartup()
		}
	}
	server := &http.Server{
		Handler:           httpapi.ProxyHeaders(handler, config.forwardedAllowIPs),
		ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout:       5 * time.Second,
	}
	jobsContext, stopJobs := context.WithCancel(context.Background())
	operations, cancelOperations := context.WithCancel(context.Background())
	defer cancelOperations()
	if config.container {
		handler.Operations, handler.Admission = operations, jobsContext
	}
	jobsDone := make(chan struct{})
	go func() {
		defer close(jobsDone)
		if external {
			return
		}
		if config.container {
			app.RunBackgroundOperations(jobsContext, operations, slog.Default())
		} else {
			app.RunBackground(jobsContext, slog.Default())
		}
	}()
	done := startServing(server, listener)
	if config.container {
		select {
		case <-ctx.Done():
		case err = <-done:
		}
		stopJobs()
		return errors.Join(ignoreClosed(err), shutdownContainer(server, jobsDone, cancelOperations))
	}
	defer func() {
		result = errors.Join(result, server.Shutdown(context.Background()))
		stopJobs()
		<-jobsDone
	}()
	select {
	case err := <-done:
		return err
	case <-ctx.Done():
		// Keep the OS lock until dispatched HTTP work and durable batches drain.
		// No new operation/drain deadline or success for unknown commits is added.
		err := server.Shutdown(context.Background())
		return errors.Join(err, ignoreClosed(<-done))
	}
}

func startServing(server *http.Server, listener net.Listener) <-chan error {
	done := make(chan error, 1)
	go func() { done <- server.Serve(listener) }()
	slog.Info("Phalanx Go server listening", "revision", revision, "address", listener.Addr().String())
	return done
}

func shutdownContainer(server *http.Server, jobsDone <-chan struct{}, cancelOperations context.CancelFunc) error {
	drain, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()
	err := server.Shutdown(drain)
	select {
	case <-jobsDone:
	case <-drain.Done():
		err = errors.Join(err, drain.Err())
	}
	cancelOperations()
	// Shutdown alone does not close active connections or cancel detached work.
	return errors.Join(err, server.Close())
}

func ignoreClosed(err error) error {
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}
