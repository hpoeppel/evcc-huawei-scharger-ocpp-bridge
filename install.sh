#!/bin/sh
# Installs or updates evcc-huawei-scharger-ocpp-bridge.
# Usage: sudo ./install.sh [directory]
# Without a directory an existing installation is updated in place,
# otherwise /opt/evcc-huawei-scharger-ocpp-bridge is used.
set -eu
NAME=evcc-huawei-scharger-ocpp-bridge
USR=evcc-scharger
UNITS=/etc/systemd/system

fail() { echo "$1" >&2; exit 1; }

[ "$(id -u)" = 0 ] || fail "Please run with sudo."
# directory of an existing installation, if any
PREV=$(sed -n 's|^ReadWritePaths=\(.*\)/data$|\1|p' "$UNITS/$NAME.service" 2>/dev/null || true)
DIR=${1:-${PREV:-/opt/$NAME}}
DIR=${DIR%/}
case $DIR in
    *[!A-Za-z0-9/._-]* | *..*) fail "Please choose a path without spaces or special characters." ;;
    /?*/?*) ;;
    *) fail "Please give a full path such as /opt/$NAME." ;;
esac
cd "$(dirname "$0")"

if ! /usr/bin/python3 -c 'import aiohttp' 2>/dev/null; then
    command -v apt-get >/dev/null || fail "Please install Python 3.8+ and aiohttp first."
    apt-get update
    apt-get install -y python3-aiohttp
fi
id $USR >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin $USR
mkdir -p "$DIR"
[ "$(pwd -P)" != "$(cd "$DIR" && pwd -P)" ] || fail "Please run this from a copy outside of $DIR."

install -m 644 evcc_huawei_scharger_ocpp_bridge.py evcc-charger.yaml README.md LICENSE "$DIR/"
CONF=$DIR/$NAME.conf
if [ ! -e "$CONF" ]; then
    SRC=$NAME.conf
    if [ -n "$PREV" ] && [ -e "$PREV/$NAME.conf" ]; then SRC=$PREV/$NAME.conf; fi
    echo "Configuration taken from $SRC"
    install -m 640 -o root -g $USR "$SRC" "$CONF"
fi
setpriv --reuid $USR --regid $USR --clear-groups test -r "$CONF" ||
    fail "The service user cannot read $DIR (check the permissions of its parent directories)."

# Everything is in place: switch over
if [ -e "$UNITS/$NAME.service" ]; then systemctl stop $NAME; fi
install -d -m 750 -o $USR -g $USR "$DIR/data"
if [ -n "$PREV" ] && [ "$PREV" != "$DIR" ] && [ -e "$PREV/data/state.json" ]; then
    cp "$PREV/data/state.json" "$DIR/data/state.json"
fi
[ ! -e "$DIR/data/state.json" ] || chown $USR:$USR "$DIR/data/state.json"

sed "s|@DIR@|$DIR|g" $NAME.service >"$UNITS/$NAME.service"
systemctl daemon-reload
systemctl enable $NAME
systemctl restart $NAME
sleep 2
systemctl --no-pager --lines=5 status $NAME
echo "Installed in $DIR"
