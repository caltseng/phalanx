package syscallsafety

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/base64"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

const (
	xsysModule  = "golang.org/x/sys"
	xsysVersion = "v0.50.0"
	xsysReplace = "./third_party/golang.org/x/sys"
	// go.sum hash of the unmodified upstream golang.org/x/sys v0.50.0 module.
	xsysUpstreamHash = "h1:dkKZEFTEKaLr1sjhs0WiKqoi8Jj5nHbS3Njmx1UoMJs="
)

// xsysPatches lists every local change as {upstream, patched} text.
var xsysPatches = map[string][][2]string{
	"windows/dll_windows.go": {
		{"import (\n\t\"sync\"\n", "import (\n\t\"runtime\"\n\t\"sync\"\n"},
		{
			"\treturn syscall.SyscallN(p.Addr(), a...)\n}\n",
			"\tr1, r2, lastErr = syscall.SyscallN(p.Addr(), a...)\n" +
				"\t// Phalanx patch: //go:uintptrescapes may heap-allocate the argument\n" +
				"\t// array, and the runtime retains only its address until the native\n" +
				"\t// call copies it. Keep it reachable so GC cannot reuse it first.\n" +
				"\truntime.KeepAlive(unsafe.SliceData(a))\n" +
				"\treturn\n}\n",
		},
	},
}

// TestThirdPartyXSysIsUpstreamPlusPatch proves the vendored module is the
// exact upstream release apart from the listed patch. go mod verify skips
// local replacements, so this is the only integrity check they get.
func TestThirdPartyXSysIsUpstreamPlusPatch(t *testing.T) {
	root := filepath.Join("..", "..", filepath.FromSlash(xsysReplace))
	files := map[string][]byte{}
	err := filepath.WalkDir(root, func(path string, entry fs.DirEntry, err error) error {
		if err != nil || entry.IsDir() {
			return err
		}
		if !entry.Type().IsRegular() {
			return fmt.Errorf("%s is not a regular file", path)
		}
		rel, err := filepath.Rel(root, path)
		if err != nil {
			return err
		}
		data, err := os.ReadFile(path)
		files[filepath.ToSlash(rel)] = data
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	for name, hunks := range xsysPatches {
		data, ok := files[name]
		if !ok {
			t.Fatalf("patched file %s is missing", name)
		}
		for _, hunk := range hunks {
			if n := bytes.Count(data, []byte(hunk[1])); n != 1 {
				t.Fatalf("%s contains the patched text %d times, want 1:\n%s", name, n, hunk[1])
			}
			data = bytes.Replace(data, []byte(hunk[1]), []byte(hunk[0]), 1)
		}
		files[name] = data
	}

	// Same algorithm as golang.org/x/mod/sumdb/dirhash.Hash1 over the module zip.
	names := make([]string, 0, len(files))
	for name := range files {
		names = append(names, name)
	}
	slices.Sort(names)
	summary := sha256.New()
	for _, name := range names {
		fmt.Fprintf(summary, "%x  %s@%s/%s\n", sha256.Sum256(files[name]), xsysModule, xsysVersion, name)
	}
	if got := "h1:" + base64.StdEncoding.EncodeToString(summary.Sum(nil)); got != xsysUpstreamHash {
		t.Fatalf("third_party x/sys minus the patch hashes to %s, want upstream %s %s; refresh it as described in third_party/README.md", got, xsysVersion, xsysUpstreamHash)
	}
}

// TestGoModUsesPatchedXSys keeps go.mod pinned to the patched copy. Bumping
// x/sys without refreshing third_party would silently drop the fix.
func TestGoModUsesPatchedXSys(t *testing.T) {
	file, err := os.Open(filepath.Join("..", "..", "go.mod"))
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	var required, replaced []string
	block := ""
	scanner := bufio.NewScanner(file)
	for scanner.Scan() {
		line, _, _ := strings.Cut(scanner.Text(), "//")
		fields := strings.Fields(line)
		if len(fields) == 0 {
			continue
		}
		verb := block
		if block == "" {
			verb, fields = fields[0], fields[1:]
			if len(fields) == 1 && fields[0] == "(" {
				block = verb
				continue
			}
		} else if fields[0] == ")" {
			block = ""
			continue
		}
		if len(fields) == 0 || fields[0] != xsysModule {
			continue
		}
		switch verb {
		case "require":
			required = append(required, strings.Join(fields[1:], " "))
		case "replace":
			replaced = append(replaced, strings.Join(fields[1:], " "))
		}
	}
	if err := scanner.Err(); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(required, []string{xsysVersion}) {
		t.Errorf("go.mod requires %s %q, want only %s", xsysModule, required, xsysVersion)
	}
	if !slices.Equal(replaced, []string{"=> " + xsysReplace}) {
		t.Errorf("go.mod replaces %s with %q, want the unversioned %s", xsysModule, replaced, xsysReplace)
	}
}
