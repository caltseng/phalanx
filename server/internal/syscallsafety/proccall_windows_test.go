//go:build amd64

package syscallsafety

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"reflect"
	"runtime"
	"runtime/debug"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

const (
	lifetimeChildEnv = "PHALANX_SYSCALLSAFETY_LIFETIME_CHILD"
	// Unpatched x/sys usually faults within a few hits. Slow runners may stop
	// at the deadline before windowHits but must still reach minWindowHits.
	windowHits    = 128
	minWindowHits = 32
)

// The CONTEXT record must be 16-byte aligned and must not move while the
// kernel writes it, so it lives in static data rather than on a stack.
var contextRecord [1232 + 16]byte

// TestProcCallKeepsArgumentsAlive is the regression test for the native
// ReadFile access violation. modernc.org/libc calls Windows APIs through
// (*windows.LazyProc).Call, which is //go:uintptrescapes: its variadic
// argument array is heap allocated, and the runtime keeps only its address
// until asmstdcall copies the arguments. This test suspends a child's caller
// exactly there, has the child release and reuse freed memory, and resumes
// it. Without the third_party KeepAlive patch the child faults or MulDiv
// receives reused memory.
//
// The caller runs in a child process because suspending a thread of the
// suspender's own Go runtime can deadlock on runtime locks that thread holds.
func TestProcCallKeepsArgumentsAlive(t *testing.T) {
	if os.Getenv(lifetimeChildEnv) == "1" {
		runLifetimeChild(t)
		return
	}
	kernel32 := windows.NewLazySystemDLL("kernel32.dll")
	procs := []*windows.LazyProc{kernel32.NewProc("SuspendThread"), kernel32.NewProc("ResumeThread"),
		kernel32.NewProc("GetThreadContext"), kernel32.NewProc("GetProcessIdOfThread")}
	for _, proc := range procs {
		if err := proc.Find(); err != nil {
			t.Fatal(err)
		}
	}
	suspendThread, resumeThread, getThreadContext, getProcessIdOfThread := procs[0].Addr(), procs[1].Addr(), procs[2].Addr(), procs[3].Addr()

	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
	defer cancel()
	cmd := exec.CommandContext(ctx, os.Args[0], "-test.run=^TestProcCallKeepsArgumentsAlive$", "-test.count=1", "-test.v")
	cmd.Env = append(os.Environ(), lifetimeChildEnv+"=1")
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	stdin, err := cmd.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	lines := make(chan string)
	go func() {
		defer close(lines)
		scanner := bufio.NewScanner(stdout)
		for scanner.Scan() {
			lines <- scanner.Text()
		}
	}()
	var transcript []string
	finish := func() (string, error) {
		for line := range lines {
			transcript = append(transcript, line)
		}
		err := cmd.Wait()
		output := stderr.String() + strings.Join(transcript, "\n")
		if len(output) > 8192 {
			output = output[:8192]
		}
		return output, err
	}
	fail := func(format string, args ...any) {
		cancel()
		output, err := finish()
		t.Fatalf("%s\nchild: %v\n%s", fmt.Sprintf(format, args...), err, output)
	}
	await := func(prefix string) string {
		timeout := time.NewTimer(30 * time.Second)
		defer timeout.Stop()
		for {
			select {
			case line, ok := <-lines:
				if !ok {
					fail("child exited while the test waited for %q", prefix)
				}
				if rest, found := strings.CutPrefix(line, prefix); found {
					return rest
				}
				transcript = append(transcript, line)
			case <-timeout.C:
				fail("child did not report %q", prefix)
			}
		}
	}
	send := func(request string) {
		if _, err := io.WriteString(stdin, request+"\n"); err != nil {
			fail("send %s: %v", request, err)
		}
	}

	var tid uint32
	var fn, childRef uintptr
	if _, err := fmt.Sscanf(await("lifetime ready "), "tid=%d fn=%d ref=%d", &tid, &fn, &childRef); err != nil {
		fail("parse ready: %v", err)
	}
	thread, err := windows.OpenThread(windows.THREAD_SUSPEND_RESUME|windows.THREAD_GET_CONTEXT|windows.THREAD_QUERY_LIMITED_INFORMATION, false, tid)
	if err != nil {
		fail("OpenThread: %v", err)
	}
	defer windows.CloseHandle(thread)
	if pid, _, _ := syscall.SyscallN(getProcessIdOfThread, uintptr(thread)); int(pid) != cmd.Process.Pid {
		fail("thread %d belongs to process %d, not the child %d", tid, pid, cmd.Process.Pid)
	}
	// The child runs this executable, possibly at another base address.
	shift := childRef - reflect.ValueOf(runLifetimeChild).Pointer()

	record := unsafe.Pointer((uintptr(unsafe.Pointer(&contextRecord[0])) + 15) &^ 15)
	var window stdcallWindow
	var hits, suspensions int
	deadline := time.Now().Add(60 * time.Second)
	for hits < windowHits && time.Now().Before(deadline) {
		if r, _, err := syscall.SyscallN(suspendThread, uintptr(thread)); uint32(r) == ^uint32(0) {
			fail("SuspendThread: %v (fails once the child has crashed)", err)
		}
		suspensions++
		*(*uint32)(unsafe.Add(record, 0x30)) = 0x00100003 // CONTEXT_CONTROL | CONTEXT_INTEGER
		if r, _, err := syscall.SyscallN(getThreadContext, uintptr(thread), uintptr(record)); r == 0 {
			fail("GetThreadContext: %v", err)
		}
		rip := *(*uintptr)(unsafe.Add(record, 0xF8)) - shift
		in, err := window.contains(rip)
		if err != nil {
			fail("%v", err)
		}
		if in && *(*uintptr)(unsafe.Add(record, 0x78)) == fn {
			// Alternate unmapping the freed argument array with reusing it,
			// as the ReadFile incident did.
			send([...]string{"free", "reuse"}[hits%2])
			await("lifetime done")
			hits++
		}
		if r, _, err := syscall.SyscallN(resumeThread, uintptr(thread)); uint32(r) == ^uint32(0) {
			fail("ResumeThread: %v", err)
		}
		time.Sleep(50 * time.Microsecond)
	}
	send("stop")
	var calls, corrupt uint64
	if _, err := fmt.Sscanf(await("lifetime result "), "calls=%d corrupt=%d", &calls, &corrupt); err != nil {
		fail("parse result: %v", err)
	}
	if output, err := finish(); err != nil {
		t.Fatalf("child: %v\n%s", err, output)
	}
	if hits < minWindowHits {
		t.Fatalf("suspended the caller in the argument window %d times, want at least %d (%d suspensions, %d calls)", hits, minWindowHits, suspensions, calls)
	}
	if corrupt != 0 {
		t.Fatalf("%d of %d native calls received reused argument memory", corrupt, calls)
	}
	t.Logf("window_hits=%d suspensions=%d calls=%d", hits, suspensions, calls)
}

// runLifetimeChild calls MulDiv in a loop on one thread and, when the parent
// has suspended that thread in the argument window, collects garbage.
func runLifetimeChild(t *testing.T) {
	mulDiv := windows.NewLazySystemDLL("kernel32.dll").NewProc("MulDiv")
	if err := mulDiv.Find(); err != nil {
		t.Fatal(err)
	}
	var calls, corrupt atomic.Uint64
	tid := make(chan uint32, 1)
	stop, done := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(done)
		runtime.LockOSThread()
		tid <- windows.GetCurrentThreadId()
		for n := uintptr(1); ; n++ {
			select {
			case <-stop:
				return
			default:
			}
			x := n&0xffff + 1
			// Same shape as libc.XReadFile: six arguments through LazyProc.Call.
			// MulDiv uses the first three; the rest force the stack copy.
			r, _, _ := mulDiv.Call(x, 6, 3, n, ^n, n*0x9E3779B97F4A7C15)
			if int32(r) != int32(2*x) {
				corrupt.Add(1)
			}
			calls.Add(1)
		}
	}()
	fmt.Printf("lifetime ready tid=%d fn=%d ref=%d\n", <-tid, mulDiv.Addr(), reflect.ValueOf(runLifetimeChild).Pointer())

	reuse := make([]string, 1<<15)
	sequence := 0
	requests := bufio.NewScanner(os.Stdin)
	for requests.Scan() {
		switch request := requests.Text(); request {
		case "free":
			debug.FreeOSMemory()
		case "reuse":
			runtime.GC()
			for range 4096 {
				sequence++
				reuse[sequence%len(reuse)] = fmt.Sprintf("%08x-f942-4a76-948a-a13657b3e30f", sequence)
			}
		case "stop":
			close(stop)
			<-done
			fmt.Printf("lifetime result calls=%d corrupt=%d\n", calls.Load(), corrupt.Load())
			return
		default:
			t.Fatalf("unknown request %q", request)
		}
		fmt.Println("lifetime done")
	}
	t.Fatal("parent closed stdin without stopping the child")
}

// stdcallWindow locates, inside the runtime's asmstdcall, the span from
// loading the callee address into AX to REP MOVSQ finishing the copy of the
// argument array onto the native stack. Until then the array must be live.
type stdcallWindow struct{ entry, loaded, copied uintptr }

func (w *stdcallWindow) contains(rip uintptr) (bool, error) {
	f := runtime.FuncForPC(rip)
	if f == nil || !strings.HasPrefix(f.Name(), "internal/runtime/syscall/windows.asmstdcall") {
		return false, nil
	}
	if w.entry == 0 {
		if err := w.locate(f.Entry()); err != nil {
			return false, err
		}
	}
	off := rip - w.entry
	return off >= w.loaded && off < w.copied, nil
}

func (w *stdcallWindow) locate(entry uintptr) error {
	code := make([]byte, 256)
	var read uintptr
	if err := windows.ReadProcessMemory(windows.CurrentProcess(), entry, &code[0], uintptr(len(code)), &read); err != nil {
		return fmt.Errorf("read asmstdcall: %w", err)
	}
	code = code[:read]
	load := bytes.Index(code, []byte{0x48, 0x8B, 0x01}) // MOVQ StdCallInfo_Fn(CX), AX
	if load < 0 {
		return errors.New("asmstdcall no longer loads StdCallInfo.Fn with MOVQ 0(CX), AX; update this test for the Go toolchain")
	}
	copyArgs := bytes.Index(code[load:], []byte{0xF3, 0x48, 0xA5}) // REP; MOVSQ
	if copyArgs < 0 {
		return errors.New("asmstdcall no longer copies arguments with REP MOVSQ; update this test for the Go toolchain")
	}
	w.entry, w.loaded, w.copied = entry, uintptr(load+3), uintptr(load+copyArgs+3)
	if f := runtime.FuncForPC(entry + w.copied - 1); f == nil || f.Entry() != entry {
		return errors.New("located argument copy lies outside asmstdcall")
	}
	return nil
}
