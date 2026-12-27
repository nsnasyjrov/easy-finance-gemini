param(
    [string]$RuntimeRoot = (Join-Path $env:LOCALAPPDATA 'Programs\EasyFinance\runtimes')
)

$ErrorActionPreference = 'Stop'
$repositoryRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$projectRoot = Join-Path $repositoryRoot 'bank-connector'
$sourcePython = Join-Path $projectRoot '.venv\Scripts\python.exe'
$wheelDirectory = Join-Path $projectRoot 'dist\stable-wheel'

if (-not (Test-Path -LiteralPath $sourcePython)) {
    throw 'The project virtual environment is missing; refusing to build from a global Python.'
}

$identityJson = & $sourcePython -c "import json; from dataclasses import asdict; from easy_finance.build_info import get_build_info; print(json.dumps(asdict(get_build_info())))"
if ($LASTEXITCODE -ne 0) { throw 'Could not read the source build identity.' }
$identity = $identityJson | ConvertFrom-Json
if ($identity.build_id -notmatch '^easy-finance-[a-f0-9]{16}$') {
    throw 'The source build identity is malformed.'
}

New-Item -ItemType Directory -Force -Path $wheelDirectory | Out-Null
& $sourcePython -m pip wheel --no-deps --wheel-dir $wheelDirectory $projectRoot
if ($LASTEXITCODE -ne 0) { throw 'Wheel build failed.' }
$wheel = Get-ChildItem -LiteralPath $wheelDirectory -Filter 'easy_finance_connector-*.whl' |
    Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1
if (-not $wheel) { throw 'The wheel build produced no package artifact.' }

$runtimePath = Join-Path $RuntimeRoot $identity.build_id
$runtimePython = Join-Path $runtimePath 'Scripts\python.exe'
$manifestPath = Join-Path $runtimePath 'runtime-manifest.json'
if (Test-Path -LiteralPath $runtimePath) {
    if (-not (Test-Path -LiteralPath $manifestPath)) {
        throw "Runtime directory exists without a manifest: $runtimePath"
    }
    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    if ($manifest.build_id -ne $identity.build_id) {
        throw 'Existing runtime identity does not match the requested build.'
    }
} else {
    New-Item -ItemType Directory -Force -Path $RuntimeRoot | Out-Null
    & $sourcePython -m venv $runtimePath
    if ($LASTEXITCODE -ne 0) { throw 'Isolated runtime creation failed.' }
    $runtimePython = Join-Path $runtimePath 'Scripts\python.exe'
    & $runtimePython -m pip install --disable-pip-version-check $wheel.FullName
    if ($LASTEXITCODE -ne 0) { throw 'Installing the wheel into the isolated runtime failed.' }
    $manifest = [ordered]@{
        package_version = $identity.package_version
        source_version = $identity.source_version
        build_id = $identity.build_id
        source_hash = $identity.source_hash
        wheel_sha256 = (Get-FileHash -LiteralPath $wheel.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
        prepared_at_utc = [DateTime]::UtcNow.ToString('o')
    }
    $manifestJson = $manifest | ConvertTo-Json -Depth 4
    [System.IO.File]::WriteAllText(
        $manifestPath,
        $manifestJson + [Environment]::NewLine,
        [System.Text.UTF8Encoding]::new($false)
    )
}

$runtimeIdentityJson = & $runtimePython -c "from easy_finance.build_info import get_build_info; print(get_build_info().build_id)"
if ($LASTEXITCODE -ne 0 -or $runtimeIdentityJson.Trim() -ne $identity.build_id) {
    throw 'The installed runtime identity does not match the source build.'
}
Write-Output "Prepared isolated Easy Finance runtime: $runtimePath"
Write-Output "Build ID: $($identity.build_id)"
Write-Output "Source hash: $($identity.source_hash)"
Write-Output 'Desktop and MCP entry points share this immutable, versioned environment.'
