#!/bin/sh
# Guarded native (venv + systemd) install for HPPC. Operator-run as root; never run by dev agents.
#   setup-native.sh plan                  print what apply would do; changes nothing
#   setup-native.sh apply                 validate, then install venv + app unit (does NOT enable/start anything)
#   setup-native.sh rollback              stop/disable/remove the app unit and venv
# rollback removes only files carrying this app's marker (units: '# managed-by=video-service-native'; venv and app dir: <dir>/.video-service-native).
# Never touches: the PostgreSQL container/volume (host migration is a separate, Hermes-run step), the broker units, the sock account, the NAS, the work dir,
# staging, or the env file. Never prints env values.
set -eu
MODE=${1:-}
case $MODE in plan|apply|rollback) ;; *) echo "usage: $0 plan | apply | rollback" >&2; exit 2 ;; esac

SRC=${SRC:-$(cd "$(dirname "$0")/../../.." && pwd)}
HERE=$(cd "$(dirname "$0")" && pwd)
UNITS=${UNITS:-/etc/systemd/system}
VENV=${VENV:-/opt/video-service/venv}
APPDIR=${APPDIR:-/opt/video-service/app}
PYTHON=${PYTHON:-/usr/bin/python3}
UV=${UV:-}
if [ -z "$UV" ]; then for UV in /usr/local/bin/uv /usr/bin/uv; do [ -x "$UV" ] && break; done; fi  # UV override is for tests
ENVDIR=${ENVDIR:-/etc/video-service}
ENV_FILE=$ENVDIR/native.env
WORK=${WORK:-/var/lib/video-service/work}
NAS=${NAS_MOUNT:-/mnt/nas}
ACCT=video-service-sock
ID=10001
SOCK=${SOCK:-/run/video-service/broker.sock}
STAGING=${STAGING:-/var/lib/video-service/staging}
APP=video-service.service
fail() { echo "FAIL: $*" >&2; exit 1; }

if [ "$MODE" != rollback ]; then
[ -n "$UV" ] && [ -x "$UV" ] || fail "uv not installed at /usr/local/bin/uv or /usr/bin/uv"
[ -f "$SRC/uv.lock" ] || fail "$SRC/uv.lock missing (run uv lock and commit it)"
"$UV" lock --check --project "$SRC" >/dev/null || fail "uv.lock is not current for pyproject.toml"
fi

if [ "$MODE" = plan ]; then cat <<P
plan (nothing changed):
  require: root, account $ACCT = uid/gid $ID, broker socket $ID/0600, $NAS dir writable by uid $ID, ffmpeg, $PYTHON>=3.12, uv ($UV, /usr/local/bin or /usr/bin), current $SRC/uv.lock,
           running video-service-postgres with host networking, listening on 127.0.0.1:5432 only (no other address),
           no existing/loaded/drop-in unit, venv or app dir, :8080 not listening
  env:     $ENV_FILE root:$ACCT 0640 (operator creates inside the still-0700 $ENVDIR; see native.env.example), no placeholder, URL 127.0.0.1|localhost:5432
  dir:     $ENVDIR root:root 0700 -> root:$ACCT 0750 (apply does it; refuses symlink/foreign owner; $ENVDIR/postgres must already be root 0700 with real 0600 files/0700 dirs of any owner; every other entry besides native.env must be root-owned with no group/other bits, except a regular root-owned non-writable app.env.example; none are changed)
  create:  work dir $WORK ($ID, 0750) if absent; app dir $APPDIR (pyproject.toml, uv.lock, videosvc/); venv $VENV (UV_PROJECT_ENVIRONMENT, uv sync --locked --no-dev --no-editable); unit $UNITS/$APP
  not done: enable/start (operator: systemctl enable --now $APP), no DB/network/NAS/broker changes
  rollback: setup-native.sh rollback (removes only the marked unit/venv/app dir; keeps env file, work dir, staging, account, DB)
P
exit 0; fi
[ "$(id -u)" = 0 ] || fail "must run as root"

MARK='# managed-by=video-service-native'
owned() { [ -f "$1" ] && [ ! -L "$1" ] && grep -qxF "$MARK" "$1"; }
if [ "$MODE" = rollback ]; then
  rc=0
  f=$UNITS/$APP
  if [ -e "$f" ] || [ -L "$f" ]; then
    if owned "$f"; then systemctl disable --now "$APP" 2>/dev/null || true; rm -f "$f"
    else echo "SKIP: $f is not managed by video-service-native; left in place" >&2; rc=1; fi
  fi
  for d in "$VENV" "$APPDIR"; do
    if [ -e "$d" ] || [ -L "$d" ]; then
      if [ -d "$d" ] && [ ! -L "$d" ] && [ -f "$d/.video-service-native" ]; then rm -rf "$d"
      else echo "SKIP: $d has no ownership marker; left in place" >&2; rc=1; fi
    fi
  done
  systemctl daemon-reload
  [ "$rc" = 0 ] || fail "rollback incomplete (see SKIP/REFUSE above); everything marked as ours was removed"
  echo "rolled back (kept env file, work dir, staging, account, PostgreSQL)"; exit 0
fi

# --- apply: every guard before the first change ---
[ "$(getent passwd "$ACCT" | cut -d: -f3,4)" = "$ID:$ID" ] || fail "account $ACCT must exist with uid/gid $ID (install.sh creates it)"
[ -S "$SOCK" ] && [ "$(stat -c '%u %a' "$SOCK")" = "$ID 600" ] || fail "broker socket $SOCK missing or not $ID/0600"
[ -d "$NAS" ] && [ ! -L "$NAS" ] || fail "$NAS must be a real directory"
setpriv --reuid $ID --regid $ID --clear-groups test -w "$NAS" || fail "uid $ID cannot write $NAS"
[ -d "$STAGING" ] && [ "$(stat -c '%u' "$STAGING")" = 0 ] && [ $((0$(stat -c '%a' "$STAGING") & 022)) = 0 ] || fail "$STAGING must be root-owned, not group/other-writable"
command -v ffmpeg >/dev/null || fail "ffmpeg not installed"
"$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 12))' || fail "$PYTHON >= 3.12 required"
for p in "$UNITS/$APP" "$UNITS/$APP.d" "$VENV" "$APPDIR"; do
  [ ! -e "$p" ] && [ ! -L "$p" ] || fail "$p already exists; run rollback (removes only what this script installed) or resolve by hand"
done
# unit loaded from elsewhere (/usr/lib, /run, generators) or still active
[ "$(systemctl show -p LoadState --value "$APP")" = not-found ] || fail "systemd already knows unit $APP"
command -v ss >/dev/null || fail "ss not installed"
[ -z "$(ss -H -ltn "sport = :8080")" ] || fail "port 8080 already listening"
# PostgreSQL: same container, host network, bound to loopback only (the host migration is done by the operator, not by this script)
[ "$(docker inspect -f '{{.State.Running}}' video-service-postgres 2>/dev/null)" = true ] || fail "video-service-postgres not running"
[ "$(docker inspect -f '{{.HostConfig.NetworkMode}}' video-service-postgres 2>/dev/null)" = host ] || fail "video-service-postgres is not host-networked"
ss -H -ltn "sport = :5432" | awk '$4 !~ /^127\.0\.0\.1:/ { bad = 1 } END { exit (bad || NR == 0) }' || fail "port 5432 must be listening on 127.0.0.1 only"
[ -d "$ENVDIR" ] && [ ! -L "$ENVDIR" ] && [ "$(stat -c '%u' "$ENVDIR")" = 0 ] || fail "$ENVDIR must be a real root-owned directory"
case "$(stat -c '%G %a' "$ENVDIR")" in "root 700"|"$ACCT 750") ;; *) fail "$ENVDIR must be root:root 0700 or root:$ACCT 0750" ;; esac
PG=$ENVDIR/postgres
if [ -e "$PG" ] || [ -L "$PG" ]; then
  [ -d "$PG" ] && [ ! -L "$PG" ] && [ "$(stat -c '%U %a' "$PG")" = "root 700" ] || fail "$PG must stay root 0700"
  # Owner is not checked: some secrets are owned by the container uid (e.g. 999:999 0600); the root 0700 dir keeps them unreachable.
  [ -z "$(find "$PG" -mindepth 1 ! \( -type f -perm 600 -o -type d -perm 700 \) -print -quit)" ] || fail "$PG contents must be real private files 0600 or dirs 0700"
fi
# Group gets traversal of $ENVDIR: nothing else in it may be reachable by group/other (e.g. Docker app.env, credentials).
# Exception: a root-owned, non-writable, regular app.env.example template (public, no secrets).
[ -z "$(find "$ENVDIR" -mindepth 1 -maxdepth 1 ! -name native.env ! -name postgres ! \( -name app.env.example -type f -user root ! -perm /022 \) \( ! -user root -o -type l -o -perm /077 \) -print -quit)" ] || fail "an entry in $ENVDIR (besides native.env, postgres, app.env.example) is not root-owned/private; fix it first"
[ -f "$ENV_FILE" ] && [ ! -L "$ENV_FILE" ] || fail "$ENV_FILE missing (create from native.env.example)"
[ "$(stat -c '%U:%G %a' "$ENV_FILE")" = "root:$ACCT 640" ] || fail "$ENV_FILE must be root:$ACCT 0640"
val() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1; }
u=$(val VS_DATABASE_URL); pw=
case $u in postgresql://video_service:*@127.0.0.1:5432/video_service) pw=${u#postgresql://video_service:}; pw=${pw%%@*} ;;
           postgresql://video_service:*@localhost:5432/video_service) pw=${u#postgresql://video_service:}; pw=${pw%%@*} ;; esac
[ "${#pw}" = 64 ] && ! printf %s "$pw" | LC_ALL=C grep -q '[^0-9a-f]' || fail "VS_DATABASE_URL must be postgresql://video_service:<64 hex>@127.0.0.1:5432/video_service"
unset u pw
[ "$(val VS_ROOTS)" = "{\"media\":\"$NAS\"}" ] && [ "$(val VS_PUBLISH_ROOTS)" = "{\"media\":\"$NAS\"}" ] || fail "VS_ROOTS/VS_PUBLISH_ROOTS must be {\"media\":\"$NAS\"}"
[ "$(val VS_HOST)" = 127.0.0.1 ] && [ "$(val VS_PORT)" = 8080 ] || fail "VS_HOST must be 127.0.0.1 and VS_PORT 8080"
[ "$(val VS_WORK_DIR)" = "$WORK" ] && [ "$(val VS_PROCESSING)" = real ] && [ "$(val VS_PUBLISH_REQUIRED)" = true ] || fail "VS_WORK_DIR/VS_PROCESSING/VS_PUBLISH_REQUIRED wrong"
[ "$(val VS_HPPC)" = "{\"socket\":\"$SOCK\",\"staging\":\"$STAGING\"}" ] || fail "VS_HPPC must name $SOCK and $STAGING"

# --- changes ---
# Group traversal only; secrets elsewhere in $ENVDIR keep their own 0600/0700 modes. Chgrp before chmod: never widen first.
chgrp $ACCT "$ENVDIR"; chmod 0750 "$ENVDIR"
[ -L "$WORK" ] && fail "$WORK is a symlink"
install -d -o $ID -g $ID -m 0750 "$WORK"
# Persistent root-owned copy; the source bundle may be deleted. Marker first so a failed step is still rollback-able.
install -d -m 0755 "$APPDIR"
: > "$APPDIR/.video-service-native"
cp -R "$SRC/pyproject.toml" "$SRC/uv.lock" "$SRC/videosvc" "$APPDIR/"
find "$APPDIR" -name __pycache__ -prune -exec rm -rf {} +
export UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1
"$UV" venv --python "$PYTHON" "$VENV"
: > "$VENV/.video-service-native"
UV_PROJECT_ENVIRONMENT=$VENV "$UV" sync --locked --no-dev --no-editable --python "$PYTHON" --project "$APPDIR"
sed "s|@UV@|$UV|" "$HERE/$APP" > "$UNITS/$APP.tmp"; chmod 0644 "$UNITS/$APP.tmp"; mv "$UNITS/$APP.tmp" "$UNITS/$APP"
systemctl daemon-reload
echo "installed venv and unit (not enabled). Next: systemctl enable --now $APP"
