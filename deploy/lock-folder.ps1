# Echo-VC: lock the worker folder down. Run as admin; called by setup-env.ps1 and install-task.ps1 (idempotent).
#   .\lock-folder.ps1                      # Administrators + SYSTEM may change it, everyone may read and run
#   .\lock-folder.ps1 -Account PC\user     # + the worker account may write work\, voices\, worker.log only
# Why: C:\ lets every signed-in account (and service accounts such as other apps' workers) change new folders, and
# python.exe / serve-worker.cmd here run as the worker account and during the elevated setup.
# Links: the worker account can write (and make junctions) only in work\ and voices\ (models\ is read-only to it:
# the engines run offline and only read).  This elevated script never
# goes into those two (a link swapped in there could point it at any folder); elsewhere only Administrators can
# write, and a link found there is removed, never entered.
#Requires -Version 5.1
param([string]$Root = 'C:\Echo-VC', [string]$Account = '')
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSEdition -ne 'Desktop') { throw 'Run this with Windows PowerShell 5.1 (powershell.exe), not pwsh.' }
$admins = New-Object System.Security.Principal.SecurityIdentifier 'S-1-5-32-544'
if (-not (Test-Path $Root)) { throw "$Root does not exist (setup-env.ps1 creates it)" }
if ((Get-Item -Force $Root).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "$Root is a link; refusing" }

# 1. The folder itself: Administrators own it, a new rule list replaces the whole old one.
$acl = New-Object System.Security.AccessControl.DirectorySecurity
$acl.SetAccessRuleProtection($true, $false)
$acl.SetOwner($admins)
foreach ($r in @(@('S-1-5-32-544', 'FullControl'), @('S-1-5-18', 'FullControl'), @('S-1-5-32-545', 'ReadAndExecute'))) {
  $sid = New-Object System.Security.Principal.SecurityIdentifier $r[0]   # Administrators, SYSTEM, Users
  $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule $sid, $r[1],
    'ContainerInherit,ObjectInherit', 'None', 'Allow'))
}
Set-Acl -Path $Root -AclObject $acl

# 2. Everything inside, walked by hand without following links: owner Administrators, only inherited rules
#    (drops planted or leftover entries). work\ and voices\ themselves are reset but not entered.
function Reset-Item([IO.FileSystemInfo]$item) {
  $a = $item.GetAccessControl()
  $a.SetOwner($admins)
  $a.SetAccessRuleProtection($false, $false)
  foreach ($rule in @($a.Access | Where-Object { -not $_.IsInherited })) { [void]$a.RemoveAccessRuleSpecific($rule) }
  $item.SetAccessControl($a)
}
function Lock-Tree([string]$dir) {
  foreach ($item in (New-Object IO.DirectoryInfo $dir).GetFileSystemInfos()) {
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
      Write-Host "removing link $($item.FullName) (links are not allowed here)"
      if ($item -is [IO.DirectoryInfo]) { [IO.Directory]::Delete($item.FullName, $false) } else { $item.Delete() }   # the link only
      continue
    }
    if ($item.FullName -eq (Join-Path $Root 'worker.env')) { continue }   # its own rules: step 3
    Reset-Item $item
    $workerWritable = $item.FullName -in (Join-Path $Root 'work'), (Join-Path $Root 'voices')
    if ($item -is [IO.DirectoryInfo] -and -not $workerWritable) { Lock-Tree $item.FullName }
  }
}
Lock-Tree $Root

# 3. worker.env (the token): Administrators own it; Administrators and SYSTEM full control, the worker account READ
#    only (with write it could add settings that run code at the next start, or open the file to everyone).
$envFile = Join-Path $Root 'worker.env'
if (Test-Path $envFile) {
  if ((Get-Item -Force $envFile).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "$envFile is a link; refusing" }
  $e = New-Object System.Security.AccessControl.FileSecurity
  $e.SetAccessRuleProtection($true, $false)
  $e.SetOwner($admins)
  foreach ($sid in 'S-1-5-32-544', 'S-1-5-18') {
    $e.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule (New-Object System.Security.Principal.SecurityIdentifier $sid), 'FullControl', 'Allow'))
  }
  if ($Account) { $e.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule $Account, 'Read', 'Allow')) }
  Set-Acl -LiteralPath $envFile -AclObject $e
}

# 4. The worker account may write only where the worker writes: never to venv-*\ or worker\, which it runs.
if ($Account) {
  New-Item -ItemType Directory -Force "$Root\work", "$Root\models", "$Root\voices" | Out-Null
  if (-not (Test-Path "$Root\worker.log")) { New-Item -ItemType File "$Root\worker.log" | Out-Null }
  icacls "$Root\work" /grant "${Account}:(OI)(CI)M" | Out-Null
  icacls "$Root\voices" /grant "${Account}:(OI)(CI)M" | Out-Null
  icacls "$Root\worker.log" /grant "${Account}:M" | Out-Null
}

# 5. voices\ (cached voice samples) and work\ (text, recordings being changed): private. Users lose read access;
#    only Administrators, SYSTEM and the worker account may open them.
foreach ($private in "$Root\voices", "$Root\work") {
  if (-not (Test-Path $private)) { continue }
  if ((Get-Item -Force $private).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "$private is a link; refusing" }
  $p = New-Object System.Security.AccessControl.DirectorySecurity
  $p.SetAccessRuleProtection($true, $false)
  $p.SetOwner($admins)
  foreach ($sid in 'S-1-5-32-544', 'S-1-5-18') {
    $p.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule (New-Object System.Security.Principal.SecurityIdentifier $sid),
      'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow'))
  }
  if ($Account) { $p.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule $Account, 'Modify', 'ContainerInherit,ObjectInherit', 'None', 'Allow')) }
  Set-Acl -LiteralPath $private -AclObject $p
}
# worker.log names voices and the first words of texts: private too.
$logFile = "$Root\worker.log"
if (Test-Path $logFile) {
  if ((Get-Item -Force $logFile).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "$logFile is a link; refusing" }
  $p = New-Object System.Security.AccessControl.FileSecurity
  $p.SetAccessRuleProtection($true, $false)
  $p.SetOwner($admins)
  foreach ($sid in 'S-1-5-32-544', 'S-1-5-18') {
    $p.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule (New-Object System.Security.Principal.SecurityIdentifier $sid), 'FullControl', 'Allow'))
  }
  if ($Account) { $p.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule $Account, 'Modify', 'Allow')) }
  Set-Acl -LiteralPath $logFile -AclObject $p
}
