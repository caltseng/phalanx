param(
    [string]$EnvironmentRoot
)

$ErrorActionPreference = 'Stop'
$Command = $args
if (-not $EnvironmentRoot -or -not $Command) {
    throw 'usage: checks.ps1 -EnvironmentRoot <prepared environment> <command> [args...]'
}
$envRoot = [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $EnvironmentRoot).Path)
$lock = Join-Path (Get-Location) 'package-lock.json'
if (-not (Test-Path -LiteralPath $lock -PathType Leaf)) {
    throw 'checks env stale: package-lock.json is missing'
}
$text = [IO.File]::ReadAllText($lock).Replace("`r`n", "`n")
$sha = [Security.Cryptography.SHA256]::Create()
try {
    $actual = -join ($sha.ComputeHash([Text.UTF8Encoding]::new($false).GetBytes($text)) |
        ForEach-Object { $_.ToString('x2') })
} finally {
    $sha.Dispose()
}
$managed = $envRoot + '.phalanx-npm'
$stamp = $null
$scratch = $null
$ownsModules = $false
try {
    $directories = @($envRoot)
    if (Test-Path -LiteralPath $managed -PathType Container) {
        $marker = Join-Path $managed '.phalanx-npm-owner'
        $owner = Join-Path $envRoot '.phalanx-npm-owner'
        if (-not ((Get-Item -LiteralPath $managed -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) -and
            (Test-Path -LiteralPath $marker -PathType Leaf) -and
            (Test-Path -LiteralPath $owner -PathType Leaf)) {
            $token = [IO.File]::ReadAllText($owner)
            if ($token -cmatch '^"[0-9a-f]{32}"$' -and [IO.File]::ReadAllText($marker) -ceq $token) {
                $directories = @($managed, $envRoot)
            }
        }
    }
    foreach ($directory in $directories) {
        $stampPath = Join-Path $directory 'lock.sha256'
        if (-not (Test-Path -LiteralPath $stampPath -PathType Leaf)) { continue }
        # Readers share the stamp; refresh cannot retire it until managed checks finish.
        $stamp = [IO.StreamReader]::new([IO.File]::Open($stampPath, 'Open', 'Read', 'Read'))
        if ($actual -eq $stamp.ReadToEnd().Trim().ToLowerInvariant()) {
            $target = [IO.Path]::GetFullPath((Join-Path $directory 'node_modules'))
            break
        }
        $stamp.Dispose()
        $stamp = $null
    }
    if (-not $stamp) {
        throw 'checks env stale: package-lock.json differs from the provisioned env'
    }
    if (-not (Test-Path -LiteralPath $target -PathType Container)) {
        throw 'checks environment is missing node_modules; use CI'
    }
    $modules = Join-Path (Get-Location) 'node_modules'
    if (Test-Path -LiteralPath $modules) {
        $item = Get-Item -LiteralPath $modules -Force
        if ($item.LinkType -ne 'Junction') {
            throw 'existing node_modules does not point to the prepared environment; refusing to replace it'
        }
        $current = [IO.Path]::GetFullPath([string]$item.Target)
        $preparedTargets = @($directories | ForEach-Object { [IO.Path]::GetFullPath((Join-Path $_ 'node_modules')) })
        if ($current -notin $preparedTargets) {
            throw 'existing node_modules does not point to the prepared environment; refusing to replace it'
        }
        [IO.Directory]::Delete($modules)
    }
    # Reject linked packages rather than silently omit them or copy outside the prepared tree.
    $pending = [Collections.Generic.Stack[string]]::new()
    $pending.Push($target)
    while ($pending.Count) {
        $directory = $pending.Pop()
        if ([IO.File]::GetAttributes($directory) -band [IO.FileAttributes]::ReparsePoint) {
            throw 'prepared node_modules contains a linked directory; use CI'
        }
        foreach ($entry in [IO.Directory]::EnumerateFileSystemEntries($directory)) {
            $attributes = [IO.File]::GetAttributes($entry)
            if ($attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw 'prepared node_modules contains a symbolic link; use CI'
            }
            if ($attributes -band [IO.FileAttributes]::Directory) { $pending.Push($entry) }
        }
    }
    # Stage a physical copy, then claim node_modules without replacing another check's copy.
    $scratch = Join-Path (Get-Location) ('.phalanx-checks-' + [guid]::NewGuid().ToString('N'))
    $null = [IO.Directory]::CreateDirectory($scratch)
    $PSNativeCommandUseErrorActionPreference = $false
    & robocopy.exe $target $scratch /E /XJ /COPY:DT /R:0 /W:0 /NFL /NDL /NJH /NJS /NP
    if ($LASTEXITCODE -ge 8) {
        throw "Cannot copy prepared node_modules (robocopy exit $LASTEXITCODE); use CI"
    }
    [IO.Directory]::Move($scratch, $modules)
    $ownsModules = $true
    $env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $envRoot 'ms-playwright'
    $exe = $Command[0]
    $rest = @($Command | Select-Object -Skip 1)
    $LASTEXITCODE = 0
    # Windows PowerShell must not turn native stderr into a terminating error.
    $ErrorActionPreference = 'Continue'
    & $exe @rest
    if (-not $?) {
        if ($LASTEXITCODE) { exit $LASTEXITCODE }
        exit 1
    }
    exit $LASTEXITCODE
} finally {
    if ($stamp) { $stamp.Dispose() }
    if ($ownsModules -and [IO.Directory]::Exists($modules)) {
        [IO.Directory]::Delete($modules, $true)
    }
    if ($scratch -and [IO.Directory]::Exists($scratch)) {
        [IO.Directory]::Delete($scratch, $true)
    }
}
