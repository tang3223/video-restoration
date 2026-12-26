#!/bin/sh
# Installs ONLY the video-service broker on HPPC: root-owned broker, its systemd socket units (not enabled) and root-owned 0755 staging dir.
# No sudoers file is written or removed: the service reaches the broker only through the Unix socket. Review `sh install.sh --dry-run` (no root, changes nothing), then run once as root on HPPC.
# Never touches /etc/sudoers*. Not executed by the service or by development agents.
set -eu

BROKER=/usr/local/libexec/hppc-video-broker
STAGING_PARENT=/var/lib/video-service
STAGING=$STAGING_PARENT/staging
UNITS=/etc/systemd/system
SOCK_ID=10001   # must match SocketUser/SocketGroup in the socket unit, VS_BROKER_CLIENT_UID and the Dockerfile
SOCK_NAME=video-service-sock
here=$(cd "$(dirname "$0")" && pwd)
SRC=$here/hppc_video_broker.py

dry=0
case "${1:-}" in
  --dry-run) dry=1 ;;
  "") ;;
  *) echo "usage: $0 [--dry-run]" >&2; exit 2 ;;
esac

if [ "$dry" = 1 ]; then
  echo "plan (dry run, nothing changed):"
  echo "  1. python3 syntax check of $SRC"
  echo "  2. install root:root 0755 $BROKER (atomic rename from a temp file in the same dir)"
  echo "  3. install -d root:root 0755 $STAGING_PARENT and $STAGING (refuse if either is a symlink)"
  echo "  3b. ensure locked nologin system group+user $SOCK_NAME at fixed uid/gid $SOCK_ID (systemd resolves SocketUser via NSS); refuse, changing nothing, if uid/gid/name belongs to anything else; an exact match is left untouched"
  echo "  4. install systemd units (NOT enabled/started): $UNITS/hppc-video-broker.socket and hppc-video-broker@.service"
  echo "  5. no sudoers changes; units are not enabled or started"
  exit 0
fi

[ "$(id -u)" = 0 ] || { echo "must run as root" >&2; exit 1; }
[ -f "$SRC" ] || { echo "missing $SRC" >&2; exit 1; }
python3 -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' "$SRC"
for d in "$STAGING_PARENT" "$STAGING"; do
  [ ! -L "$d" ] || { echo "refusing: $d is a symlink" >&2; exit 1; }
done

# systemd cannot chown the socket to a uid with no passwd entry, so own it with a dedicated locked account. Never modifies existing accounts.
g=$(getent group "$SOCK_ID" || true); gn=$(getent group "$SOCK_NAME" || true)
u=$(getent passwd "$SOCK_ID" || true); un=$(getent passwd "$SOCK_NAME" || true)
if [ -n "$g$gn" ]; then [ "$g" = "$gn" ] && [ "$(echo "$g" | cut -d: -f1,3)" = "$SOCK_NAME:$SOCK_ID" ] || { echo "refusing: gid $SOCK_ID or group $SOCK_NAME is in use by another group" >&2; exit 1; }; fi
if [ -n "$u$un" ]; then [ "$u" = "$un" ] && [ "$(echo "$u" | cut -d: -f1,3,4)" = "$SOCK_NAME:$SOCK_ID:$SOCK_ID" ] || { echo "refusing: uid $SOCK_ID or user $SOCK_NAME is in use by another account" >&2; exit 1; }; fi

tmp_b=$(mktemp "$(dirname "$BROKER")/.broker.XXXXXX")
trap 'rm -f "$tmp_b"' EXIT

[ -n "$g" ] || groupadd --system --gid "$SOCK_ID" "$SOCK_NAME"
[ -n "$u" ] || useradd --system --uid "$SOCK_ID" --gid "$SOCK_ID" --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$SOCK_NAME"
install -o root -g root -m 0755 "$SRC" "$tmp_b"
install -d -o root -g root -m 0755 "$STAGING_PARENT" "$STAGING"
mv -f "$tmp_b" "$BROKER"
for u in hppc-video-broker.socket hppc-video-broker@.service; do install -o root -g root -m 0644 "$here/systemd/$u" "$UNITS/$u"; done
systemctl daemon-reload  # units stay disabled; the operator enables the socket after review
echo "installed $BROKER, $STAGING and units (not enabled)"
