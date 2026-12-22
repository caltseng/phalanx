param(
    [Parameter(Mandatory = $true)]
    [string]$Destination
)

$ErrorActionPreference = 'Stop'
if ($env:PROCESSOR_ARCHITECTURE -ne 'AMD64' -or $Destination -notmatch '^[A-Za-z]:\\') {
    throw 'Use x64 PowerShell and an absolute Windows path outside all checkouts.'
}
$Destination = [IO.Path]::GetFullPath($Destination).TrimEnd('\')
$parent = Split-Path -Parent $Destination
if (-not (Test-Path -LiteralPath $parent -PathType Container) -or (Test-Path -LiteralPath $Destination)) {
    throw 'The destination must be a new directory under an existing checks environment root.'
}

function Get-VerifiedArchive($url, $path, $algorithm, $digest) {
    Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $path -MaximumRedirection 0 -TimeoutSec 120
    if ((Get-FileHash -LiteralPath $path -Algorithm $algorithm).Hash -ne $digest) {
        throw "Unexpected $algorithm digest for $url"
    }
}

Add-Type -AssemblyName System.IO.Compression.FileSystem
$stage = Join-Path $parent ('.phalanx-pilot-checks-' + [guid]::NewGuid().ToString('N'))
$payload = Join-Path $stage 'payload'
$web = Join-Path $payload 'web'
$null = [IO.Directory]::CreateDirectory($web)
try {
    $package = Join-Path $stage 'python.nupkg'
    $pythonSource = Join-Path $stage 'python-package'
    Get-VerifiedArchive 'https://api.nuget.org/v3-flatcontainer/python/3.12.10/python.3.12.10.nupkg' $package SHA512 `
        'bbda4dcf688a94211b62d50968a91b38f305d0b8d1ecd90269f74a86f8a0a4fcebb7ca162a0753a47691eb3df0c964009bd3d8194c6fd19afae8d5fd01e1cc0f'
    [IO.Compression.ZipFile]::ExtractToDirectory($package, $pythonSource)
    [IO.Directory]::Move((Join-Path $pythonSource 'tools'), (Join-Path $payload 'python'))

    $archive = Join-Path $stage 'node.zip'
    $nodeRelease = 'node-v22.24.0-win-x64'
    Get-VerifiedArchive "https://nodejs.org/dist/v22.24.0/$nodeRelease.zip" $archive SHA256 `
        '4263b6f719b291ceec663d4416100e745429f3981e76eb97d362409e635e3366'
    [IO.Compression.ZipFile]::ExtractToDirectory($archive, $stage)
    [IO.Directory]::Move((Join-Path $stage $nodeRelease), (Join-Path $web 'runtime'))

    # This reviewed pilot lockfile has no dependencies to install.
    $null = [IO.Directory]::CreateDirectory((Join-Path $web 'node_modules'))
    Set-Content -LiteralPath (Join-Path $web 'lock.sha256') -Encoding Ascii `
        -Value 'c8dab65764c548f7a3bced7ce710478ddbc8bd9c72639aad438da3d9728b417c'
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'checks.ps1') -Destination (Join-Path $web 'prepared-checks.ps1')
    Set-Content -LiteralPath (Join-Path $web 'checks.ps1') -Encoding Ascii -Value @'
$ErrorActionPreference = 'Stop'
$originalPath = $env:Path
try {
    $runtime = Join-Path $PSScriptRoot 'runtime'
    $env:Path = "$runtime;$([Environment]::SystemDirectory)"
    & "$PSScriptRoot\prepared-checks.ps1" -EnvironmentRoot $PSScriptRoot `
        "$runtime\node.exe" "$runtime\node_modules\npm\bin\npm-cli.js" @args
    exit $global:LASTEXITCODE
} finally {
    $env:Path = $originalPath
}
'@

    $pythonVersion = & (Join-Path $payload 'python\python.exe') -I --version
    if ($LASTEXITCODE -ne 0 -or $pythonVersion -ne 'Python 3.12.10') {
        throw 'The installed CPython runtime did not report Python 3.12.10.'
    }
    $node = Join-Path $web 'runtime\node.exe'
    $nodeVersion = & $node -p "[process.platform,process.arch,process.version].join(' ')"
    if ($LASTEXITCODE -ne 0 -or $nodeVersion -ne 'win32 x64 v22.24.0') {
        throw 'The installed Node.js runtime did not report Windows x64 v22.24.0.'
    }
    $npmCli = Join-Path $web 'runtime\node_modules\npm\bin\npm-cli.js'
    & $node $npmCli --version | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'The bundled npm CLI did not start.' }

    [IO.Directory]::Move($payload, $Destination)
} finally {
    [IO.Directory]::Delete($stage, $true)
}

[ordered]@{
    'phalanx-pilot-py' = @{ checks_environment = "& `"$Destination\python\python.exe`" -E -s" }
    'phalanx-pilot-web' = @{ checks_environment = "& `"$Destination\web\checks.ps1`"" }
} | ConvertTo-Json
