#!/usr/bin/env bash
# Echo-VC: installs the GPU worker on a Linux PC with systemd (by H0m3Lab). Run it again to update in place.
#
#   sudo bash deploy/setup-linux.sh --url https://voice.example.org --save-dir /home/me/MyDrive/Echo-VC [--dir /opt/echo-vc]
# It asks for the worker token (hidden). For scripts: put it in the environment variable ECHO_VC_WORKER_TOKEN.
#
# What it does:
#   1. Creates the low-rights account "echo-vc-worker" (no login, no home folder).
#   2. Installs its own Python 3.12 (uv, checked by SHA-256), the exact package versions of *-constraints.txt and its
#      own ffmpeg (BtbN's GPL build: not every system's ffmpeg can write MP3).
#   3. Downloads the voice models at fixed versions and compares Seed-VC's files with seed-vc-files.sha256.
#   4. Copies the worker, checks that it can use the graphics card, and starts the service echo-vc-worker.service.
# Everything is in --dir; outside it only the account, the links to the services in /etc/systemd/system, and the write
# right of that account's group on --save-dir. The worker can write only to work/, voices/ and --save-dir, and sees
# nothing else of the folder --save-dir is in. The program, models, Python and the token file belong to root.
#
# Needs: systemd, curl, tar, xz and the NVIDIA driver. About 30 GB.
# Remove: systemctl disable --now echo-vc-worker echo-vc-worker-gpu; rm -r <dir>; userdel echo-vc-worker
set -euo pipefail
umask 022
APP=echo-vc; PFX=ECHO_VC; SAVE_NAME=Echo-VC; LABEL="Echo-VC GPU worker"
UV_VERSION=0.14.0; UV_SHA=5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9
FF_REL=https://github.com/BtbN/FFmpeg-Builds/releases/download/latest; FF_FILE=ffmpeg-n8.1-latest-linux64-gpl-8.1.tar.xz
SEED_COMMIT=51383efd921027683c89e5348211d93ff12ac2a8; SEED_SHA=72a27a1d20efec1489041eac2854e3e1c9c23d650ac15900821ad3ab367f0290
SVC=$APP-worker; ACCOUNT=$APP-worker; HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
die() { echo "ERROR: $*" >&2; exit 1; }
# ---- the packages of this app: two separate environments, because the two voice engines need different versions.
# Some of the packages exist only as source code and run their own build script, so everything here is done by the worker's
# low-rights account in a folder of its own; afterwards the result belongs to root and the account can only read it.
packages() {
  local cu=https://download.pytorch.org/whl/cu128
  # the same PyTorch is named in both steps: PyPI's own one of that version comes with other CUDA libraries
  make_venv venv-tts; pip_w venv-tts torch==2.11.0+cu128 torchaudio==2.11.0+cu128 --index-url $cu --extra-index-url https://pypi.org/simple --index-strategy unsafe-best-match
  # (setuptools: PyTorch wants an older one than the list, which was made with --no-deps)
  grep -v "^setuptools==" "$SRC/tts-constraints.txt" > "$SRC/tts-linux.txt"
  pip_w venv-tts -c "$SRC/tts-linux.txt" torch==2.11.0+cu128 torchaudio==2.11.0+cu128 qwen-tts soundfile requests huggingface_hub psutil \
    --index-url $cu --extra-index-url https://pypi.org/simple --index-strategy unsafe-best-match
  make_venv venv-vc; pip_w venv-vc torch==2.7.1 torchaudio==2.7.1 --index-url $cu
  pip_w venv-vc -c "$SRC/vc-constraints.txt" numpy scipy librosa huggingface-hub munch einops descript-audio-codec pydub transformers \
    soundfile hydra-core pyyaml accelerate
}
CHECK='import torch, qwen_tts; assert torch.cuda.is_available(), "no graphics card"; print("PyTorch", torch.__version__, torch.cuda.get_device_name(0), "OK")'

# --- Check the settings before anything is changed ---
URL=""; DIR=/opt/$APP; SAVE=""
while [ $# -gt 0 ]; do
  case "$1" in --url|--dir|--save-dir) [ $# -ge 2 ] || die "$1 needs a value";; *) die "unknown option $1";; esac
  case "$1" in --url) URL=${2%/};; --dir) DIR=${2%/};; --save-dir) SAVE=${2%/};; esac
  shift 2
done
# these values end up in the service file: only plain characters, so they can never add a line or an option to it
PLAIN='^(/[A-Za-z0-9_-][A-Za-z0-9._-]*)+$'
[[ "$URL" =~ ^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?$ ]] || die "--url must be an address like https://voice.example.org"
[[ "$DIR" =~ $PLAIN ]] || die "--dir must be a full path with only letters, digits and . _ -"
[[ "$SAVE" =~ $PLAIN ]] || die "--save-dir must be a full path with only letters, digits and . _ -"
[ "$(basename "$SAVE")" = $SAVE_NAME ] || die "the folder in --save-dir must be called $SAVE_NAME (the web page shows that name)"
case "$SAVE/" in "$DIR/"*) die "--save-dir can't be inside --dir";; esac
case "$DIR/" in "$SAVE/"*) die "--dir can't be inside --save-dir";; esac
[ "$(id -u)" = 0 ] || die "run it as root (sudo)"
[ "$(uname -m)" = x86_64 ] || die "only for 64-bit Intel/AMD PCs"
for c in systemctl curl tar xz sha256sum useradd nvidia-smi nvidia-modprobe; do command -v $c >/dev/null || die "$c is missing"; done
MODPROBE=$(command -v nvidia-modprobe); SMI=$(command -v nvidia-smi)
[[ "$MODPROBE$SMI" =~ ^/[A-Za-z0-9/._-]+$ ]] || die "unexpected path of nvidia-modprobe or nvidia-smi"
"$MODPROBE" -u -c=0 || die "the graphics card's driver could not be loaded"
[ -f "$HERE/tts-constraints.txt" ] && [ -f "$HERE/../worker/worker.py" ] || die "run this from the deploy folder of the repository"
# root runs programs from --dir: nobody else may be able to change it or a folder above it
p=$DIR
while [ "$p" != / ]; do
  if [ -e "$p" ] || [ -L "$p" ]; then
    [ ! -L "$p" ] && [ -d "$p" ] || die "$p is a link or not a folder"
    [ "$(stat -c %u "$p")" = 0 ] && [ $((8#$(stat -c %a "$p") & 8#22)) = 0 ] || die "$p can be changed by others than root. Make it root's (chown root:root, chmod go-w) or pick another --dir"
  fi
  p=$(dirname "$p")
done
for f in python venv-tts venv-vc worker uv ffmpeg engines models; do
  if [ -e "$DIR/$f" ] || [ -L "$DIR/$f" ]; then [ "$(stat -c %u "$DIR/$f")" = 0 ] && [ ! -L "$DIR/$f" ] || die "$DIR/$f is not from this installer: pick another --dir"; fi
done
[ ! -L "$SAVE" ] && [ -d "$SAVE" ] || die "$SAVE doesn't exist yet: create it first (in a synced folder, so the files really sync)"
TOKEN_VAR=${PFX}_WORKER_TOKEN; TOKEN=${!TOKEN_VAR:-}; unset "$TOKEN_VAR"
# an update keeps the token it has
[ -n "$TOKEN" ] || [ ! -f "$DIR/worker.env" ] || TOKEN=$(sed -n "s/^${PFX}_WORKER_TOKEN=//p" "$DIR/worker.env")
if [ -z "$TOKEN" ] && [ -t 0 ]; then read -rsp "Worker token (same as the server's, hidden): " TOKEN; echo; fi
[[ "$TOKEN" =~ ^[A-Za-z0-9._~+/=-]{16,256}$ ]] || die "no usable worker token"

curl -fsS -m 15 -o /dev/null "$URL/api/status" || die "no answer from the server at $URL: is the address right?"

# --- Folders, account, Python ---
id $ACCOUNT >/dev/null 2>&1 || useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /sbin/nologin $ACCOUNT
mkdir -p "$DIR" "$DIR/work" "$DIR/voices" "$DIR/models" "$DIR/engines" "$DIR/save/$SAVE_NAME"
chown $ACCOUNT:$ACCOUNT "$DIR/work" "$DIR/voices"; chmod 750 "$DIR/work" "$DIR/voices"
TMP=$(mktemp -d "$DIR/setup.XXXXXX"); trap 'rm -rf "$TMP"' EXIT
# nothing from the caller's environment or home folder may choose packages, and nothing is left outside --dir
for v in $(compgen -e | grep -E '^(PYTHON|PIP_|UV_)|(_PROXY|_proxy)$|^(SSL_CERT|REQUESTS_CA|CURL_CA)' || true); do unset "$v"; done
export HOME=$TMP TMPDIR=$TMP UV_NO_CONFIG=1 UV_CACHE_DIR=$TMP/cache UV_PYTHON_INSTALL_DIR=$DIR/python UV_LINK_MODE=copy UV_PYTHON_PREFERENCE=only-managed
if ! "$DIR/uv" --version 2>/dev/null | grep -q "^uv $UV_VERSION"; then
  curl -fsSL "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-x86_64-unknown-linux-gnu.tar.gz" -o "$TMP/uv.tgz"
  echo "$UV_SHA  $TMP/uv.tgz" | sha256sum -c --quiet || die "the download of uv has the wrong checksum"
  tar -C "$TMP" --no-same-owner --strip-components=1 -xzf "$TMP/uv.tgz"; install -m 755 "$TMP/uv" "$DIR/uv"
fi
if [ ! -x "$DIR/ffmpeg/bin/ffmpeg" ]; then
  echo "Downloading ffmpeg..."
  curl -fsSL "$FF_REL/$FF_FILE" -o "$TMP/$FF_FILE"
  # the checksum comes from the same place: it catches a broken download, not a hacked site
  curl -fsSL "$FF_REL/checksums.sha256" | awk -v f="$FF_FILE" '$2==f || $2=="*"f' > "$TMP/sum"
  [ -s "$TMP/sum" ] || die "no checksum for $FF_FILE"
  (cd "$TMP" && sha256sum -c --quiet sum) || die "the ffmpeg download is damaged (checksum)"
  mkdir "$TMP/ff"; tar -C "$TMP/ff" --strip-components=1 --no-same-owner --no-same-permissions -xf "$TMP/$FF_FILE"
  rm -rf "$DIR/ffmpeg"; mv "$TMP/ff" "$DIR/ffmpeg"; chmod -R u-s,g-s,go-w "$DIR/ffmpeg"
fi
# the account's own build folder: it can't reach anything of the program in it
B=$TMP/build; SRC=$B/src; chmod 755 "$TMP"; mkdir "$B" "$SRC"; cp "$HERE"/*-constraints.txt "$SRC/"; mkdir "$B/home"; chown $ACCOUNT "$B" "$B/home"
# (a unit of its own per step: whatever a build script leaves running ends with the step, and it sees no home folders)
as_w() { systemd-run --quiet --wait --pipe --collect -p User=$ACCOUNT -p Group=$ACCOUNT -p NoNewPrivileges=yes -p ProtectSystem=strict -p ProtectHome=tmpfs \
  -p PrivateTmp=yes -p PrivateDevices=yes -p "ReadWritePaths=$B" /usr/bin/env -i HOME="$B/home" TMPDIR="$B/home" PATH=/usr/local/bin:/usr/bin:/bin UV_NO_CONFIG=1 \
  UV_CACHE_DIR="$B/cache" UV_LINK_MODE=copy UV_PYTHON_PREFERENCE=only-managed UV_PYTHON_INSTALL_DIR="$DIR/python" UV_PYTHON_DOWNLOADS=never "$@"; }
"$DIR/uv" python install --quiet --no-bin 3.12; chmod -R go-w "$DIR/python"
BASE=$("$DIR/uv" python find --no-project 3.12)
make_venv() { as_w "$DIR/uv" venv --quiet --relocatable --python "$BASE" "$B/$1"; }
pip_w() { local v=$1; shift; as_w "$DIR/uv" pip install --quiet --python "$B/$v/bin/python" "$@"; }
# a finished folder from the account becomes root's: no links out of it, no special rights, nothing writable for others
adopt() { # from to
  if [ -n "$(find "$1" -type l -lname '/*' ! -lname "$DIR/python/*" -print -quit)" ] || [ -n "$(find "$1" ! -type f ! -type d ! -type l -print -quit)" ] || [ -n "$(find "$1" -type f -links +1 -print -quit)" ]; then die "unexpected links or files in $1"; fi
  chown -hR root:root "$1"; chmod -R u-s,g-s,go-w,go+rX "$1"; rm -rf "$2"; mv "$1" "$2"
}
systemctl stop $SVC 2>/dev/null || true      # never change packages under a running job; the server hands that job out again
! pgrep -u $ACCOUNT >/dev/null || die "programs of $ACCOUNT are still running: stop them first"
STAMP=$({ cat "$HERE"/*-constraints.txt; declare -f packages; } | sha256sum | cut -d' ' -f1)
if [ "$(cat "$DIR/venvs.stamp" 2>/dev/null)" != "$STAMP" ]; then
  echo "Installing the packages (several GB, this takes a few minutes)..."
  packages
  adopt "$B/venv-tts" "$DIR/venv-tts"; adopt "$B/venv-vc" "$DIR/venv-vc"; echo "$STAMP" > "$DIR/venvs.stamp"
fi
if [ ! -f "$DIR/engines/seed-vc/inference.py" ]; then
  # Seed-VC (GPL-3.0) is a program of its own, installed here, not part of Echo-VC
  curl -fsSL "https://codeload.github.com/Plachtaa/seed-vc/zip/$SEED_COMMIT" -o "$TMP/seed.zip"
  echo "$SEED_SHA  $TMP/seed.zip" | sha256sum -c --quiet || die "the download of Seed-VC has the wrong checksum"
  as_w "$BASE" -I -m zipfile -e "$TMP/seed.zip" "$B/seed"; adopt "$B/seed/seed-vc-$SEED_COMMIT" "$DIR/engines/seed-vc"
fi
if [ ! -f "$DIR/models/.complete" ]; then
  echo "Downloading the voice models (about 15 GB)..."
  as_w "$DIR/venv-tts/bin/python" -E -s - "$B/models" <<'EOP'
import sys
from huggingface_hub import snapshot_download
for repo, rev, name in [
    ("Qwen/Qwen3-TTS-12Hz-1.7B-Base", "fd4b254389122332181a7c3db7f27e918eec64e3", "qwen3-tts-1.7b"),
    ("Qwen/Qwen3-TTS-12Hz-0.6B-Base", "5d83992436eae1d760afd27aff78a71d676296fc", "qwen3-tts-0.6b"),
    ("openai/whisper-large-v3-turbo", "41f01f3fe87f28c78e2fbf8b568835947dd65ed9", "whisper-large-v3-turbo")]:
    snapshot_download(repo, revision=rev, local_dir=f"{sys.argv[1]}/{name}", allow_patterns=["*.json", "*.safetensors", "*.txt", "*.model", "speech_tokenizer/*"])
    print("ok", name)
EOP
  adopt "$B/models" "$DIR/models"; rm -f "$DIR/engines/seed-vc/checkpoints/.complete"; touch "$DIR/models/.complete"
fi
mkdir -p "$DIR/worker"; install -m 644 "$HERE"/../worker/*.py "$DIR/worker/"
chmod -R go-w "$DIR/python" "$DIR/worker"

# --- Settings: the token is readable by root only, systemd hands it to the worker in its environment ---
# Extra settings (see worker.env.example) go into extra.env, which this script never overwrites.
(umask 077; printf '%s_URL=%s\n%s_WORKER_TOKEN=%s\n' $PFX "$URL" $PFX "$TOKEN" > "$TMP/worker.env"); mv -f "$TMP/worker.env" "$DIR/worker.env"; unset TOKEN
# The finished files: the worker's group may add files to this one folder. +t = it can change or delete only its own.
# Through a handle that refuses a link, so a folder swapped for a link never gets other files opened up.
cat > "$DIR/share-folder.py" <<'EOP'
# Written by setup-linux.sh. Root runs it at every start of the service, because a sync app may have made the folder again.
import grp, os, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
os.fchown(fd, -1, grp.getgrnam(sys.argv[2]).gr_gid)
os.fchmod(fd, (os.fstat(fd).st_mode & 0o7777) | 0o1070)
EOP
"$BASE" -I -S "$DIR/share-folder.py" "$SAVE" $ACCOUNT

# --- Services ---
# One list of limits for the service and for the check below, so the check proves what the service will do.
LIMITS='NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=tmpfs
PrivateTmp=yes
LimitCORE=0
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
RestrictSUIDSGID=yes
RestrictNamespaces=yes
RestrictRealtime=yes
LockPersonality=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
DevicePolicy=closed
DeviceAllow=char-nvidia* rw'
LIMITS="$LIMITS
ReadWritePaths=$DIR/work $DIR/voices
TemporaryFileSystem=$(dirname "$SAVE"):ro
BindPaths=$SAVE:$DIR/save/$SAVE_NAME
Environment=HOME=$DIR/work TMPDIR=$DIR/work NUMBA_CACHE_DIR=$DIR/work/.numba-cache PATH=$DIR/ffmpeg/bin:$(dirname "$SMI"):/usr/local/bin:/usr/bin:/bin"
# some systems (Gentoo) open the card only to a group such as "video"; the device limits above keep that group's other devices closed
if [ $((8#$(stat -c %a /dev/nvidia0 2>/dev/null || echo 666) & 6)) != 6 ]; then
  GRP=$(stat -c %G /dev/nvidia0)
  [[ "$GRP" =~ ^[a-z_][a-z0-9_-]*$ ]] && [ "$GRP" != root ] || die "/dev/nvidia0 is open to root only: the worker could not use the card"
  LIMITS="$LIMITS
SupplementaryGroups=$GRP"
fi
# A unit of its own: systemd fixes the list of allowed devices when the worker starts, so the card's compute device
# (nvidia-uvm, often not loaded after a restart) must exist before that
cat > "$DIR/$SVC-gpu.service" <<EOT
# Written by setup-linux.sh: makes the graphics card's compute device available to $SVC.service
[Unit]
Description=Graphics card for the $LABEL
RequiresMountsFor=$DIR $SAVE

[Service]
Type=oneshot
# the worker may never be led to another folder by a link in place of its save folder
ExecStartPre=/bin/sh -c 'test -d $SAVE && test "\$\$(realpath -e $SAVE)" = "$(realpath -e "$SAVE")"'
ExecStartPre=$BASE -I -S $DIR/share-folder.py $SAVE $ACCOUNT
ExecStart=$MODPROBE -u -c=0
EOT
cat > "$DIR/$SVC.service" <<EOT
# Written by setup-linux.sh
[Unit]
Description=$LABEL
Wants=network-online.target
Requires=$SVC-gpu.service
After=network-online.target $SVC-gpu.service
RequiresMountsFor=$DIR $SAVE
StartLimitIntervalSec=0

[Service]
User=$ACCOUNT
Group=$ACCOUNT
EnvironmentFile=$DIR/worker.env
EnvironmentFile=-$DIR/extra.env
Environment=${PFX}_ROOT=$DIR
WorkingDirectory=$DIR/worker
ExecStart=$DIR/venv-tts/bin/python -E -s -X utf8 -u $DIR/worker/worker.py
Restart=always
RestartSec=60
Nice=5
$LIMITS

[Install]
WantedBy=multi-user.target
EOT
systemctl link --quiet --force "$DIR/$SVC-gpu.service"
systemctl enable --quiet --force "$DIR/$SVC.service" || die "systemd did not accept $DIR/$SVC.service"
systemctl daemon-reload; systemctl start $SVC-gpu.service || die "the graphics card's driver could not be loaded"

# --- Check with the account and limits of the service, then (re)start ---
PROPS=(); while read -r l; do PROPS+=(-p "$l"); done <<< "$LIMITS"
run_as() { systemd-run --quiet --wait --pipe --collect -p User=$ACCOUNT -p Group=$ACCOUNT "${PROPS[@]}" "$@"; }
run_as "$DIR/venv-tts/bin/python" -E -s -c "$CHECK" || die "the packages can't use the graphics card. The service is stopped"
if [ ! -f "$DIR/engines/seed-vc/checkpoints/.complete" ]; then
  # Seed-VC fetches its own models on first use (torch loads them weights-only, so they can't run code): let the account do
  # that once in a copy, with a 3-second test. Then every file must match the list of the tested install.
  echo "Downloading Seed-VC's models and trying it..."
  C=$DIR/work/seed-setup; rm -rf "$C"; install -d -o $ACCOUNT -g $ACCOUNT "$C"
  cp -a "$DIR/engines/seed-vc" "$C/seed-vc"; rm -rf "$C/seed-vc/checkpoints"; mkdir "$C/hf-home"; chown -hR $ACCOUNT "$C"
  seed() { run_as /bin/sh -c "cd $C/seed-vc && HF_HOME=$C/hf-home $1 $DIR/venv-vc/bin/python -E -s $DIR/worker/vc_engine.py --seed-vc . --source $C/a.wav --target $C/a.wav --output $C/$2 --device cuda" >"$DIR/seed-setup.log" 2>&1; }
  run_as /bin/sh -c "ffmpeg -nostdin -y -v error -f lavfi -i sine=frequency=220:duration=3 -ar 22050 -ac 1 $C/a.wav"
  seed "" out || die "Seed-VC's first run failed, see $DIR/seed-setup.log"
  seed "HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1" out2 || die "Seed-VC doesn't run offline, see $DIR/seed-setup.log"
  (cd "$C"; find seed-vc/checkpoints hf-home \( -type f -o -type l \) ! -path '*/.locks/*' ! -path '*/.no_exist/*' ! -path 'hf-home/xet/*' ! -path '*/refs/main' ! -name '*.lock' -exec sha256sum {} +) \
    | sed -E 's#  seed-vc/#  engines/seed-vc/#; s#  hf-home/#  models/hf-home/#; s#/snapshots/[0-9a-f]{40}/#/snapshots/*/#' | sort > "$TMP/have"
  tr -d '\r' < "$HERE/seed-vc-files.sha256" | grep -vE '^#|^$|/refs/main$' | sed -E 's#/snapshots/[0-9a-f]{40}/#/snapshots/*/#' | sort > "$TMP/want"
  diff "$TMP/want" "$TMP/have" > "$DIR/seed-setup.diff" || die "Seed-VC's files differ from seed-vc-files.sha256, see $DIR/seed-setup.diff"
  adopt "$C/seed-vc/checkpoints" "$DIR/engines/seed-vc/checkpoints"; adopt "$C/hf-home" "$DIR/models/hf-home"
  touch "$DIR/engines/seed-vc/checkpoints/.complete"; rm -rf "$C"
fi
run_as /bin/sh -c "nvidia-smi --query-gpu=memory.free --format=csv,noheader" || die "the worker can't read the graphics card's free memory"
for f in "libmp3lame mp3" "flac flac" "pcm_s16le wav"; do
  run_as /bin/sh -c "ffmpeg -nostdin -v error -f lavfi -i sine=d=1 -c:a ${f% *} -f ${f#* } -y /dev/null" || die "ffmpeg can't write ${f#* } files"
done
run_as /bin/sh -c "t=$DIR/save/$SAVE_NAME/.$SVC-check; rm -f \$t \$t.2; : > \$t && ln \$t \$t.2 && rm \$t \$t.2" || die "the worker can't save in $SAVE (it needs a disk format with hard links, such as ext4)"
run_as /bin/sh -c "test -z \"\$(ls -A $(dirname "$SAVE") 2>/dev/null)\"" || die "the worker can see the other files next to $SAVE"
systemctl restart $SVC; sleep 6
systemctl is-active --quiet $SVC || die "the worker did not stay running: journalctl -u $SVC"
journalctl -u $SVC -n 3 -o cat --no-pager
echo "$LABEL installed and started. Log: journalctl -u $SVC"
