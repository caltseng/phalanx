# No param block: a declared parameter would capture command arguments that prefix-match it,
# such as node -e or a literal -EnvironmentRoot, when a shim splats @args.
$ErrorActionPreference = 'Stop'
if ($args.Count -lt 3 -or [string]$args[0] -notin @('-EnvironmentRoot', '-EnvironmentRoot:') -or
    -not $args[1]) {
    throw 'usage: checks.ps1 -EnvironmentRoot <prepared environment> <command> [args...]'
}
$EnvironmentRoot = [string]$args[1]
$Command = @($args[2..($args.Count - 1)])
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
$candidate = $managed + '-candidate'
$browserCache = Join-Path $envRoot 'ms-playwright'
$stamp = $null
$scratch = $null
$ownsModules = $false

function Read-PreparedJson($path) {
    $item = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
    if ($item -and -not $item.PSIsContainer -and -not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($item.FullName))
    }
}

function Assert-PreparedBrowsers($browsers) {
    $descriptor = Join-Path $envRoot 'node_modules\playwright-core\browsers.json'
    if (Test-Path -LiteralPath $descriptor -PathType Leaf) {
        $digest = (Get-FileHash -LiteralPath $descriptor -Algorithm SHA256).Hash
    } else {
        $baselinePath = Join-Path $envRoot '.phalanx-playwright-browsers.json'
        if (Test-Path -LiteralPath $baselinePath -PathType Leaf) {
            # Windows PowerShell only parses object/array JSON at the top level.
            $baseline = ConvertFrom-Json ('{"descriptor":' + [IO.File]::ReadAllText($baselinePath) + '}')
            $hash = [Security.Cryptography.SHA256]::Create()
            try {
                $digest = -join ($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($baseline.descriptor)) |
                    ForEach-Object { $_.ToString('x2') })
            } finally { $hash.Dispose() }
        }
    }
    if ($null -eq $browsers.installed -or $browsers.descriptor_sha256 -cnotmatch '^[a-f0-9]{64}$' -or
        $digest -ne $browsers.descriptor_sha256 -or -not (Test-Path -LiteralPath $browserCache -PathType Container)) {
        throw 'Playwright browser cache changed or is missing; use CI'
    }
    foreach ($revision in $browsers.installed) {
        if ($revision -cnotmatch '^[a-z0-9_]+-[0-9]+$' -or
            -not (Test-Path -LiteralPath (Join-Path $browserCache $revision) -PathType Container)) {
            throw 'Playwright browser cache changed or is missing; use CI'
        }
    }
}

try {
    $directories = @($envRoot)
    $owner = Get-Item -LiteralPath (Join-Path $envRoot '.phalanx-npm-owner') -Force -ErrorAction SilentlyContinue
    if ($owner -and -not $owner.PSIsContainer -and -not ($owner.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        $token = [IO.File]::ReadAllText($owner.FullName)
        if ($token -cmatch '^"[0-9a-f]{32}"$') {
            foreach ($sibling in @($candidate, $managed)) {
                if (-not (Test-Path -LiteralPath $sibling -PathType Container) -or
                    ((Get-Item -LiteralPath $sibling -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) { continue }
                $marker = Get-Item -LiteralPath (Join-Path $sibling '.phalanx-npm-owner') -Force -ErrorAction SilentlyContinue
                if ($marker -and -not $marker.PSIsContainer -and
                    -not ($marker.Attributes -band [IO.FileAttributes]::ReparsePoint) -and
                    [IO.File]::ReadAllText($marker.FullName) -ceq $token) {
                    $directories = @($sibling) + $directories
                }
            }
        }
    }
    foreach ($directory in $directories) {
        $stampPath = Join-Path $directory 'lock.sha256'
        if (-not (Test-Path -LiteralPath $stampPath -PathType Leaf)) { continue }
        if ((Get-Item -LiteralPath $stampPath -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw 'checks environment has a linked lock stamp; use CI'
        }
        # Readers share the stamp; refresh cannot retire it until managed checks finish.
        $stamp = [IO.StreamReader]::new([IO.File]::Open($stampPath, 'Open', 'Read', 'Read'))
        if ($actual -eq $stamp.ReadToEnd().Trim().ToLowerInvariant()) {
            $approved = $true
            if ($directory -ne $envRoot) {
                $metadata = Read-PreparedJson (Join-Path $directory 'managed-checks.json')
                if (-not $metadata -or -not $metadata.PSObject.Properties['runtime'] -or
                    -not $metadata.PSObject.Properties['review'] -or -not $metadata.PSObject.Properties['playwright']) {
                    throw 'checks environment is missing managed metadata; use CI'
                }
                if ($directory -eq $candidate) {
                    $approval = Read-PreparedJson (Join-Path $envRoot 'reviewed-candidate.json')
                    $approved = $approval.branch -is [string] -and $approval.branch -and
                        $approval.head -cmatch '^([a-f0-9]{40}|[a-f0-9]{64})$' -and
                        $approval.branch -ceq $metadata.review.branch -and $approval.head -ceq $metadata.review.head
                } elseif ($null -ne $metadata.review) {
                    throw 'checks environment has unexpected candidate metadata; use CI'
                }
            }
            if ($approved) {
                if ($directory -ne $envRoot) {
                    if ($null -ne $metadata.runtime) {
                        $runtime = & node -p "[process.platform,process.arch,process.versions.modules].join('-')"
                        if ($global:LASTEXITCODE -ne 0 -or $runtime -cne $metadata.runtime) {
                            throw 'checks environment uses a different Node platform or ABI; use CI'
                        }
                    }
                    if ($null -ne $metadata.playwright) { Assert-PreparedBrowsers $metadata.playwright }
                }
                $target = [IO.Path]::GetFullPath((Join-Path $directory 'node_modules'))
                break
            }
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
    # Native commands set the global; a caller's script-scoped LASTEXITCODE must not shadow it.
    $robocopyExit = $global:LASTEXITCODE
    if ($robocopyExit -ge 8) {
        throw "Cannot copy prepared node_modules (robocopy exit $robocopyExit); use CI"
    }
    [IO.Directory]::Move($scratch, $modules)
    $ownsModules = $true
    $env:PLAYWRIGHT_BROWSERS_PATH = $browserCache
    $exe = $Command[0]
    $rest = @($Command | Select-Object -Skip 1)
    $global:LASTEXITCODE = 0
    # Windows PowerShell must not turn native stderr into a terminating error.
    $ErrorActionPreference = 'Continue'
    & $exe @rest
    $succeeded = $?
    $code = $global:LASTEXITCODE
    if (-not $succeeded -and -not $code) { $code = 1 }
    exit $code
} finally {
    if ($stamp) { $stamp.Dispose() }
    if ($ownsModules -and [IO.Directory]::Exists($modules)) {
        [IO.Directory]::Delete($modules, $true)
    }
    if ($scratch -and [IO.Directory]::Exists($scratch)) {
        [IO.Directory]::Delete($scratch, $true)
    }
}
