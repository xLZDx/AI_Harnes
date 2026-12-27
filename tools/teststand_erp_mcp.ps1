<#
.SYNOPSIS
  Pause, resume or show the ERP_MCP test stack on the test-stand laptop. Runs ON the stand (teststand.py copies it).
  Pause  : disables the two autostart tasks (the stack task re-runs hourly, so stopping alone does not hold),
           then stops only processes that belong to D:\1c\mcp or its Apache; PostgreSQL is stopped with pg_ctl.
  Resume : enables the tasks and starts them; the project's own run-mcp-stack.ps1 brings every component up.
  The 1C client (1cv8.exe) is never touched: it may hold unsaved work.
#>
param([Parameter(Mandatory = $true)][ValidateSet('Pause', 'Resume', 'Status')][string]$Action)
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
$Root = 'D:\1c\mcp'
$Apache = 'D:\1c\env\apache24'
$Tasks = 'ERP_MCP_Ivan_Stack', 'ERP_MCP_CloudflareTunnel_ivan'
$Ports = [ordered]@{ postgres = 18432; redis = 19379; apache = 8088; proxy8191 = 8191; proxy8192 = 8192; proxy8193 = 8193
                     sidecar = 21768; idp = 21080; gateway = 21000; tunnel = 21090 }

function Get-StackProcesses {
    Get-CimInstance Win32_Process | Where-Object {
        $_.Name -ne '1cv8.exe' -and $_.ProcessId -ne $PID -and (
            ($_.ExecutablePath -like "$Root\*") -or ($_.ExecutablePath -like "$Apache\*") -or
            (($_.Name -in 'python.exe', 'node.exe', 'powershell.exe', 'cmd.exe') -and $_.CommandLine -like "*$Root\*"))
    }
}
function Show-Status {
    foreach ($t in $Tasks) { "task {0}: {1}" -f $t, (Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue).State }
    $open = @($Ports.Keys | Where-Object { Get-NetTCPConnection -State Listen -LocalPort $Ports[$_] -ErrorAction SilentlyContinue })
    "ports listening: {0} of {1} ({2})" -f $open.Count, $Ports.Count, ($open -join ', ')
    $procs = @(Get-StackProcesses)
    "stack processes: {0}, {1} MB" -f $procs.Count, [math]::Round((($procs | Measure-Object WorkingSetSize -Sum).Sum) / 1MB)
    $onec = @(Get-Process 1cv8 -ErrorAction SilentlyContinue)
    "1C client (not managed): {0} process(es), {1} MB" -f $onec.Count, [math]::Round((($onec | Measure-Object WorkingSet64 -Sum).Sum) / 1MB)
}

if ($Action -eq 'Pause') {
    foreach ($t in $Tasks) {
        Stop-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
        Disable-ScheduledTask -TaskName $t -ErrorAction Stop | Out-Null
    }
    $pg = Get-CimInstance Win32_Process -Filter "Name='postgres.exe'" | Where-Object { $_.ExecutablePath -like "$Root\*" -and $_.CommandLine -match '-D' } | Select-Object -First 1
    if ($pg -and $pg.CommandLine -match '-D\s+"?([^"]+?)"?(\s|$)') {
        $ctl = Join-Path (Split-Path $pg.ExecutablePath) 'pg_ctl.exe'
        & $ctl stop -D $Matches[1] -m fast -w -t 30 2>&1 | ForEach-Object { "pg_ctl: $_" }
    }
    for ($pass = 0; $pass -lt 3; $pass++) {
        $left = @(Get-StackProcesses)
        if (-not $left) { break }
        $left | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
        Start-Sleep -Seconds 2
    }
    'ERP_MCP: PAUSED'
}
elseif ($Action -eq 'Resume') {
    foreach ($t in $Tasks) { Enable-ScheduledTask -TaskName $t -ErrorAction Stop | Out-Null; Start-ScheduledTask -TaskName $t -ErrorAction Stop }
    $deadline = (Get-Date).AddSeconds(240)
    while ((Get-Date) -lt $deadline) {
        if (Get-NetTCPConnection -State Listen -LocalPort 21090 -ErrorAction SilentlyContinue) { break }
        Start-Sleep -Seconds 5
    }
    if (-not (Get-NetTCPConnection -State Listen -LocalPort 21090 -ErrorAction SilentlyContinue)) {
        'ERP_MCP: RESUME FAILED (port 21090 is not listening after 240 s)'
        Show-Status
        exit 1
    }
    'ERP_MCP: RESUME requested'
}
Show-Status
