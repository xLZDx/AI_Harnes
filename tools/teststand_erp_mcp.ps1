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

# A process belongs to the stack only when that is positively known: its program file is under the stack or its
# Apache folder; or it is an interpreter whose own program token is under the stack (a virtual environment's
# python.exe starts the base interpreter with the same command line); or a PowerShell whose -File option, reached
# through known options only, names a stack script; or a cmd.exe whose /c or /k target is a stack program (the
# stack starts PostgreSQL and Redis that way); or it was started, not earlier than its parent, by a process that
# belongs. A process that only mentions the stack folder in an argument or inside a -Command text (an editor, a
# log viewer, a copy) does not belong and is never stopped. Paths may be written with either slash.
function Get-StackProcesses {
    $all = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -ne '1cv8.exe' -and $_.ProcessId -ne $PID })
    $under = [regex]::Escape($Root).Replace('\\', '[\\/]') + '[\\/]'
    $exe = '^\s*(?:"[^"]*"|\S+)'
    $program = '^\s*"?' + $under
    # -File counts only as a real option: after the program come known PowerShell options and nothing else
    $psOpts = '(?:\s+-(?:NoProfile|NoP|NoLogo|NoL|NonInteractive|NonI|NoExit|Sta|Mta)|\s+-(?:ExecutionPolicy|Ex|ep|WindowStyle|W|InputFormat|OutputFormat|Version)\s+\w+)*'
    $script = $exe + $psOpts + '\s+-File\s+"?' + $under
    $shell = $exe + '(?:\s+/[A-Za-z])*?\s+/[ck]\s+"*' + $under
    $owned = @{}
    foreach ($p in $all) {
        if (($p.ExecutablePath -like "$Root\*") -or ($p.ExecutablePath -like "$Apache\*") -or
            (($p.Name -in 'python.exe', 'node.exe', 'powershell.exe', 'cmd.exe') -and $p.CommandLine -match $program) -or
            (($p.Name -eq 'powershell.exe') -and $p.CommandLine -match $script) -or
            (($p.Name -eq 'cmd.exe') -and $p.CommandLine -match $shell)) { $owned[[int]$p.ProcessId] = $p }
    }
    do {
        $added = $false
        foreach ($p in $all) {
            $parent = $owned[[int]$p.ParentProcessId]
            if ($parent -and -not $owned.ContainsKey([int]$p.ProcessId) -and $p.CreationDate -ge $parent.CreationDate) {
                $owned[[int]$p.ProcessId] = $p; $added = $true
            }
        }
    } while ($added)
    $owned.Values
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
