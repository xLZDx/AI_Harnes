#Requires -Version 7.0
<#
.SYNOPSIS
    Separate Windows account for the evidence files (option 3 of docs/DESIGN_EVIDENCE_PROTECTION.md).
    Run by the OPERATOR. Read docs/SEPARATE_ACCOUNT.md first.

.DESCRIPTION
    Without -Apply nothing is changed: the script prints what it would do.
    -Apply (elevated) creates the writer account if it is missing and, on each selected target, saves the current
    rights and owner, makes Administrators the owner, removes inheritance, and gives: SYSTEM and Administrators full
    control, the writer account modify, the agent account read only. Other explicit entries on the target that allow
    writing are removed (the dry run lists them).
    -Undo (with -Apply to act) restores the saved rights and owners, and disables an account this script created.
    It goes on after a failure, lists what was not restored, keeps only that in the saved state and exits with 1.
    Nothing is deleted. The password is asked for with Read-Host -AsSecureString and is never stored.

.EXAMPLE
    pwsh -File tools\windows_account_setup.ps1 -RepoPath D:\Repo\project
    pwsh -File tools\windows_account_setup.ps1 -RepoPath D:\Repo\project -Protect ledger -AgentAccount <non-admin> -Apply
    pwsh -File tools\windows_account_setup.ps1 -Undo -Apply
    Several -Protect values need the script called from inside PowerShell (`& .\tools\windows_account_setup.ps1
    -Protect ledger,history`): `pwsh -File` passes the list as one string.
#>
[CmdletBinding()]
param(
    [switch]$Apply,
    [switch]$Undo,
    [switch]$AllowAdminAgent,
    [string]$AccountName = 'harness-writer',
    # The account the agent runs as: it keeps read access only.
    [string]$AgentAccount = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name,
    # The main checkout whose ledger is protected.
    [string]$RepoPath = (Get-Location).Path,
    [string]$HookStateDir = ($env:HARNESS_HOOK_STATE ? $env:HARNESS_HOOK_STATE : (Join-Path $HOME '.harness-hooks')),
    [string]$PmBridgeRoot = ($env:HARNESS_PM_BRIDGE_ROOT ? $env:HARNESS_PM_BRIDGE_ROOT : 'D:\Repo\pm-bridge'),
    [ValidateSet('ledger', 'history', 'receipts', 'pmlog', 'pmregistry', 'settings')]
    [string[]]$Protect = @('ledger', 'history', 'receipts', 'pmlog', 'pmregistry'),
    # Where the saved rights are kept for -Undo.
    [string]$BackupDir = (Join-Path $env:ProgramData 'harness-separate-account')
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$system = '*S-1-5-18'
$admins = '*S-1-5-32-544'
$manifestPath = Join-Path $BackupDir 'manifest.json'

function Invoke-Icacls([string[]]$Arguments) {
    if (-not $Apply) {
        Write-Host "  would run: icacls $($Arguments -join ' ')"
        return
    }
    & icacls.exe @Arguments | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw "icacls failed ($LASTEXITCODE): $($Arguments -join ' '). Run -Undo -Apply to restore the saved rights."
    }
}

# For -Undo: goes on after an error and returns $false instead of throwing.
function Test-IcaclsUndo([string[]]$Arguments) {
    $Arguments += '/c'
    if (-not $Apply) {
        Write-Host "  would run: icacls $($Arguments -join ' ')"
        return $true
    }
    $output = @(& icacls.exe @Arguments)
    $code = $LASTEXITCODE
    $output | Out-Host
    # with /c the exit code can be 0 although files failed: the last number of the summary line is the failed count
    $summary = [string]($output | Where-Object { $_ } | Select-Object -Last 1)
    return ($code -eq 0 -and $summary -match '(\d+)\D*$' -and [int]$Matches[1] -eq 0)
}

# Explicit entries that let anyone else write: /inheritance:r and /grant:r leave them in place.
function Get-OtherWriterSids([string]$Path, [string[]]$Keep) {
    # write, append, attributes, delete, change rights, take ownership, generic write and generic all
    $write = 0x500D0156
    $rules = (Get-Acl -LiteralPath $Path).GetAccessRules($true, $false, [Security.Principal.SecurityIdentifier])
    $rules | Where-Object {
        $_.AccessControlType -eq 'Allow' -and ([int]$_.FileSystemRights -band $write) -and
        $_.IdentityReference.Value -notin $Keep
    } | ForEach-Object { $_.IdentityReference.Value } | Select-Object -Unique
}

function Assert-Elevated {
    $principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw '-Apply needs an elevated (Run as administrator) PowerShell.'
    }
}

# A folder is protected where its writer replaces or creates files: a file-only rule would not stop a replacement.
# The PM Bridge folders also hold unrelated daemon state, so only the two files are taken there.
function Get-Targets {
    $all = [ordered]@{
        ledger     = @(Join-Path $RepoPath '.harness')
        history    = @(Join-Path $HookStateDir 'agents')
        receipts   = @(Join-Path $HookStateDir 'gpt_review_gate')
        pmlog      = @(Join-Path $PmBridgeRoot 'state\messages.jsonl')
        pmregistry = @(Join-Path $PmBridgeRoot 'config\projects.json')
        settings   = @(
            (Join-Path $HOME '.claude\settings.json'),
            (Join-Path $HOME '.claude\settings.local.json'),
            (Join-Path $HOME '.codex\hooks.json'),
            (Join-Path $HOME '.codex\config.toml'),
            (Join-Path $HOME '.harness-hooks\config.json'))
    }
    foreach ($category in $Protect) {
        foreach ($path in $all[$category]) {
            if (Test-Path -LiteralPath $path) { $path }
            else { Write-Host "skip (does not exist): $path" }
        }
    }
}

if (-not $Apply) { Write-Host 'DRY RUN: nothing is changed. Add -Apply to act.' }
else { Assert-Elevated }

if ($Undo) {
    if (-not (Test-Path -LiteralPath $manifestPath)) {
        Write-Host "No saved state at $manifestPath; nothing to undo."
        return
    }
    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    $failedTargets = @()
    $notRestored = @()
    foreach ($target in $manifest.targets) {
        Write-Host "restore: $($target.path)"
        $rightsFailed = $false
        $failedOwners = @()
        try {
            $rightsFailed = -not (Test-IcaclsUndo @((Split-Path -Parent $target.path), '/restore', $target.saved, '/l'))
        }
        catch { $rightsFailed = $true; Write-Host "  $_" }
        if ($rightsFailed) { $notRestored += "rights of $($target.path) (saved in $($target.saved))" }
        foreach ($item in $target.owners) {
            try {
                if (-not (Test-Path -LiteralPath $item.path)) { continue }
                # icacls takes a raw SID only with a leading *
                $owner = $item.owner -match '^S-1-' ? "*$($item.owner)" : $item.owner
                if (Test-IcaclsUndo @($item.path, '/setowner', $owner, '/l')) { continue }
            }
            catch { Write-Host "  $_" }
            $failedOwners += $item
            $notRestored += "owner $($item.owner) of $($item.path)"
        }
        if ($rightsFailed -or $failedOwners) {
            $failedTargets += [ordered]@{ path = $target.path; saved = $target.saved; owners = @($failedOwners) }
        }
    }

    $disableFailed = $false
    if ($manifest.createdAccount) {
        try {
            if (-not (Get-LocalUser -Name $manifest.account -ErrorAction SilentlyContinue)) {
                Write-Host "account $($manifest.account) does not exist; nothing to disable"
            }
            else {
                if ($Apply) { Disable-LocalUser -Name $manifest.account }
                Write-Host "$($Apply ? 'disabled' : 'would disable') account $($manifest.account); to remove it: Remove-LocalUser -Name $($manifest.account)"
            }
        }
        catch {
            $disableFailed = $true
            $notRestored += "account $($manifest.account) is not disabled: $_"
        }
    }

    if ($Apply) {
        # kept, not deleted: a later -Apply needs the name free
        $undone = Join-Path $BackupDir "manifest-undone-$(Get-Date -Format yyyyMMddHHmmssfff).json"
        if (-not $notRestored) { Move-Item -LiteralPath $manifestPath -Destination $undone }
        else {
            Copy-Item -LiteralPath $manifestPath -Destination $undone
            [ordered]@{ account = $manifest.account; createdAccount = $disableFailed; targets = @($failedTargets) } |
                ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $manifestPath -Encoding utf8
        }
    }
    if ($notRestored) {
        Write-Host ''
        Write-Host "NOT restored (kept in $manifestPath; fix the cause and run -Undo -Apply again):"
        $notRestored | ForEach-Object { Write-Host "  $_" }
        exit 1
    }
    return
}

if ($AgentAccount.Split('\')[-1] -eq $AccountName) { throw 'The writer account must differ from the agent account.' }
if ($Apply -and (Test-Path -LiteralPath $manifestPath)) {
    throw "Rights are already tightened (saved state at $manifestPath). Run -Undo -Apply first."
}

$targets = @(Get-Targets)
Write-Host "writer account: $AccountName"
Write-Host "agent account (read only afterwards): $AgentAccount"

if (-not $targets) { Write-Host 'No target exists; nothing to protect.'; return }
# fails here, before anything changes, if the agent account name is wrong
$agentSid = ([Security.Principal.NTAccount]$AgentAccount).Translate([Security.Principal.SecurityIdentifier]).Value
# Administrators get full control below, so an elevated process of an administrator agent keeps write access.
# Direct membership only; a nested group is not detected.
# The listing fails on some machines (orphaned or cloud accounts); unknown counts as administrator.
try {
    $agentIsAdmin = [bool](Get-LocalGroupMember -SID 'S-1-5-32-544' -ErrorAction Stop |
        Where-Object { $_.SID.Value -eq $agentSid })
}
catch {
    Write-Host "WARNING: Administrators cannot be listed; treating $AgentAccount as an administrator"
    $agentIsAdmin = $true
}
if ($agentIsAdmin) {
    if ($Apply -and -not $AllowAdminAgent) {
        throw "$AgentAccount is in Administrators: its elevated processes keep write access. Use a non-administrator agent account, or pass -AllowAdminAgent to protect unelevated processes only."
    }
    Write-Host "WARNING: $AgentAccount is in Administrators; only its unelevated processes are restricted (-Apply needs -AllowAdminAgent)"
}

$user = Get-LocalUser -Name $AccountName -ErrorAction SilentlyContinue
$exists = [bool]$user
$manifest = [ordered]@{ account = $AccountName; createdAccount = -not $exists; targets = @() }
if ($exists) {
    Write-Host "account $AccountName exists; it is not changed"
    if (-not $user.Enabled) {
        # rights granted to a disabled account leave nothing able to write the protected files
        if ($Apply) { throw "account $AccountName is disabled: enable it (Enable-LocalUser) or remove it first" }
        Write-Host "WARNING: account $AccountName is disabled; -Apply would refuse"
    }
}
elseif ($Apply) {
    $password = Read-Host -AsSecureString -Prompt "Password for the new account $AccountName"
}
else {
    Write-Host "would create local account $AccountName (password asked for, member of Users only)"
}

if ($Apply) {
    New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null
    if (-not $exists) {
        $user = New-LocalUser -Name $AccountName -Password $password -Description 'Writes harness evidence files'
    }
    # written at once, so that -Undo knows about the new account whatever fails next
    $manifest | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $manifestPath -Encoding utf8
    if (-not $exists) { Add-LocalGroupMember -SID 'S-1-5-32-545' -Member $AccountName }
}
# SYSTEM, Administrators, the agent and (once it exists) the writer get their rights from /grant:r
$keepSids = @($system.TrimStart('*'), $admins.TrimStart('*'), $agentSid)
if ($user) { $keepSids += $user.SID.Value }

$index = 0
foreach ($path in $targets) {
    $index++
    $isFolder = Test-Path -LiteralPath $path -PathType Container
    $saved = Join-Path $BackupDir "rights-$(Get-Date -Format yyyyMMddHHmmss)-$index.txt"
    Write-Host "protect: $path"

    # owners are read item by item (slow on a large folder), so only when they will be changed
    $owners = @()
    if ($Apply) {
        $items = @(Get-Item -LiteralPath $path -Force)
        if ($isFolder) { $items += @(Get-ChildItem -LiteralPath $path -Recurse -Force) }
        $owners = @($items | ForEach-Object { [ordered]@{ path = $_.FullName; owner = (Get-Acl -LiteralPath $_.FullName).GetOwner([Security.Principal.SecurityIdentifier]).Value } })
    }
    # /l: a link below a protected folder is changed itself, never what it points to
    $tree = $isFolder ? @('/t', '/l') : @()

    # saved first, and recorded before the first change, so that -Undo also covers a run that stops half-way
    Invoke-Icacls (@($path, '/save', $saved) + $tree)
    $manifest.targets += [ordered]@{ path = $path; saved = $saved; owners = $owners }
    if ($Apply) { $manifest | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $manifestPath -Encoding utf8 }

    $inherit = $isFolder ? '(OI)(CI)' : ''
    Invoke-Icacls (@($path, '/setowner', $admins) + $tree)
    Invoke-Icacls @($path, '/inheritance:r', '/grant:r', "${system}:${inherit}(F)", "${admins}:${inherit}(F)",
        "${AccountName}:${inherit}(M)", "${AgentAccount}:${inherit}(RX)")
    # the saved rights above still hold these entries, so -Undo brings them back
    foreach ($sid in @(Get-OtherWriterSids $path $keepSids)) {
        Write-Host "  explicit write entry for $sid is removed"
        Invoke-Icacls @($path, '/remove:g', "*$sid")
    }
    # children take the folder's new rights instead of keeping their own
    if ($isFolder -and (Get-ChildItem -LiteralPath $path -Force | Select-Object -First 1)) {
        Invoke-Icacls (@((Join-Path $path '*'), '/reset') + $tree)
    }
}

Write-Host ''
Write-Host 'This is not a complete boundary and there is no ledger service yet: see docs/SEPARATE_ACCOUNT.md.'
