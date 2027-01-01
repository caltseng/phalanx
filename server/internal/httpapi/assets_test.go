package httpapi

import (
	"bytes"
	"net/http/httptest"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

func TestScribeAssetsServeRepositoryBytesAndSafeBoundaries(t *testing.T) {
	root := filepath.Join("..", "..", "..", "server", "assets")
	h := &Handler{AssetsDirectory: root}
	for _, name := range []string{"operator-board.html", "operator-board.js", "operator-board.css",
		"operator-shell.js", "operator-helpers.js", "operator-http.js", "operator-markdown.js", "phalanx-brand.svg",
		"runtime-icons/github-copilot-app-32.png", "runtime-icons/github-copilot-app-64.png",
		"runtime-icons/codex-app-32.png", "runtime-icons/codex-app-64.png",
		"runtime-icons/claude-app-32.png", "runtime-icons/claude-app-64.png"} {
		t.Run(name, func(t *testing.T) {
			expected, err := os.ReadFile(filepath.Join(root, name))
			if err != nil {
				t.Fatal(err)
			}
			path := "/operator/assets/" + name
			if name == "operator-board.html" {
				path = "/operator/"
			} else if name == "operator-board.js" {
				path += "?split=1"
			}
			r := httptest.NewRequest("GET", path, nil)
			w := httptest.NewRecorder()
			h.ServeHTTP(w, r)
			if w.Code != 200 || !bytes.Equal(w.Body.Bytes(), expected) ||
				w.Header().Get("Content-Type") == "" || w.Header().Get("ETag") == "" {
				t.Fatal("Scribe bytes or metadata changed", w.Code, w.Header())
			}
			if strings.HasSuffix(name, ".png") && (w.Header().Get("Content-Type") != "image/png" ||
				w.Header().Get("Content-Security-Policy") != scribeCSP) {
				t.Fatal("runtime icon must be a same-origin PNG under the unchanged dashboard CSP", w.Header())
			}
			if name == "operator-board.html" {
				if w.Header().Get("Content-Security-Policy") != scribeCSP ||
					w.Header().Get("Referrer-Policy") != "no-referrer" ||
					w.Header().Get("X-Content-Type-Options") != "nosniff" {
					t.Fatal("Scribe shell lost security headers", w.Header())
				}
			} else {
				r.Header.Set("If-None-Match", w.Header().Get("ETag"))
				unchanged := httptest.NewRecorder()
				h.ServeHTTP(unchanged, r)
				if unchanged.Code != 304 || unchanged.Body.Len() != 0 {
					t.Fatal("asset conditional read", unchanged.Code)
				}
			}
			if name != "operator-board.html" {
				head := httptest.NewRecorder()
				h.ServeHTTP(head, httptest.NewRequest("HEAD", path, nil))
				if head.Code != 200 || head.Body.Len() != 0 ||
					head.Header().Get("Content-Length") != w.Header().Get("Content-Length") {
					t.Fatal("HEAD metadata/body", head.Code, head.Header())
				}
			}
			r = httptest.NewRequest("GET", path, nil)
			r.Header.Set("Range", "bytes=0-9")
			part := httptest.NewRecorder()
			h.ServeHTTP(part, r)
			if part.Code != 206 || !bytes.Equal(part.Body.Bytes(), expected[:10]) ||
				!strings.HasPrefix(part.Header().Get("Content-Range"), "bytes 0-9/") {
				t.Fatal("asset byte range", part.Code, part.Header())
			}
		})
	}
	for _, path := range []string{"/operator/assets/missing.js", "/operator/assets/../server/go.mod",
		"/operator/assets/../../pyproject.toml", "/operator/assets/"} {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest("GET", path, nil))
		if w.Code != 404 {
			t.Fatal("asset boundary", path, w.Code, w.Body.String())
		}
	}
}

func TestServedPagesDeclareReachablePhalanxFavicon(t *testing.T) {
	root := filepath.Join("..", "..", "..", "server", "assets")
	h := &Handler{AssetsDirectory: root}
	expected, err := os.ReadFile(filepath.Join(root, "landing", "favicon.svg"))
	if err != nil {
		t.Fatal(err)
	}
	icons := regexp.MustCompile(`<link rel="(?:shortcut )?icon" href="([^"]+)"[^>]*>`)
	for _, path := range []string{"/", "/operator/", "/operator/queue", "/operator/history",
		"/operator/items/11111111111111111111111111111111",
		"/operator/executions/22222222222222222222222222222222", "/docs", "/redoc", "/docs/oauth2-redirect"} {
		t.Run(path, func(t *testing.T) {
			page := httptest.NewRecorder()
			h.ServeHTTP(page, httptest.NewRequest("GET", path, nil))
			matches := icons.FindAllStringSubmatch(page.Body.String(), -1)
			if page.Code != 200 || len(matches) == 0 || strings.Contains(page.Body.String(), "fastapi.tiangolo.com/img/favicon") {
				t.Fatal("page missing Phalanx favicon", page.Code, matches)
			}
			for _, match := range matches {
				if match[1] != "/operator/assets/landing/favicon.svg" {
					t.Fatal("favicon must use the existing same-origin brand asset", match[1])
				}
				icon := httptest.NewRecorder()
				h.ServeHTTP(icon, httptest.NewRequest("GET", match[1], nil))
				if icon.Code != 200 || icon.Header().Get("Content-Type") != "image/svg+xml" ||
					!bytes.Equal(icon.Body.Bytes(), expected) {
					t.Fatal("page favicon", match[1], icon.Code, icon.Header())
				}
			}
		})
	}
	for _, method := range []string{"GET", "HEAD"} {
		icon := httptest.NewRecorder()
		h.ServeHTTP(icon, httptest.NewRequest(method, "/favicon.ico", nil))
		if icon.Code != 200 || icon.Header().Get("Content-Type") != "image/svg+xml" ||
			icon.Header().Get("Content-Security-Policy") != scribeCSP ||
			icon.Header().Get("X-Content-Type-Options") != "nosniff" {
			t.Fatal("favicon alias", method, icon.Code, icon.Header())
		}
		if method == "GET" && !bytes.Equal(icon.Body.Bytes(), expected) ||
			method == "HEAD" && icon.Body.Len() != 0 {
			t.Fatal("favicon alias body", method)
		}
	}
}

func TestLandingPageServesPublicShellAndMedia(t *testing.T) {
	root := filepath.Join("..", "..", "..", "server", "assets")
	h := &Handler{AssetsDirectory: root}
	expected, err := os.ReadFile(filepath.Join(root, "landing.html"))
	if err != nil {
		t.Fatal(err)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest("GET", "/", nil))
	if w.Code != 200 || !bytes.Equal(w.Body.Bytes(), expected) ||
		!strings.HasPrefix(w.Header().Get("Content-Type"), "text/html") ||
		w.Header().Get("Content-Security-Policy") != landingCSP ||
		w.Header().Get("X-Content-Type-Options") != "nosniff" {
		t.Fatal("landing page", w.Code, w.Header())
	}
	head := httptest.NewRecorder()
	h.ServeHTTP(head, httptest.NewRequest("HEAD", "/", nil))
	if head.Code != 200 || head.Body.Len() != 0 {
		t.Fatal("landing HEAD", head.Code)
	}
	post := httptest.NewRecorder()
	h.ServeHTTP(post, httptest.NewRequest("POST", "/", nil))
	if post.Code != 405 || post.Header().Get("Allow") != "GET, HEAD" {
		t.Fatal("landing POST", post.Code, post.Header())
	}
	// Every same-origin asset the page references exists, with a type browsers accept for its element.
	types := map[string]string{".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml",
		".webp": "image/webp", ".png": "image/png", ".mp4": "video/mp4", ".webm": "video/webm", ".vtt": "text/vtt"}
	references := regexp.MustCompile(`(?:href|src|poster|content)="(/operator/assets/[^"#]+)`).FindAllStringSubmatch(string(expected), -1)
	if len(references) < 15 {
		t.Fatal("landing references", references)
	}
	for _, match := range references {
		asset := httptest.NewRecorder()
		h.ServeHTTP(asset, httptest.NewRequest("GET", match[1], nil))
		want, got := types[filepath.Ext(match[1])], asset.Header().Get("Content-Type")
		// Windows registries may map .js to application/javascript; browsers accept either.
		if want == "text/javascript" && strings.HasPrefix(got, "application/javascript") {
			want = "application/javascript"
		}
		if asset.Code != 200 || want == "" || !strings.HasPrefix(got, want) {
			t.Fatal("landing asset", match[1], asset.Code, asset.Header().Get("Content-Type"))
		}
	}
	if strings.Contains(string(expected), "<script>") || strings.Contains(string(expected), " style=") {
		t.Fatal("landing page needs inline script or style, which its CSP refuses")
	}
}
