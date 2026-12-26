#!/bin/sh
# Validates, then (only with `start`) creates the video-service container on HPPC. Operator-run; never run by dev agents.
#   start-video-service.sh check            validate only (read-only docker inspects + one DB probe container)
#   start-video-service.sh start --dry-run  validate, print the docker run command, run nothing
#   start-video-service.sh start            validate, then `docker run -d` (refuses if the container name exists)
# Never sources the env file, never prints its values (the DB URL holds the password), never creates/removes/edits
# any host dir, mount, network, volume, the PostgreSQL container or the broker units.
set -eu

MODE=${1:-}; DRY=0
case "$MODE:${2:-}" in check:|start:|start:--dry-run) [ -z "${2:-}" ] || DRY=1 ;; *) echo "usage: $0 check | start [--dry-run]" >&2; exit 2 ;; esac

ENV_FILE=${ENV_FILE:-/etc/video-service/app.env}
IMAGE=${IMAGE:-video-service:local-candidate}
NAME=${NAME:-video-service}
NETWORK=${NETWORK:-video-service-db}
DB_CONTAINER=${DB_CONTAINER:-video-service-postgres}
PORT=${PORT:-8080}
WORK_DIR=${WORK_DIR:-/var/lib/video-service/work}      # host-local, persistent; must be owned by 10001
STAGING=${STAGING:-/var/lib/video-service/staging}     # root-owned, not group/other-writable (broker contract)
SOCKET_DIR=${SOCKET_DIR:-/run/video-service}
NAS=${NAS_MOUNT:-/mnt/nas}                             # the one approved rw NAS mount (read + publish); override: tests only
APP_UID=${APP_UID:-10001}                              # keep in sync with Dockerfile and the systemd units (override: tests only)
ROOT_UID=${ROOT_UID:-0}                                # override: tests only

fail() { echo "FAIL: $*" >&2; exit 1; }
ok() { echo "ok: $*"; }
val() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1; }   # value stays in a variable; never echoed
D() { docker "$@"; }

# --- env file (values never printed) ---
[ -f "$ENV_FILE" ] && [ ! -L "$ENV_FILE" ] || fail "env file missing or a symlink: $ENV_FILE"
case $(stat -c '%a' "$ENV_FILE") in 600|400) ;; *) fail "env file must be mode 0600/0400" ;; esac
[ "$(stat -c '%u' "$ENV_FILE")" = "$ROOT_UID" ] || fail "env file must be root-owned"
# password = `openssl rand -hex 32`: exactly 64 lowercase hex. Held in a variable, never printed.
u=$(val VS_DATABASE_URL); pre=postgresql://video_service:; suf=@$DB_CONTAINER:5432/video_service; pw=
case $u in "$pre"*"$suf") pw=${u#"$pre"}; pw=${pw%"$suf"} ;; esac
[ "${#pw}" = 64 ] && ! printf '%s' "$pw" | LC_ALL=C grep -q '[^0-9a-f]' ||
  fail "VS_DATABASE_URL must be postgresql://video_service:<64 lowercase hex chars>@$DB_CONTAINER:5432/video_service"
unset u pw
[ "$(val VS_ROOTS)" = '{"media":"/nas"}' ] || fail 'VS_ROOTS must be {"media":"/nas"}'
[ "$(val VS_PUBLISH_ROOTS)" = '{"media":"/nas"}' ] || fail 'VS_PUBLISH_ROOTS must be {"media":"/nas"}'
[ "$(val VS_WORK_DIR)" = /work ] || fail "VS_WORK_DIR must be /work"
[ "$(val VS_PROCESSING)" = real ] || fail "VS_PROCESSING must be real"
[ "$(val VS_HPPC)" = "{\"socket\":\"$SOCKET_DIR/broker.sock\",\"staging\":\"$STAGING\"}" ] || fail "VS_HPPC must name the broker socket and staging paths used here"
[ "$(val VS_PUBLISH_REQUIRED)" = true ] || fail "VS_PUBLISH_REQUIRED must be true (unpublished jobs must fail, not succeed)"
ok "env file (values not shown)"

# --- host paths ---
[ -d "$NAS" ] && [ ! -L "$NAS" ] || fail "$NAS must be an existing directory (not a symlink)"
ok "NAS mount $NAS (rw by user approval; originals protected by the application: no-clobber publish, name checks)"
[ -d "$WORK_DIR" ] && [ ! -L "$WORK_DIR" ] && [ "$(stat -c '%u' "$WORK_DIR")" = "$APP_UID" ] || fail "WORK_DIR must be a real directory owned by uid $APP_UID"
[ -d "$STAGING" ] && [ ! -L "$STAGING" ] && [ "$(stat -c '%u' "$STAGING")" = "$ROOT_UID" ] || fail "$STAGING must be a root-owned directory"
[ $((0$(stat -c '%a' "$STAGING") & 022)) = 0 ] || fail "$STAGING must not be group/other-writable"
S=$SOCKET_DIR/broker.sock
[ -S "$S" ] && [ "$(stat -c '%u %a' "$S")" = "$APP_UID 600" ] || fail "broker socket $S missing or not 10001/0600 (enable hppc-video-broker.socket first)"
ok "work dir, staging, broker socket"

# --- docker objects (inspect only) ---
D image inspect "$IMAGE" >/dev/null 2>&1 || fail "image $IMAGE not found locally"
if D container inspect "$NAME" >/dev/null 2>&1; then fail "container $NAME already exists; refusing to replace it (remove it yourself if intended)"; fi
[ "$(D network inspect -f '{{.Internal}}' "$NETWORK" 2>/dev/null)" = true ] || fail "network $NETWORK missing or not internal"
[ "$(D inspect -f '{{.State.Running}}' "$DB_CONTAINER" 2>/dev/null)" = true ] || fail "$DB_CONTAINER is not running"
D inspect -f '{{json .NetworkSettings.Networks}}' "$DB_CONTAINER" | grep -q "\"$NETWORK\"" || fail "$DB_CONTAINER is not on $NETWORK"
[ -z "$(D inspect -f '{{range $p,$b := .NetworkSettings.Ports}}{{if $b}}x{{end}}{{end}}' "$DB_CONTAINER")" ] || fail "$DB_CONTAINER publishes a port"
ok "image, network, database container, no existing $NAME"

# --- DB: login + migration privilege. Prints only OK or an exception class name, never the URL. Migrations then run
# at app startup (advisory-locked, transactional); a failed migration stops the app, which `docker ps` shows unhealthy.
probe='
import os, sys, psycopg
try:
    with psycopg.connect(os.environ["VS_DATABASE_URL"], connect_timeout=5) as c:
        if not c.execute("SELECT has_schema_privilege(current_user, current_schema(), %s)", ("CREATE",)).fetchone()[0]:
            sys.exit("no CREATE on schema")
except SystemExit: raise
except Exception as e: sys.exit(type(e).__name__)
'
D run --rm --network "$NETWORK" --user "$APP_UID:$APP_UID" --read-only --cap-drop ALL --security-opt no-new-privileges \
  --env-file "$ENV_FILE" --entrypoint python "$IMAGE" -c "$probe" >/dev/null 2>&1 || fail "database probe failed (login, network reachability or CREATE privilege)"
ok "database login and CREATE privilege (migrations run at app startup)"

[ "$MODE" = check ] && { echo "check passed; nothing was changed"; exit 0; }

set -- run -d --name "$NAME" --network "$NETWORK" --user "$APP_UID:$APP_UID" \
  --read-only --tmpfs /tmp:rw,noexec,nosuid,size=256m --cap-drop ALL --security-opt no-new-privileges --pids-limit 256 \
  --restart unless-stopped -p "127.0.0.1:$PORT:8080" --env-file "$ENV_FILE" \
  --health-cmd 'python -c "import urllib.request as u; u.urlopen(\"http://127.0.0.1:8080/health\", timeout=3)"' \
  --health-interval 30s --health-start-period 60s --health-retries 3 \
  -v "$NAS:/nas" -v "$WORK_DIR:/work" -v "$STAGING:$STAGING" -v "$SOCKET_DIR:$SOCKET_DIR"
set -- "$@" "$IMAGE"
if [ "$DRY" = 1 ]; then echo "dry run; would execute: docker $*"; exit 0; fi
D "$@" >/dev/null
echo "started $NAME on 127.0.0.1:$PORT; verify: docker inspect -f '{{.State.Health.Status}}' $NAME"
