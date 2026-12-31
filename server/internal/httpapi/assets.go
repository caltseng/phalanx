package httpapi

import (
	"bytes"
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
	"mime"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

const scribeCSP = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; " +
	"connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'"

// The public landing page additionally plays same-origin demo clips and caption tracks.
const landingCSP = scribeCSP + "; media-src 'self'"

// Media types the landing page needs even where the host has no system MIME table.
var assetTypes = map[string]string{
	".mp4": "video/mp4", ".webm": "video/webm", ".vtt": "text/vtt; charset=utf-8", ".webp": "image/webp",
	".png": "image/png", ".svg": "image/svg+xml",
}

func (h *Handler) serveAsset(w http.ResponseWriter, r *http.Request, shell bool) {
	name := "operator-board.html"
	if !shell {
		name = strings.TrimPrefix(r.URL.Path, "/operator/assets/")
	}
	h.serveNamedAsset(w, r, name, shell, scribeCSP)
}

func (h *Handler) serveNamedAsset(w http.ResponseWriter, r *http.Request, name string, shell bool, csp string) {
	if !filepath.IsLocal(name) || strings.ContainsRune(name, 0) {
		writeJSON(w, 404, map[string]any{"detail": "Not Found"})
		return
	}
	if h.AssetsDirectory == "" {
		if shell {
			h.failure(w, errors.New("Scribe assets are not configured"))
		} else {
			writeJSON(w, 404, map[string]any{"detail": "Not Found"})
		}
		return
	}
	directory, err := filepath.EvalSymlinks(h.AssetsDirectory)
	if err != nil {
		h.failure(w, err)
		return
	}
	path := filepath.Join(directory, filepath.FromSlash(name))
	resolved, err := filepath.EvalSymlinks(path)
	if err != nil {
		if !shell && (os.IsNotExist(err) || errors.Is(err, syscall.ENAMETOOLONG) || errors.Is(err, syscall.EINVAL)) {
			writeJSON(w, 404, map[string]any{"detail": "Not Found"})
		} else if !shell && os.IsPermission(err) {
			writeJSON(w, 401, map[string]any{"detail": "Unauthorized"})
		} else {
			h.failure(w, err)
		}
		return
	}
	if resolved != path {
		writeJSON(w, 404, map[string]any{"detail": "Not Found"})
		return
	}
	info, err := os.Stat(path)
	if err != nil {
		h.failure(w, err)
		return
	}
	if !info.Mode().IsRegular() {
		writeJSON(w, 404, map[string]any{"detail": "Not Found"})
		return
	}
	root, err := os.OpenRoot(directory)
	if err != nil {
		h.failure(w, err)
		return
	}
	defer root.Close()
	// Root confines the open even if a path component changes after the symlink check.
	file, err := root.Open(name)
	if err != nil {
		h.failure(w, err)
		return
	}
	defer file.Close()
	info, err = file.Stat()
	if err != nil {
		h.failure(w, err)
		return
	}
	if !info.Mode().IsRegular() {
		writeJSON(w, 404, map[string]any{"detail": "Not Found"})
		return
	}
	content, modified := io.ReadSeeker(file), info.ModTime()
	etag := fmt.Sprintf(`"%x-%x"`, modified.UnixNano(), info.Size())
	if h.BoardRevision != "" && (shell || strings.HasPrefix(name, "operator-")) {
		w.Header().Set("Cache-Control", "no-cache")
		etag = fmt.Sprintf(`"%s-%x-%x"`, h.BoardRevision, modified.UnixNano(), info.Size())
		// The revision, not the copied file's mtime, controls validation across deployments.
		modified = time.Time{}
		if shell {
			html, err := io.ReadAll(file)
			if err != nil {
				h.failure(w, err)
				return
			}
			content = bytes.NewReader(bytes.Replace(html, []byte(`name="scribe-revision" content=""`),
				[]byte(`name="scribe-revision" content="`+h.BoardRevision+`"`), 1))
		}
	}
	// Cached pre-split shells still load the unqualified URL without the module tags.
	if name == "operator-board.js" && r.URL.Query().Get("split") != "1" {
		bundle, err := scribeBoardBundle(root, file)
		if err != nil {
			h.failure(w, err)
			return
		}
		content, modified = bytes.NewReader(bundle), time.Time{}
		etag = fmt.Sprintf(`"%x"`, sha256.Sum256(bundle))
	}
	contentType := assetTypes[strings.ToLower(filepath.Ext(name))]
	if contentType == "" {
		contentType = mime.TypeByExtension(filepath.Ext(name))
	}
	if contentType == "" {
		contentType = "text/plain; charset=utf-8"
	}
	w.Header().Set("Content-Type", contentType)
	w.Header().Set("ETag", etag)
	w.Header().Set("Content-Security-Policy", csp)
	w.Header().Set("Referrer-Policy", "no-referrer")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	http.ServeContent(w, r, name, modified, content)
}

func scribeBoardBundle(root *os.Root, board io.Reader) ([]byte, error) {
	var bundle bytes.Buffer
	for _, name := range []string{"operator-format.js", "operator-rows.js", "operator-detail.js"} {
		info, err := root.Lstat(name)
		if err != nil {
			return nil, err
		}
		if !info.Mode().IsRegular() {
			return nil, fmt.Errorf("invalid Scribe bundle asset: %s", name)
		}
		content, err := root.ReadFile(name)
		if err != nil {
			return nil, err
		}
		bundle.Write(content)
		bundle.WriteByte('\n')
	}
	if _, err := bundle.ReadFrom(board); err != nil {
		return nil, err
	}
	return bundle.Bytes(), nil
}
