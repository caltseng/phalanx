# No param block: a declared parameter would capture command arguments that prefix-match it,
# such as node -e or a literal -EnvironmentRoot, when a shim splats @args.
$ErrorActionPreference = 'Stop'
if ($args.Count -lt 3 -or [string]$args[0] -notin @('-EnvironmentRoot', '-EnvironmentRoot:') -or
    -not $args[1]) {
    throw 'usage: checks.ps1 -EnvironmentRoot <prepared environment> <command> [args...]'
}
$EnvironmentRoot = [string]$args[1]
$Command = @($args[2..($args.Count - 1)])
$exe = $Command[0]
$rest = @($Command | Select-Object -Skip 1)
$envRoot = [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $EnvironmentRoot).Path)
$worktree = (Get-Location).ProviderPath
$managed = $envRoot + '.phalanx-npm'
$candidate = $managed + '-candidate'
$browserCache = Join-Path $envRoot 'ms-playwright'
$stamp = $null
$worktreeLock = $null
$scratchDirectories = [Collections.Generic.List[string]]::new()
$ownedModules = [Collections.Generic.List[string]]::new()
$boundNode = $null
$configuredNode = $null
$originalPath = $env:Path

function Get-RegularLockfile($directory) {
    $item = Get-Item -LiteralPath (Join-Path $directory 'package-lock.json') -Force -ErrorAction SilentlyContinue
    if (-not $item -or $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "checks env stale: a regular package-lock.json is required in $directory"
    }
    $item
}

function Get-LockDigest($directory) {
    $item = Get-RegularLockfile $directory
    $text = [IO.File]::ReadAllText($item.FullName).Replace("`r`n", "`n")
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        -join ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($text)) | ForEach-Object { $_.ToString('x2') })
    } finally { $sha.Dispose() }
}

function Get-ProjectDirectory($directory, $relative) {
    foreach ($part in $relative.Split('/')) {
        $directory = Join-Path $directory $part
        $item = Get-Item -LiteralPath $directory -Force -ErrorAction SilentlyContinue
        if (-not $item) { return }
        if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "checks environment has a linked or invalid npm project directory: $directory"
        }
    }
    $directory
}

function Assert-UntrackedModules($modules) {
    # Use this checkout's index and pathspec semantics, not the caller's Git overrides.
    $overrides = @('GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE', 'GIT_IMPLICIT_WORK_TREE',
                   'GIT_LITERAL_PATHSPECS', 'GIT_GLOB_PATHSPECS', 'GIT_NOGLOB_PATHSPECS', 'GIT_ICASE_PATHSPECS')
    $saved = @{}
    try {
        foreach ($name in $overrides) {
            $value = [Environment]::GetEnvironmentVariable($name)
            if ($null -ne $value) {
                $saved[$name] = $value
                [Environment]::SetEnvironmentVariable($name, $null)
            }
        }
        $prefix = & git -C $worktree rev-parse --show-prefix
        if ($global:LASTEXITCODE -ne 0 -or $prefix) {
            throw "Cannot verify the worktree's Git index; refusing to replace $modules"
        }
        $relative = $modules.Substring($worktree.TrimEnd('\').Length + 1).Replace('\', '/')
        $tracked = & git -C $worktree ls-files --cached -- ":(top,icase,literal)$relative"
        if ($global:LASTEXITCODE -ne 0) {
            throw "Cannot verify the worktree's Git index; refusing to replace $modules"
        }
        if ($tracked) {
            throw "Git tracks node_modules or its contents; refusing to replace $modules"
        }
    } finally {
        foreach ($name in $saved.Keys) {
            [Environment]::SetEnvironmentVariable($name, $saved[$name])
        }
    }
}

function Copy-PreparedModules($source, $projectDirectory, $preparedJunctions) {
    if (-not (Test-Path -LiteralPath $source -PathType Container)) {
        throw 'checks environment is missing node_modules; use CI'
    }
    $modules = Join-Path $projectDirectory 'node_modules'
    $item = Get-Item -LiteralPath $modules -Force -ErrorAction SilentlyContinue
    if ($item) {
        if (-not $item.PSIsContainer -or
            (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -and
             ($item.LinkType -ne 'Junction' -or
              [IO.Path]::GetFullPath([string]$item.Target) -notin $preparedJunctions))) {
            throw "Unsafe node_modules; refusing to replace $modules"
        }
        Assert-UntrackedModules $modules
    }
    # Reject linked packages rather than silently omit them or copy outside the prepared tree.
    $pending = [Collections.Generic.Stack[string]]::new()
    $pending.Push($source)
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
    # Finish copying before moving any existing dependencies out of the way.
    $scratch = Join-Path $projectDirectory ('.phalanx-checks-' + [guid]::NewGuid().ToString('N'))
    $null = [IO.Directory]::CreateDirectory($scratch)
    $scratchDirectories.Add($scratch)
    $PSNativeCommandUseErrorActionPreference = $false
    & robocopy.exe $source $scratch /E /XJ /COPY:DT /R:0 /W:0 /NFL /NDL /NJH /NJS /NP
    # Native commands set the global; a caller's script-scoped LASTEXITCODE must not shadow it.
    $robocopyExit = $global:LASTEXITCODE
    if ($robocopyExit -ge 8) {
        throw "Cannot copy prepared node_modules (robocopy exit $robocopyExit); use CI"
    }
    if ($item) {
        if ($item.LinkType -eq 'Junction') {
            [IO.Directory]::Delete($modules)
        } else {
            $backup = Join-Path $projectDirectory ('.phalanx-stale-node-modules-' + [guid]::NewGuid().ToString('N'))
            [IO.Directory]::Move($modules, $backup)
            [Console]::Error.WriteLine("Moved untracked node_modules to $backup")
        }
    }
    [IO.Directory]::Move($scratch, $modules)
    $ownedModules.Add($modules)
}

function Read-PreparedJson($path) {
    $item = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
    if ($item -and -not $item.PSIsContainer -and -not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($item.FullName))
    }
}

function Assert-PreparedBrowsers($browsers) {
    $descriptor = Join-Path $envRoot 'node_modules\playwright-core\browsers.json'
    $baselinePath = Join-Path $envRoot '.phalanx-playwright-browsers.json'
    $recorded = $null
    if (Test-Path -LiteralPath $baselinePath -PathType Leaf) {
        # Windows PowerShell only parses object/array JSON at the top level.
        $recorded = (ConvertFrom-Json ('{"descriptor":' + [IO.File]::ReadAllText($baselinePath) + '}')).descriptor
    }
    $digest = $null
    $text = $null
    if ($recorded.operator_descriptor -is [string]) {
        $text = $recorded.operator_descriptor
    } elseif (Test-Path -LiteralPath $descriptor -PathType Leaf) {
        $digest = (Get-FileHash -LiteralPath $descriptor -Algorithm SHA256).Hash
    } elseif ($recorded -is [string]) {
        $text = $recorded
    }
    if ($null -ne $text) {
        $hash = [Security.Cryptography.SHA256]::Create()
        try {
            $digest = -join ($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($text)) |
                ForEach-Object { $_.ToString('x2') })
        } finally { $hash.Dispose() }
    }
    if ($null -eq $browsers.installed -or $browsers.descriptor_sha256 -cnotmatch '^[a-f0-9]{64}$' -or
        $digest -ne $browsers.descriptor_sha256 -or -not (Test-Path -LiteralPath $browserCache -PathType Container)) {
        throw 'Playwright browser cache changed or is missing; use CI'
    }
    foreach ($browserExe in $browsers.installed) {
        if ($browserExe -cnotmatch '^[a-z0-9_]+-[0-9]+/(?:[A-Za-z0-9_-]+/)?[A-Za-z0-9_-]+\.exe$') {
            throw 'Invalid prepared Playwright executable path; use CI'
        }
        $browserFile = Get-Item -LiteralPath (Join-Path $browserCache $browserExe) -Force -ErrorAction SilentlyContinue
        if (-not $browserFile -or $browserFile.PSIsContainer -or -not $browserFile.Length -or
            ($browserFile.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'Playwright browser cache changed or is missing; use CI'
        }
    }
}

try {
    # Use a byte beyond EOF as the worktree mutex without creating a lock file.
    $lockPath = (Get-RegularLockfile $worktree).FullName
    try {
        $worktreeLock = [IO.File]::Open($lockPath, 'Open', 'Read', 'Read')
        $worktreeLock.Lock([long]::MaxValue - 1, 1)
    } catch [IO.IOException], [UnauthorizedAccessException] {
        throw "Cannot lock managed checks for this worktree (another check may be running): $($_.Exception.Message)"
    }
    $actual = Get-LockDigest $worktree
    $runtimeFile = Get-Item -LiteralPath (Join-Path $envRoot 'node-runtime.txt') -Force -ErrorAction SilentlyContinue
    if ($runtimeFile) {
        if ($runtimeFile.PSIsContainer -or ($runtimeFile.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'node-runtime.txt must be a regular file'
        }
        $nodeDirectory = [IO.File]::ReadAllText($runtimeFile.FullName).Trim()
        if (-not $nodeDirectory -or [IO.Path]::GetPathRoot($nodeDirectory).Length -le 2 -or
            -not (Test-Path -LiteralPath (Join-Path $nodeDirectory 'node.exe') -PathType Leaf) -or
            -not (Test-Path -LiteralPath (Join-Path $nodeDirectory 'npm.cmd') -PathType Leaf)) {
            throw 'node-runtime.txt must name an absolute Node.js installation directory with npm'
        }
        $configuredNode = $nodeDirectory
        $env:Path = $configuredNode + ';' + $originalPath
    }
    $projects = [ordered]@{}
    $config = Get-Item -LiteralPath (Join-Path $envRoot 'nested-npm-projects.txt') -Force -ErrorAction SilentlyContinue
    if ($config) {
        if ($config.PSIsContainer -or ($config.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'nested-npm-projects.txt must be a regular file'
        }
        foreach ($line in [IO.File]::ReadAllLines($config.FullName)) {
            $name = $line.Trim(" `t")
            if (-not $name) { continue }
            if ($projects.Contains($name) -or @($name.Split('/') | Where-Object {
                $_ -cnotmatch '^(?!(?:node_modules|aux|con|nul|prn|com[0-9]|lpt[0-9])$)[a-z0-9][a-z0-9_-]*$'
            }).Count) {
                throw 'nested-npm-projects.txt requires unique, lowercase repository-relative npm directories'
            }
            $project = Get-ProjectDirectory $worktree $name
            if (-not $project) { throw "checks env stale: configured npm project is missing: $name" }
            $projects[$name] = @{ Directory = $project; Digest = (Get-LockDigest $project) }
        }
    }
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
        if (($projects.get_Count() -or $configuredNode) -and $directory -eq $envRoot) { continue }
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
                    if ($approved -and $projects.get_Count()) {
                        $branch = & git symbolic-ref --quiet --short HEAD
                        $approved = $global:LASTEXITCODE -eq 0 -and $branch -ceq $approval.branch -and
                            (& git rev-parse --verify HEAD) -ceq $approval.head
                    }
                } elseif ($null -ne $metadata.review) {
                    throw 'checks environment has unexpected candidate metadata; use CI'
                }
                if ($configuredNode -and $null -eq $metadata.runtime) { $approved = $false }
            }
            $nestedTargets = @{}
            if ($approved) {
                foreach ($entry in $projects.GetEnumerator()) {
                    $name = $entry.Key
                    $project = Get-ProjectDirectory $directory ('projects/' + $name.Replace('/', '!'))
                    $nestedStamp = if ($project) {
                        Get-Item -LiteralPath (Join-Path $project 'lock.sha256') -Force -ErrorAction SilentlyContinue
                    }
                    if (-not $nestedStamp -or $nestedStamp.PSIsContainer -or
                        ($nestedStamp.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                        [IO.File]::ReadAllText($nestedStamp.FullName).Trim() -ne $entry.Value.Digest) {
                        $approved = $false
                        break
                    }
                    $nestedTargets[$name] = Join-Path $project 'node_modules'
                }
            }
            if ($approved) {
                if ($directory -ne $envRoot) {
                    if ($null -ne $metadata.runtime) {
                        $tool = Split-Path -Leaf $exe
                        if ($tool -match '^(npm|npx)(?:\.(?:cmd|ps1))?$') {
                            $cliName = $Matches[1].ToLowerInvariant() + '-cli.js'
                            $shim = Get-Command $exe -CommandType Application,ExternalScript -ErrorAction Stop |
                                Select-Object -First 1
                            $toolDir = Split-Path -Parent $shim.Source
                            $cli = Join-Path $toolDir "node_modules\npm\bin\$cliName"
                            if (-not (Test-Path -LiteralPath $cli -PathType Leaf)) {
                                throw 'cannot locate npm JavaScript CLI for native checks; use CI'
                            }
                            $boundNode = Join-Path $toolDir 'node.exe'
                            if (-not (Test-Path -LiteralPath $boundNode -PathType Leaf)) {
                                $boundNode = (Get-Command node.exe -CommandType Application |
                                    Select-Object -First 1).Source
                            }
                            $exe = $boundNode
                            $rest = @($cli) + $rest
                        } elseif ($tool -match '^node(?:\.exe)?$') {
                            $boundNode = (Get-Command $exe -CommandType Application | Select-Object -First 1).Source
                            $exe = $boundNode
                        } else {
                            $boundNode = (Get-Command node.exe -CommandType Application | Select-Object -First 1).Source
                        }
                        $runtime = & $boundNode -p "[process.platform,process.arch,process.versions.modules].join('-')"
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
        throw 'checks env stale: root or configured nested package-lock.json differs from the provisioned env'
    }
    $preparedTargets = @($directories | ForEach-Object { [IO.Path]::GetFullPath((Join-Path $_ 'node_modules')) })
    Copy-PreparedModules $target $worktree $preparedTargets
    foreach ($entry in $projects.GetEnumerator()) {
        Copy-PreparedModules $nestedTargets[$entry.Key] $entry.Value.Directory @()
    }
    $env:PLAYWRIGHT_BROWSERS_PATH = $browserCache
    if ($boundNode) { $env:Path = (Split-Path -Parent $boundNode) + ';' + $originalPath }
    $resolved = Get-Command $exe -ErrorAction Stop | Select-Object -First 1
    $global:LASTEXITCODE = $null
    # Windows PowerShell can report $? as false for redirected native stderr even on success.
    $ErrorActionPreference = 'Continue'
    & $resolved @rest
    $succeeded = $?
    $code = $global:LASTEXITCODE
    if ($code -or ($null -ne $code -and $resolved.CommandType -eq 'Application')) { exit $code }
    if (-not $succeeded) { exit 1 }
    exit 0
} finally {
    if ($boundNode -or $configuredNode) { $env:Path = $originalPath }
    if ($stamp) { $stamp.Dispose() }
    $cleanupErrors = [Collections.Generic.List[string]]::new()
    foreach ($path in ($ownedModules.ToArray() + $scratchDirectories.ToArray())) {
        try {
            if ([IO.Directory]::Exists($path)) { [IO.Directory]::Delete($path, $true) }
        } catch [IO.IOException], [UnauthorizedAccessException] {
            $cleanupErrors.Add("${path}: $($_.Exception.Message)")
        }
    }
    if ($worktreeLock) { $worktreeLock.Dispose() }
    if ($cleanupErrors.Count) { throw ('Could not clean up prepared npm copies: ' + ($cleanupErrors -join '; ')) }
}
