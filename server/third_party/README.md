# Patched third-party modules

`go.mod` replaces `golang.org/x/sys` v0.50.0 with `golang.org/x/sys` here. The
copy is the unmodified upstream release except for one change in
`windows/dll_windows.go`, where `(*Proc).Call` keeps its argument array alive:

```go
r1, r2, lastErr = syscall.SyscallN(p.Addr(), a...)
runtime.KeepAlive(unsafe.SliceData(a))
return
```

## Why

`(*Proc).Call` is `//go:uintptrescapes`, so the compiler may heap-allocate its
variadic argument array. `syscall.SyscallN` passes the runtime only the array's
address, so nothing keeps the array reachable until the runtime's `asmstdcall`
copies it onto the native stack. A garbage collection in that window can free
the array and either reuse it for another object or return its page to the OS.
The native function then receives another object's bytes as arguments, or
`asmstdcall` faults while copying them.

`modernc.org/libc` makes every Windows API call through `(*LazyProc).Call`,
which delegates to `(*Proc).Call`, so the pure-Go SQLite driver's file reads
are exposed. This matches the server's rare access violation in
`KERNELBASE!ReadFile` under `sqlite3_step` after hours of uptime, whose fault
context is consistent with reused argument memory.

The patch changes no API or behaviour. It only extends the array's lifetime to
the end of the call.

## Verification

`server/internal/syscallsafety` holds the regression tests:

- `TestProcCallKeepsArgumentsAlive` (Windows/amd64) runs `MulDiv` through
  `LazyProc.Call` in a child process. The test suspends the calling thread
  inside the window, has the child collect garbage and reuse or release memory,
  then resumes the thread. Against upstream v0.50.0 the child faults at
  `REP MOVSQ` or `MulDiv` returns wrong results; with the patch it passes.
- `TestThirdPartyXSysIsUpstreamPlusPatch` reverses the listed patch and checks
  the result against the upstream `go.sum` hash. `go mod verify` skips local
  replacements, so this is the copy's integrity check.
- `TestGoModUsesPatchedXSys` requires `go.mod` to keep the matching version and
  replacement.

## Updating

Before upgrading `golang.org/x/sys`, check whether the new upstream
`(*Proc).Call` keeps its arguments alive. If it does, delete this copy, the
`replace` and `xsysPatches`, and keep `TestProcCallKeepsArgumentsAlive`.
Otherwise:

1. Download the new version and copy its module cache directory here.
2. Reapply the patch and update `xsysPatches` if its context changed.
3. Update the `require` in `go.mod`, plus `xsysVersion` and `xsysUpstreamHash`
   in `thirdparty_test.go` from the release's `go.sum` line.
4. Run `go mod tidy` and the package tests.

The standard library's `syscall.(*Proc).Call` has the same pattern; nothing in
the server calls it.
