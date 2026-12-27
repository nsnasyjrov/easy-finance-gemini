param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('desktop', 'mcp')]
    [string]$Component,

    [Parameter(Mandatory = $true)]
    [string]$BuildId,

    [string]$RuntimeRoot = (Join-Path $env:LOCALAPPDATA 'Programs\EasyFinance\runtimes')
)

$ErrorActionPreference = 'Stop'
if ($BuildId -notmatch '^easy-finance-[a-f0-9]{16}$') {
    throw 'BuildId must be an Easy Finance build identifier.'
}
$runtimePath = Join-Path $RuntimeRoot $BuildId
$manifestPath = Join-Path $runtimePath 'runtime-manifest.json'
if (-not (Test-Path -LiteralPath $manifestPath)) {
    throw "The requested isolated runtime is not prepared: $BuildId"
}
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
if ($manifest.build_id -ne $BuildId) {
    throw 'Runtime manifest does not match the requested build.'
}

# Do not start a second desktop/MCP instance that could share the bank profile,
# SQLite file, or stdio transport with an already running Easy Finance process.
$easyFinanceProcesses = Get-CimInstance Win32_Process | Where-Object {
    if ($Component -eq 'desktop') {
        $_.Name -eq 'easy-finance-desktop.exe' -or
        ($_.Name -eq 'pythonw.exe' -and $_.CommandLine -match 'easy_finance\.desktop\.app')
    } else {
        $_.Name -eq 'easy-finance.exe' -or
        ($_.Name -eq 'python.exe' -and
            $_.CommandLine -match 'easy_finance\.services\.mcp_server|easy-finance.*\bmcp\b')
    }
}
if ($easyFinanceProcesses) {
    $running = ($easyFinanceProcesses | ForEach-Object { "PID $($_.ProcessId) ($($_.Name))" }) -join ', '
    throw "Easy Finance process already exists; stop it through its normal owner before launch: $running"
}

if ($Component -eq 'desktop') {
    $entryPoint = Join-Path $runtimePath 'Scripts\easy-finance-desktop.exe'
    if (-not (Test-Path -LiteralPath $entryPoint)) { throw 'Desktop entry point is missing.' }
    & $entryPoint
} else {
    $entryPoint = Join-Path $runtimePath 'Scripts\easy-finance.exe'
    if (-not (Test-Path -LiteralPath $entryPoint)) { throw 'MCP entry point is missing.' }
    & $entryPoint mcp
}
exit $LASTEXITCODE
