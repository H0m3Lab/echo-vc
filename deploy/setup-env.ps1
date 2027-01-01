# Echo-VC: one-time environment setup on the GPU PC (idempotent). Run as admin from this deploy folder.
# Makes C:\Echo-VC with two Python environments (venv-tts: Qwen3-TTS + Whisper; venv-vc: Seed-VC), downloads every
# model at a fixed revision into models\, ffmpeg and Seed-VC by SHA-256, and copies the worker code.
#Requires -Version 5.1
# -Python <python.exe>: another Python 3.12; only Administrators may be able to change it.
param([string]$Python = 'C:\Program Files\Python312\python.exe')
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSEdition -ne 'Desktop') { throw 'Run this with Windows PowerShell 5.1 (powershell.exe), not pwsh.' }
$root = 'C:\Echo-VC'
# Trust C:\Echo-VC only if it looks exactly like lock-folder.ps1 left it (owner Administrators/SYSTEM, protected rules,
# only Administrators/SYSTEM may change it). Anything else may hold planted programs this elevated script would run:
# it is moved aside, never deleted recursively.
function Test-Trusted([string]$path) {
  $a = Get-Acl $path
  $owner = $a.GetOwner([System.Security.Principal.SecurityIdentifier]).Value
  if (-not $a.AreAccessRulesProtected -or $owner -notin 'S-1-5-32-544', 'S-1-5-18') { return $false }
  foreach ($r in $a.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier])) {
    $sid = $r.IdentityReference.Value
    if ($sid -in 'S-1-5-32-544', 'S-1-5-18') { continue }
    $readRun = [System.Security.AccessControl.FileSystemRights]'ReadAndExecute, Synchronize'
    if ($sid -eq 'S-1-5-32-545' -and $r.AccessControlType -eq 'Allow' -and (($r.FileSystemRights -band (-bnot $readRun)) -eq 0)) { continue }
    if ($r.AccessControlType -eq 'Deny') { continue }
    return $false
  }
  return $true
}
# Made with its rules in one step, so there is no moment in which another account could write into it.
function New-LockedFolder([string]$path) {
  $acl = New-Object System.Security.AccessControl.DirectorySecurity
  $acl.SetAccessRuleProtection($true, $false)
  $acl.SetOwner((New-Object System.Security.Principal.SecurityIdentifier 'S-1-5-32-544'))
  foreach ($r in @(@('S-1-5-32-544', 'FullControl'), @('S-1-5-18', 'FullControl'), @('S-1-5-32-545', 'ReadAndExecute'))) {
    $sid = New-Object System.Security.Principal.SecurityIdentifier $r[0]
    $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule $sid, $r[1],
      'ContainerInherit,ObjectInherit', 'None', 'Allow'))
  }
  [void][System.IO.Directory]::CreateDirectory($path, $acl)
}
if ((Test-Path $root) -and -not (Test-Trusted $root)) {
  $aside = "$root.untrusted-$(Get-Date -Format yyyyMMdd-HHmmss)"
  Write-Host "$root was not set up by this installer: moved to $aside (check it, then delete it) and starting over"
  Rename-Item -LiteralPath $root -NewName (Split-Path -Leaf $aside)
}
if (-not (Test-Path $root)) { New-LockedFolder $root }
if (-not (Test-Trusted $root)) { throw "$root changed while it was being created; run setup-env.ps1 again" }
$account = ''
$task = Get-ScheduledTask -TaskName 'Echo-VC Worker' -ErrorAction SilentlyContinue
if ($task) { $account = $task.Principal.UserId; if ($account -notmatch '\\') { $account = "$env:COMPUTERNAME\$account" } }
& (Join-Path $PSScriptRoot 'lock-folder.ps1') -Root $root -Account $account
New-Item -ItemType Directory -Force "$root\worker", "$root\models", "$root\work", "$root\voices", "$root\tools", "$root\engines", "$root\data" | Out-Null
$log = "$root\setup.log"
function Log($m) { "$(Get-Date -Format s) $m" | Tee-Object -FilePath $log -Append }
# pip writes warnings to stderr, so only its exit code decides whether it failed.
function Invoke-Pip($py) {
  $ErrorActionPreference = 'Continue'
  & $py -m pip -q @args 2>&1 | Out-File -Append $log
  if ($LASTEXITCODE) { throw "pip failed (exit code $LASTEXITCODE), see $log" }
}
# A download is used only when its SHA-256 is the expected one (data\ is Administrators-only).
function Get-Checked($Url, $Sha256, $Name) {
  $file = "$root\data\$Name"
  Invoke-WebRequest -UseBasicParsing $Url -OutFile $file
  $got = (Get-FileHash $file -Algorithm SHA256).Hash
  if ($got -ne $Sha256) { Remove-Item $file; throw "$Name has the wrong checksum ($got), nothing was installed from it" }
  $file
}
if (-not (Test-Path $Python)) { throw "Python 3.12 (64-bit, for all users) is needed: $Python" }

# 1. venv-tts: Qwen3-TTS (text in the cloned voice) + transformers Whisper (writes down a reference)
$tts = "$root\venv-tts\Scripts\python.exe"
if (-not (Test-Path $tts)) { Log 'creating venv-tts'; & $python -m venv "$root\venv-tts" }
$pins = Join-Path $PSScriptRoot 'tts-constraints.txt'
Log 'venv-tts packages'
Invoke-Pip $tts install -c $pins --upgrade pip
Invoke-Pip $tts install -c $pins qwen-tts soundfile requests huggingface_hub psutil
# qwen-tts pulls the CPU-only torch from PyPI; put the CUDA build in its place
Invoke-Pip $tts install --force-reinstall --no-deps torch==2.11.0 torchaudio==2.11.0 --index-url https://download.pytorch.org/whl/cu128

# 2. venv-vc: Seed-VC (changes a recording into a voice). GPL-3.0 program, installed here, not part of Echo-VC.
$vc = "$root\venv-vc\Scripts\python.exe"
if (-not (Test-Path $vc)) { Log 'creating venv-vc'; & $python -m venv "$root\venv-vc" }
$vpins = Join-Path $PSScriptRoot 'vc-constraints.txt'
Log 'venv-vc packages'
Invoke-Pip $vc install -c $vpins --upgrade pip
Invoke-Pip $vc install torch==2.7.1 torchaudio==2.7.1 --index-url https://download.pytorch.org/whl/cu128
Invoke-Pip $vc install -c $vpins numpy scipy librosa huggingface-hub munch einops descript-audio-codec pydub transformers soundfile hydra-core pyyaml accelerate
if (-not (Test-Path "$root\engines\seed-vc\inference.py")) {
  Log 'Seed-VC download (commit 51383ef)'
  $z = Get-Checked 'https://codeload.github.com/Plachtaa/seed-vc/zip/51383efd921027683c89e5348211d93ff12ac2a8' `
    '72A27A1D20EFEC1489041EAC2854E3E1C9C23D650AC15900821AD3AB367F0290' 'seed-vc.zip'
  $x = "$root\data\seed-vc"; Remove-Item -Recurse -Force $x -ErrorAction SilentlyContinue
  Expand-Archive $z $x
  Move-Item "$x\seed-vc-51383efd921027683c89e5348211d93ff12ac2a8" "$root\engines\seed-vc"
  Remove-Item -Recurse -Force $x, $z
}

# 3. ffmpeg (own copy)
if (-not (Test-Path "$root\tools\ffmpeg.exe")) {
  Log 'ffmpeg download'
  $z = Get-Checked 'https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip' `
    'b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd' 'ffmpeg.zip'
  $x = "$root\data\ffmpeg"; Remove-Item -Recurse -Force $x -ErrorAction SilentlyContinue
  Expand-Archive $z $x
  Get-ChildItem $x -Recurse -Include ffmpeg.exe,ffprobe.exe | Copy-Item -Destination "$root\tools"
  Remove-Item -Recurse -Force $x, $z
}

# 4. Models at fixed Hugging Face revisions (safetensors only), so a new install loads exactly the tested files
Log 'models'
$dl = @'
import sys
from huggingface_hub import snapshot_download
root = sys.argv[1]
for repo, rev, name in [
    ("Qwen/Qwen3-TTS-12Hz-1.7B-Base", "fd4b254389122332181a7c3db7f27e918eec64e3", "qwen3-tts-1.7b"),
    ("Qwen/Qwen3-TTS-12Hz-0.6B-Base", "5d83992436eae1d760afd27aff78a71d676296fc", "qwen3-tts-0.6b"),
    ("openai/whisper-large-v3-turbo", "41f01f3fe87f28c78e2fbf8b568835947dd65ed9", "whisper-large-v3-turbo")]:
    snapshot_download(repo, revision=rev, local_dir=f"{root}\\models\\{name}",
                      allow_patterns=["*.json", "*.safetensors", "*.txt", "*.model", "speech_tokenizer/*"])
    print("ok", name)
'@
$dl | Out-File -Encoding ascii "$root\data\download_models.py"
$ErrorActionPreference = 'Continue'
& $tts -E -s "$root\data\download_models.py" $root 2>&1 | Out-File -Append $log
if ($LASTEXITCODE) { throw "model download failed, see $log" }
$ErrorActionPreference = 'Stop'

# 5. Worker code + starter
Copy-Item -Force (Join-Path $PSScriptRoot '..\worker\*.py') "$root\worker\"
Copy-Item -Force (Join-Path $PSScriptRoot 'serve-worker.cmd') "$root\"

# 6. Seed-VC fetches its own checkpoints on first use: its main models into engines\seed-vc\checkpoints, BigVGAN and
#    Whisper into the Hugging Face cache. Point that cache where the worker looks (models\hf-home, as child_env() does),
#    download once with a 3-second test, then run again OFFLINE to prove the worker will find everything.
#    (torch 2.7 loads .pth files weights-only, so a checkpoint can't run code.) Then record a SHA-256 list of every
#    file; if deploy\seed-vc-files.sha256 exists (committed after the first install), the files must match it.
Log 'Seed-VC first run (downloads its checkpoints)'
$t = "$root\data\vc-test"; New-Item -ItemType Directory -Force $t | Out-Null
& "$root\tools\ffmpeg.exe" -nostdin -y -v error -f lavfi -i 'sine=frequency=220:duration=3' -ar 22050 -ac 1 "$t\a.wav"
$env:HF_HOME = "$root\models\hf-home"
Remove-Item Env:HF_HUB_OFFLINE, Env:TRANSFORMERS_OFFLINE -ErrorAction SilentlyContinue
$ErrorActionPreference = 'Continue'
Push-Location "$root\engines\seed-vc"
& $vc -E -s "$root\worker\vc_engine.py" --seed-vc . --source "$t\a.wav" --target "$t\a.wav" --output "$t\out" --device cuda 2>&1 | Out-File -Append $log
$vcExit = $LASTEXITCODE
# The Hugging Face cache links snapshot files to blobs; lock-folder.ps1 removes links. Replace each link by a real copy.
foreach ($dir in "$root\engines\seed-vc\checkpoints", "$root\models\hf-home") {
  if (-not (Test-Path $dir)) { continue }
  Get-ChildItem -LiteralPath $dir -Recurse -File -Force | Where-Object { $_.Attributes -band [IO.FileAttributes]::ReparsePoint } | ForEach-Object {
    $target = $_.Target; if ($target -is [array]) { $target = $target[0] }
    if (-not [IO.Path]::IsPathRooted($target)) { $target = Join-Path $_.DirectoryName $target }
    $real = (Resolve-Path -LiteralPath $target).Path
    if (-not $real.StartsWith($dir, [StringComparison]::OrdinalIgnoreCase)) { throw "link outside the cache: $($_.FullName)" }
    $tmp = "$($_.FullName).copy"; Copy-Item -LiteralPath $real -Destination $tmp -Force
    Remove-Item -LiteralPath $_.FullName -Force; Rename-Item -LiteralPath $tmp -NewName $_.Name
  }
}
if (-not $vcExit) {
  Log 'Seed-VC offline run (as the worker will run it)'
  $env:HF_HUB_OFFLINE = '1'; $env:TRANSFORMERS_OFFLINE = '1'
  & $vc -E -s "$root\worker\vc_engine.py" --seed-vc . --source "$t\a.wav" --target "$t\a.wav" --output "$t\out2" --device cuda 2>&1 | Out-File -Append $log
  $vcExit = $LASTEXITCODE
  Remove-Item Env:HF_HUB_OFFLINE, Env:TRANSFORMERS_OFFLINE
}
Pop-Location
Remove-Item Env:HF_HOME
$ErrorActionPreference = 'Stop'
Remove-Item -Recurse -Force $t
if ($vcExit) { throw "Seed-VC test run failed, see $log" }
$list = foreach ($dir in "$root\engines\seed-vc\checkpoints", "$root\models\hf-home") {
  if (Test-Path $dir) {
    Get-ChildItem -LiteralPath $dir -Recurse -File | Where-Object { $_.FullName -notmatch '\\\.locks\\|\\\.no_exist\\' } |
      Sort-Object FullName | ForEach-Object { '{0}  {1}' -f (Get-FileHash -Algorithm SHA256 -LiteralPath $_.FullName).Hash.ToLower(), ($_.FullName.Substring($root.Length + 1) -replace '\\', '/') }
  }
}
$list | Out-File -Encoding ascii "$root\data\seed-vc-files.sha256"
$pinned = Join-Path $PSScriptRoot 'seed-vc-files.sha256'
if (Test-Path $pinned) {
  $want = Get-Content $pinned | Where-Object { $_ -and -not $_.StartsWith('#') }
  # The contents must be the same. The download site's own revision label (a folder name and refs/main) changes when somebody
  # edits the model's page, so it is left out; a file that is new, missing or different is still refused.
  function Get-Contents($lines) { $lines | Where-Object { $_ -notmatch '/refs/main$' } | ForEach-Object { $_ -replace '/snapshots/[0-9a-f]{40}/', '/snapshots/*/' } }
  $diff = Compare-Object @(Get-Contents $want) @(Get-Contents $list)
  if ($diff) { $diff | Out-File -Append $log; throw "Seed-VC files differ from deploy\seed-vc-files.sha256; see $log" }
  Log 'Seed-VC files match the pinned list'
} else { Log 'Seed-VC files recorded in data\seed-vc-files.sha256 (no pinned list yet)' }

& (Join-Path $PSScriptRoot 'lock-folder.ps1') -Root $root -Account $account
$ErrorActionPreference = 'Continue'
$check = (& $tts -c "import torch,qwen_tts;print(torch.__version__, 'CUDA', torch.cuda.is_available())" 2>$null) | Select-Object -Last 1
Log "check venv-tts: $check"
$check = (& $vc -c "import torch;print(torch.__version__, 'CUDA', torch.cuda.is_available())" 2>$null) | Select-Object -Last 1
Log "check venv-vc: $check"
Log 'DONE'
