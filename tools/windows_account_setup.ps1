#Requires -Version 7.0
<#
.SYNOPSIS
    Separate Windows account for the evidence files (option 3 of docs/DESIGN_EVIDENCE_PROTECTION.md).
    Run by the OPERATOR. Read docs/SEPARATE_ACCOUNT.md first.

.DESCRIPTION
    Without -Apply nothing is changed: the script prints what it would do.
    -Apply (elevated) creates the writer account if it is missing and, on each selected target, saves the current
    rights and owner, makes Administrators the owner, removes inheritance, and gives: SYSTEM and Administrators full
    control, the writer account modify, the agent account read only.
    -Undo (with -Apply to act) restores the saved rights and owners, and disables an account this script created.
    Nothing is deleted. The password is asked for with Read-Host -AsSecureString and is never stored.

.EXAMPLE
    pwsh -File tools\windows_account_setup.ps1 -RepoPath D:\Repo\project
    pwsh -File tools\windows_account_setup.ps1 -RepoPath D:\Repo\project -Protect ledger -Apply
    pwsh -File tools\windows_account_setup.ps1 -Undo -Apply
    Several -Protect values need the script called from inside PowerShell (`& .\tools\windows_account_setup.ps1
    -Protect ledger,history`): `pwsh -File` passes the list as one string.
#>
[CmdletBinding()]
param(
    [switch]$Apply,
    [switch]$Undo,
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
    foreach ($target in $manifest.targets) {
        Write-Host "restore: $($target.path)"
        Invoke-Icacls @((Split-Path -Parent $target.path), '/restore', $target.saved)
        foreach ($item in $target.owners) {
            if (Test-Path -LiteralPath $item.path) { Invoke-Icacls @($item.path, '/setowner', $item.owner) }
        }
    }
    if ($manifest.createdAccount) {
        if ($Apply) { Disable-LocalUser -Name $manifest.account }
        Write-Host "$($Apply ? 'disabled' : 'would disable') account $($manifest.account); to remove it: Remove-LocalUser -Name $($manifest.account)"
    }
    if ($Apply) {
        # kept, not deleted: a later -Apply needs the name free
        Move-Item -LiteralPath $manifestPath -Destination (Join-Path $BackupDir "manifest-undone-$(Get-Date -Format yyyyMMddHHmmss).json")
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

$exists = [bool](Get-LocalUser -Name $AccountName -ErrorAction SilentlyContinue)
if ($exists) {
    Write-Host "account $AccountName exists; it is not changed"
}
elseif ($Apply) {
    $password = Read-Host -AsSecureString -Prompt "Password for the new account $AccountName"
    New-LocalUser -Name $AccountName -Password $password -Description 'Writes harness evidence files' | Out-Null
    Add-LocalGroupMember -SID 'S-1-5-32-545' -Member $AccountName
}
else {
    Write-Host "would create local account $AccountName (password asked for, member of Users only)"
}

if (-not $targets) { Write-Host 'No target exists; nothing to protect.'; return }

$manifest = [ordered]@{ account = $AccountName; createdAccount = -not $exists; targets = @() }
if ($Apply) {
    New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null
    $manifest | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $manifestPath -Encoding utf8
}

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
        $owners = @($items | ForEach-Object { [ordered]@{ path = $_.FullName; owner = (Get-Acl -LiteralPath $_.FullName).Owner } })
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
    # children take the folder's new rights instead of keeping their own
    if ($isFolder -and (Get-ChildItem -LiteralPath $path -Force | Select-Object -First 1)) {
        Invoke-Icacls (@((Join-Path $path '*'), '/reset') + $tree)
    }
}

Write-Host ''
Write-Host 'This is not a complete boundary and there is no ledger service yet: see docs/SEPARATE_ACCOUNT.md.'
