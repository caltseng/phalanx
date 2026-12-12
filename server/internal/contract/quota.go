package contract

import (
	_ "embed"
	"encoding/json"
	"math"
	"strconv"
	"time"
)

// MaxQuotaBuckets bounds one provider quota observation.
const MaxQuotaBuckets = 32

//go:embed quota_sources/verified.json
var quotaSourcesJSON []byte

var verifiedQuotaSources = loadQuotaSources()

func loadQuotaSources() map[string]string {
	var adapters map[string]struct {
		Provider string `json:"provider"`
		Source   string `json:"source"`
	}
	if err := json.Unmarshal(quotaSourcesJSON, &adapters); err != nil {
		panic(err)
	}
	sources := make(map[string]string, len(adapters))
	for _, adapter := range adapters {
		sources[adapter.Source] = adapter.Provider
	}
	return sources
}

// QuotaBucket is one provider-reported quota window or entitlement. Missing values stay
// null: Phalanx never estimates a remaining amount a provider did not report.
type QuotaBucket struct {
	ID               string       `json:"id"`
	Label            *string      `json:"label"`
	UsedPercent      *json.Number `json:"used_percent"`
	RemainingPercent *json.Number `json:"remaining_percent"`
	Used             *json.Number `json:"used"`
	Entitlement      *json.Number `json:"entitlement"`
	Unlimited        bool         `json:"unlimited"`
	WindowMinutes    *json.Number `json:"window_minutes"`
	ResetsAt         *Timestamp   `json:"resets_at"`
	LimitReached     *string      `json:"limit_reached"`
}

// QuotaSnapshot is a Captain's provider quota observation for its own runtime and account.
type QuotaSnapshot struct {
	Provider      string        `json:"provider"`
	Source        string        `json:"source"`
	SourceVersion *string       `json:"source_version"`
	ObservedAt    Timestamp     `json:"observed_at"`
	Status        string        `json:"status"`
	Reason        *string       `json:"reason"`
	Buckets       []QuotaBucket `json:"buckets"`
}

// MinimumRemaining returns the lowest provider-reported remaining percentage across
// limited buckets, or nil when the observation reports none. complete is false when any
// limited bucket omits its remaining percentage.
func (snapshot QuotaSnapshot) MinimumRemaining() (lowest *float64, bucket *QuotaBucket, complete bool) {
	if snapshot.Status != "observed" {
		return nil, nil, false
	}
	complete = true
	for i := range snapshot.Buckets {
		current := &snapshot.Buckets[i]
		if current.Unlimited {
			continue
		}
		if current.RemainingPercent == nil {
			complete = false
			continue
		}
		value, err := current.RemainingPercent.Float64()
		if err != nil {
			complete = false
			continue
		}
		if lowest == nil || value < *lowest {
			lowest, bucket = &value, current
		}
	}
	return lowest, bucket, complete
}

func (v *validator) percent(value any, at []any) *json.Number {
	if value == nil {
		return nil
	}
	number, ok := value.(json.Number)
	parsed, err := strconv.ParseFloat(string(number), 64)
	if !ok || err != nil || parsed < 0 || parsed > 100 {
		v.issue("Input should be a number from 0 to 100", at)
		return nil
	}
	return &number
}

func (v *validator) quotaBucket(value any, at []any) QuotaBucket {
	body, ok := object(value)
	if !ok {
		v.issues = append(v.issues, modelIssue(at)...)
		return QuotaBucket{}
	}
	result := QuotaBucket{}
	if value, exists := v.required(body, "id", at); exists {
		result.ID = v.text(value, location(at, "id"), true, 1, 200, nil)
	}
	for _, field := range []struct {
		name string
		dest **string
	}{{"label", &result.Label}, {"limit_reached", &result.LimitReached}} {
		if value, exists := body[field.name]; exists && value != nil {
			text := v.text(value, location(at, field.name), true, 1, 200, nil)
			*field.dest = &text
		}
	}
	result.UsedPercent = v.percent(body["used_percent"], location(at, "used_percent"))
	result.RemainingPercent = v.percent(body["remaining_percent"], location(at, "remaining_percent"))
	for _, field := range []struct {
		name string
		dest **json.Number
	}{{"used", &result.Used}, {"entitlement", &result.Entitlement}, {"window_minutes", &result.WindowMinutes}} {
		if value, exists := body[field.name]; exists && value != nil {
			number := v.usageCounter(value, location(at, field.name))
			*field.dest = &number
		}
	}
	if value, exists := body["unlimited"]; exists {
		result.Unlimited = v.boolean(value, location(at, "unlimited"), true)
	}
	if value, exists := body["resets_at"]; exists && value != nil {
		stamp := v.timestamp(value, location(at, "resets_at"))
		result.ResetsAt = &stamp
	}
	v.extras(ObjectKeys(value), []string{"id", "label", "used_percent", "remaining_percent", "used", "entitlement",
		"unlimited", "window_minutes", "resets_at", "limit_reached"}, at)
	if result.Unlimited && result.RemainingPercent != nil {
		v.valueError(at, "An unlimited quota bucket has no remaining percentage")
	} else if result.UsedPercent != nil && result.RemainingPercent != nil {
		used, _ := result.UsedPercent.Float64()
		remaining, _ := result.RemainingPercent.Float64()
		if math.Abs(used+remaining-100) > 1e-6 {
			v.valueError(at, "Used and remaining percentages must sum to 100")
		}
	}
	return result
}

// ValidateCaptainQuota validates a Captain's provider quota observation. Observed
// snapshots carry at least one provider-reported bucket; unavailable ones carry a reason
// and no buckets, never an estimate.
func ValidateCaptainQuota(value any, keys []string, now time.Time) (QuotaSnapshot, []Issue) {
	body, ok := object(value)
	at := []any{"body"}
	if !ok {
		return QuotaSnapshot{}, modelIssue(at)
	}
	v, result := validator{}, QuotaSnapshot{Buckets: []QuotaBucket{}}
	start := len(v.issues)
	for _, field := range []struct {
		name string
		dest *string
	}{{"provider", &result.Provider}, {"source", &result.Source}} {
		if value, exists := v.required(body, field.name, at); exists {
			*field.dest = v.text(value, location(at, field.name), true, 1, 200, nil)
		}
	}
	if value, exists := body["source_version"]; exists && value != nil {
		text := v.text(value, location(at, "source_version"), true, 1, 200, nil)
		result.SourceVersion = &text
	}
	if value, exists := v.required(body, "observed_at", at); exists {
		result.ObservedAt = v.timestamp(value, location(at, "observed_at"))
	}
	if value, exists := v.required(body, "status", at); exists {
		result.Status = v.choice(value, location(at, "status"), []string{"observed", "unavailable"})
	}
	if value, exists := body["reason"]; exists && value != nil {
		text := v.text(value, location(at, "reason"), true, 1, 1000, nil)
		result.Reason = &text
	}
	if value, exists := body["buckets"]; exists {
		items, ok := value.([]any)
		if !ok {
			v.issue("Input should be a valid list", location(at, "buckets"))
		} else if len(items) > MaxQuotaBuckets {
			v.issue("List should have at most "+strconv.Itoa(MaxQuotaBuckets)+" items after validation, not "+strconv.Itoa(len(items)), location(at, "buckets"))
		} else {
			for index, item := range items {
				result.Buckets = append(result.Buckets, v.quotaBucket(item, location(location(at, "buckets"), index)))
			}
		}
	}
	v.extras(keys, []string{"provider", "source", "source_version", "observed_at", "status", "reason", "buckets"}, at)
	if len(v.issues) == start {
		message := ""
		switch {
		case result.ObservedAt.After(now.Add(5 * time.Minute)):
			message = "Quota observation cannot be in the future"
		case result.Status == "unavailable" && (len(result.Buckets) > 0 || result.Reason == nil):
			message = "Unavailable quota requires a reason and no buckets; never estimate"
		case result.Status == "observed" && len(result.Buckets) == 0:
			message = "Observed quota requires at least one provider-reported bucket; otherwise use unavailable"
		case result.Status == "observed" && verifiedQuotaSources[result.Source] != result.Provider:
			message = "Observed quota requires a verified provider source; report other sources as unavailable"
		}
		if message != "" {
			v.valueError(at, message)
		}
	}
	return result, v.issues
}
