param(
    [string]$ProjectRoot = (Split-Path -Parent $PSScriptRoot),
    [string]$BuildId,
    [string]$RuntimeRoot = (Join-Path $env:LOCALAPPDATA 'Programs\EasyFinance\runtimes'),
    [string]$DesktopPath = [Environment]::GetFolderPath('Desktop'),
    [string]$BackupRoot = (Join-Path $env:LOCALAPPDATA 'EasyFinance\backups\shortcuts'),
    [ValidateRange(1, 100)]
    [int]$MaxBackups = 10
)

$ErrorActionPreference = 'Stop'
$launcher = Join-Path $ProjectRoot 'bank-connector\.venv\Scripts\easy-finance-desktop.exe'
if ($BuildId) {
    if ($BuildId -notmatch '^easy-finance-[a-f0-9]{16}$') {
        throw 'BuildId must be an Easy Finance build identifier.'
    }
    $runtimePath = Join-Path $RuntimeRoot $BuildId
    $manifestPath = Join-Path $runtimePath 'runtime-manifest.json'
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        throw "The requested isolated runtime is not prepared: $BuildId"
    }
    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    if ($manifest.build_id -ne $BuildId) {
        throw 'Runtime manifest does not match the requested build.'
    }
    $launcher = Join-Path $runtimePath 'Scripts\easy-finance-desktop.exe'
}
$icon = Join-Path $ProjectRoot 'assets\easy-finance.ico'
$shortcutPath = Join-Path $DesktopPath 'Easy Finance.lnk'

if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
    throw "Desktop launcher not found: $launcher"
}
if (-not (Test-Path -LiteralPath $icon -PathType Leaf)) {
    throw "Icon not found: $icon. Restore the project icon asset first."
}
if (-not (Test-Path -LiteralPath $DesktopPath -PathType Container)) {
    throw "Desktop directory not found: $DesktopPath"
}

if (Test-Path -LiteralPath $shortcutPath) {
    $existing = Get-Item -LiteralPath $shortcutPath -Force
    if (-not $existing.PSIsContainer -and
        -not ($existing.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        New-Item -ItemType Directory -Force -Path $BackupRoot | Out-Null
        $timestamp = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssfffZ')
        $backupPath = Join-Path $BackupRoot "Easy Finance_$timestamp.lnk"
        Copy-Item -LiteralPath $shortcutPath -Destination $backupPath
    } elseif ($existing.PSIsContainer) {
        throw "Shortcut path is not a file: $shortcutPath"
    } else {
        throw "Refusing to back up a reparse-point shortcut: $shortcutPath"
    }
}

$shell = $null
$shortcut = $null
try {
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $shortcut.TargetPath = $launcher
    $shortcut.WorkingDirectory = if ($BuildId) { $runtimePath } else {
        Join-Path $ProjectRoot 'bank-connector'
    }
    $shortcut.IconLocation = "$icon,0"
    $shortcut.Description = 'Start the local Easy Finance desktop tunnel launcher'
    $shortcut.Save()
} finally {
    if ($shortcut) { [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($shortcut) }
    if ($shell) { [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($shell) }
}

if (Test-Path -LiteralPath $BackupRoot -PathType Container) {
    $backups = Get-ChildItem -LiteralPath $BackupRoot -File -Filter 'Easy Finance_*.lnk' |
        Sort-Object LastWriteTimeUtc -Descending
    $backups | Select-Object -Skip $MaxBackups | Remove-Item -Force
}
Write-Output "Created $shortcutPath"
if ($BuildId) { Write-Output "Build ID: $BuildId" }
