"""Standalone Windows helper bundled as source so recovery does not need the app runtime."""

APPLY_UPDATE_SCRIPT = r'''param(
    [string]$ConfigPath = '',
    [switch]$Recover,
    [int]$WaitPid = 0
)
$ErrorActionPreference = 'Stop'
$Utf8 = New-Object System.Text.UTF8Encoding($false)
if (-not $ConfigPath) {
    $ConfigPath = [System.IO.Path]::ChangeExtension($MyInvocation.MyCommand.Path, '.config.json')
}

function Extend-Path([string]$Path) {
    if ($Path.StartsWith('\\?\')) { return $Path }
    if ($Path.StartsWith('\\')) { return '\\?\UNC\' + $Path.Substring(2) }
    return '\\?\' + $Path
}

function Test-InstallItem([string]$Path) {
    $Extended = Extend-Path $Path
    [System.IO.File]::Exists($Extended) -or [System.IO.Directory]::Exists($Extended)
}

function Read-Json([string]$Path) {
    try { [System.IO.File]::ReadAllText((Extend-Path $Path), $Utf8) | ConvertFrom-Json } catch { $null }
}

function Write-Json([string]$Path, $Value) {
    $Tmp = "$Path.$PID.tmp"
    $ExtTmp = Extend-Path $Tmp
    $ExtPath = Extend-Path $Path
    $Bytes = $Utf8.GetBytes(($Value | ConvertTo-Json -Depth 12 -Compress))
    $File = [System.IO.File]::Open($ExtTmp, 'Create', 'Write', 'None')
    try {
        $File.Write($Bytes, 0, $Bytes.Length)
        $File.Flush($true)
    } finally { $File.Dispose() }
    if ([System.IO.File]::Exists($ExtPath)) {
        [System.IO.File]::Replace($ExtTmp, $ExtPath, [NullString]::Value)
    } else { [System.IO.File]::Move($ExtTmp, $ExtPath) }
}

function Open-Config([string]$Path) {
    $Value = Read-Json $Path
    if (-not $Value -or $Value.protocol -ne 1 -or $Value.token -cnotmatch '^[a-f0-9]{32}$') { return }
    if (-not $Value.app_dir -or -not $Value.transaction_dir -or -not $Value.manifest) { return }
    if ([string]$Value.exe_name -notmatch '^[a-z0-9_.-]+\.exe$') { return }
    foreach ($Item in @($Value.manifest)) {
        if ([string]$Item.name -notmatch '^[a-z0-9_.-]+$' -or
            @('.', '..', 'data', 'tools', '_update_transaction') -contains $Item.name -or
            $Item.original_present -isnot [bool]) { return }
    }
    return $Value
}

$Cfg = Open-Config $ConfigPath
if (-not $Cfg) {
    $BackupConfig = [System.IO.Path]::ChangeExtension($ConfigPath, '.backup.json')
    $Cfg = Open-Config $BackupConfig
}
if (-not $Cfg) { throw "Missing or damaged updater recovery configuration: $ConfigPath" }

$App = [string]$Cfg.app_dir
$Transaction = [string]$Cfg.transaction_dir
$Staged = [string]$Cfg.staged_dir
$Exe = Join-Path $App ([string]$Cfg.exe_name)
$Backup = Join-Path $Transaction 'backup'
$Restore = Join-Path $Transaction 'restore'
$PhasePath = Join-Path $Transaction 'phase.json'
$CommittedPath = Join-Path $Transaction 'committed.json'
$RolledBackPath = Join-Path $Transaction 'rolled_back.json'
$ReadyPath = [string]$Cfg.ready_path
$UiReadyPath = [string]$Cfg.app_ready_path

function Write-UpdateLog([string]$Message) {
    try {
        [System.IO.Directory]::CreateDirectory((Extend-Path ([System.IO.Path]::GetDirectoryName($Cfg.log_path)))) | Out-Null
        $Line = "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $Message" + [Environment]::NewLine
        [System.IO.File]::AppendAllText((Extend-Path $Cfg.log_path), $Line, $Utf8)
    } catch {}
}

function Write-Phase([string]$Phase) {
    $State = @{ token = $Cfg.token; phase = $Phase }
    if ($Phase -eq 'committed') { $State.version = $Cfg.expected_version }
    if ($Phase -eq 'rolled_back') { $State.version = $Cfg.previous_version }
    Write-Json $PhasePath $State
    Write-UpdateLog "Phase: $Phase"
}

function Remove-InstallItem([string]$Path) {
    $Extended = Extend-Path $Path
    if ([System.IO.Directory]::Exists($Extended)) { [System.IO.Directory]::Delete($Extended, $true) }
    elseif ([System.IO.File]::Exists($Extended)) { [System.IO.File]::Delete($Extended) }
}

function Move-InstallItem([string]$Source, [string]$Destination) {
    for ($Attempt = 0; $Attempt -lt 10; $Attempt++) {
        try {
            if ([System.IO.Directory]::Exists((Extend-Path $Source))) {
                [System.IO.Directory]::Move((Extend-Path $Source), (Extend-Path $Destination))
            } else { [System.IO.File]::Move((Extend-Path $Source), (Extend-Path $Destination)) }
            return
        } catch {
            if ($Attempt -eq 9) { throw }
            Start-Sleep -Milliseconds 250
        }
    }
}

function Copy-InstallItem([string]$Source, [string]$Destination) {
    if ([System.IO.Directory]::Exists((Extend-Path $Source))) {
        [System.IO.Directory]::CreateDirectory((Extend-Path $Destination)) | Out-Null
        foreach ($Child in [System.IO.Directory]::GetFileSystemEntries((Extend-Path $Source))) {
            $Name = [System.IO.Path]::GetFileName($Child)
            Copy-InstallItem (Join-Path $Source $Name) (Join-Path $Destination $Name)
        }
    } else { [System.IO.File]::Copy((Extend-Path $Source), (Extend-Path $Destination)) }
}

function Get-StagedFiles([string]$Path) {
    $Extended = Extend-Path $Path
    $Attributes = [System.IO.File]::GetAttributes($Extended)
    if (($Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "Unexpected reparse point in staging: $Path"
    }
    if (($Attributes -band [System.IO.FileAttributes]::Directory) -ne 0) {
        foreach ($Child in [System.IO.Directory]::GetFileSystemEntries($Extended)) { Get-StagedFiles $Child }
    } else { $Path }
}

function Test-StagedContent {
    $FileCount = 0
    foreach ($Item in @($Cfg.manifest)) {
        $Entry = Join-Path $Staged $Item.name
        if (-not (Test-InstallItem $Entry)) { throw "Missing required staged item: $($Item.name)" }
        $FileCount += @(Get-StagedFiles $Entry).Count
    }
    if ($FileCount -ne @($Cfg.staged_files | Where-Object { $_ }).Count) {
        throw 'The set of files in staging changed during preflight.'
    }
    $Hasher = [System.Security.Cryptography.SHA256]::Create()
    try {
        foreach ($Record in @($Cfg.staged_files)) {
            if (-not $Record) { continue }
            $Path = Join-Path $Staged $Record.path
            $Stream = [System.IO.File]::OpenRead((Extend-Path $Path))
            try {
                $Digest = [System.BitConverter]::ToString($Hasher.ComputeHash($Stream)).Replace('-', '').ToLowerInvariant()
                if ($Stream.Length -ne $Record.size -or $Digest -cne $Record.sha256) {
                    throw "Changed staged file: $($Record.path)"
                }
            } finally { $Stream.Dispose() }
        }
    } finally { $Hasher.Dispose() }
    [System.IO.Directory]::CreateDirectory((Extend-Path $Backup)) | Out-Null
    $Probe = Join-Path $Backup (".wt-" + $PID)
    Write-Json $Probe @{ token = $Cfg.token }
    [System.IO.File]::Delete((Extend-Path $Probe))
}

function Take-Mutex($Mutex, [int]$TimeoutMs) {
    try { $Mutex.WaitOne($TimeoutMs) } catch [System.Threading.AbandonedMutexException] { $true }
}

function Wait-OldProcess([int]$ProcessId) {
    if ($ProcessId -le 0) { return }
    $OldProcess = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($OldProcess -and -not $OldProcess.WaitForExit([int]$Cfg.wait_timeout_seconds * 1000)) {
        throw "Process PID $ProcessId did not exit. No files modified."
    }
}

function Start-InstalledApp {
    if (-not [System.IO.File]::Exists($Exe)) { return }
    $OldToken = [Environment]::GetEnvironmentVariable('T2Y_UPDATE_TRANSACTION_TOKEN', 'Process')
    $OldHome = [Environment]::GetEnvironmentVariable('ZIDONGBANYUN_HOME', 'Process')
    try {
        [Environment]::SetEnvironmentVariable('T2Y_UPDATE_TRANSACTION_TOKEN', [string]$Cfg.token, 'Process')
        [Environment]::SetEnvironmentVariable('ZIDONGBANYUN_HOME', [string]$Cfg.portable_home, 'Process')
        $StartArgs = @{ FilePath = $Exe; WorkingDirectory = $App; PassThru = $true }
        $LaunchArgs = @($Cfg.launch_args | Where-Object { $_ })
        if ($LaunchArgs.Count -gt 0) { $StartArgs.ArgumentList = $LaunchArgs }
        Start-Process @StartArgs
    } finally {
        [Environment]::SetEnvironmentVariable('T2Y_UPDATE_TRANSACTION_TOKEN', $OldToken, 'Process')
        [Environment]::SetEnvironmentVariable('ZIDONGBANYUN_HOME', $OldHome, 'Process')
    }
}

function Restore-OldFiles {
    Write-Phase 'rolling_back'
    [System.IO.Directory]::CreateDirectory((Extend-Path $Restore)) | Out-Null
    foreach ($Item in @($Cfg.manifest)) {
        $Current = Join-Path $App $Item.name
        $Saved = Join-Path $Backup $Item.name
        if (Test-InstallItem $Saved) {
            # Keep the backup intact. A second interruption can replay this item from scratch.
            $Restored = Join-Path $Restore $Item.name
            Remove-InstallItem $Restored
            Copy-InstallItem $Saved $Restored
            if ($Item.name -eq $Cfg.exe_name -and [System.IO.File]::Exists((Extend-Path $Current))) {
                [System.IO.File]::Replace((Extend-Path $Restored), (Extend-Path $Current), [NullString]::Value)
            } else {
                Remove-InstallItem $Current
                Move-InstallItem $Restored $Current
            }
        } elseif (-not $Item.original_present) {
            Remove-InstallItem $Current
        } elseif (-not (Test-InstallItem $Current)) {
            throw "Original program item missing from both the installation and backup: $($Item.name)"
        }
    }
    Write-Json $RolledBackPath @{ token = $Cfg.token; version = $Cfg.previous_version; phase = 'rolled_back' }
    Write-Phase 'rolled_back'
}

$Mutex = New-Object System.Threading.Mutex($false, $Cfg.mutex_name)
$AppMutex = New-Object System.Threading.Mutex($false, $Cfg.app_mutex_name)
$OwnMutex = $false
$OwnAppMutex = $false
$Launched = $null
try {
    $OwnMutex = Take-Mutex $Mutex 0
    if (-not $OwnMutex) { exit 2 }
    foreach ($ReceiptPath in @($CommittedPath, $PhasePath)) {
        $Commit = Read-Json $ReceiptPath
        if ($Commit -and $Commit.token -ceq $Cfg.token -and $Commit.phase -ceq 'committed' -and
            $Commit.version -ceq $Cfg.expected_version) {
            # Either durable copy of the UI commitment prevents rollback during interrupted cleanup.
            if ($Recover) { Write-UpdateLog 'Update already committed. No recovery required.' }
            exit 0
        }
    }
    if (-not $Recover) {
        Test-StagedContent
        Write-Phase 'prepared'
        Write-Json $ReadyPath @{ token = $Cfg.token; pid = $PID }
        Wait-OldProcess ([int]$Cfg.target_pid)
    } else { Wait-OldProcess $WaitPid }
    $OwnAppMutex = Take-Mutex $AppMutex 5000
    if (-not $OwnAppMutex) { throw 'The installation is running. Close it before recovering or updating.' }

    if ($Recover) {
        Restore-OldFiles
        $AppMutex.ReleaseMutex()
        $OwnAppMutex = $false
        Start-InstalledApp | Out-Null
        exit 0
    }

    foreach ($Item in @($Cfg.manifest)) {
        $Current = Join-Path $App $Item.name
        if ($Item.original_present -ne (Test-InstallItem $Current)) {
            throw "Installation contents changed during handoff: $($Item.name)"
        }
    }
    try {
        Write-Phase 'swapping'
        foreach ($Item in @($Cfg.manifest)) {
            $Current = Join-Path $App $Item.name
            $Next = Join-Path $Staged $Item.name
            $Saved = Join-Path $Backup $Item.name
            if ($Item.name -eq $Cfg.exe_name -and $Item.original_present) {
                # Replace the bootloader last and without a moment when the EXE does not exist.
                [System.IO.File]::Replace((Extend-Path $Next), (Extend-Path $Current), (Extend-Path $Saved))
            } else {
                if ($Item.original_present) { Move-InstallItem $Current $Saved }
                Move-InstallItem $Next $Current
            }
        }
        Write-Phase 'awaiting_ui'
        $AppMutex.ReleaseMutex()
        $OwnAppMutex = $false
        if ([int]$Cfg.health_check_ms -gt 0) {
            $Launched = Start-InstalledApp
            if (-not $Launched) { throw "Missing relaunch executable after update copy: $Exe" }
            $Watch = [System.Diagnostics.Stopwatch]::StartNew()
            $Confirmed = $false
            while ($Watch.ElapsedMilliseconds -lt [int]$Cfg.health_check_ms) {
                $Launched.Refresh()
                if ($Launched.HasExited) { throw "Updated app exited during startup: $($Launched.ExitCode)" }
                $Receipt = Read-Json $UiReadyPath
                if ($Receipt -and $Receipt.token -ceq $Cfg.token -and
                    $Receipt.pid -eq $Launched.Id -and $Receipt.version -ceq $Cfg.expected_version) {
                    $Confirmed = $true
                    break
                }
                Start-Sleep -Milliseconds 200
            }
            if (-not $Confirmed) { throw 'The authorized frontend did not confirm the expected version.' }
        }
        Write-Json $CommittedPath @{ token = $Cfg.token; version = $Cfg.expected_version; phase = 'committed' }
    } catch {
        Write-UpdateLog "Update interrupted: $($_.Exception.Message)"
        if ($Launched -and -not $Launched.HasExited) {
            $Launched.Kill()
            if (-not $Launched.WaitForExit(5000)) { throw 'Unready update app did not exit before recovery.' }
        }
        if (-not $OwnAppMutex) { $OwnAppMutex = Take-Mutex $AppMutex 5000 }
        if (-not $OwnAppMutex) { throw 'Could not acquire the installation lock for recovery.' }
        Restore-OldFiles
        $AppMutex.ReleaseMutex()
        $OwnAppMutex = $false
        Start-InstalledApp | Out-Null
        exit 1
    }

    # Cleanup after the separately flushed commit receipt. A cleanup error must never roll back.
    Write-Phase 'committed'
    Remove-InstallItem $Backup
    Remove-InstallItem $Staged
    if ($Cfg.cleanup_dir -and $Cfg.cleanup_dir -ne $Staged) { Remove-InstallItem $Cfg.cleanup_dir }
    Write-UpdateLog 'Expected frontend version confirmed. Update committed.'
} catch {
    Write-UpdateLog "Updater error: $($_.Exception.Message)"
    throw
} finally {
    if ($OwnAppMutex) { $AppMutex.ReleaseMutex() }
    if ($OwnMutex) { $Mutex.ReleaseMutex() }
    $AppMutex.Dispose()
    $Mutex.Dispose()
}
'''
