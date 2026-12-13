#!/usr/bin/env bash
# Wall-panel kiosk launcher. Installed as /usr/local/bin/panel-kiosk by install-kiosk.sh and started
# from the kiosk user's labwc autostart (Raspberry Pi OS Bookworm/Trixie, Wayland).
#
# 1. Reads SERVER (and optional PANEL, PROFILE_DIR, CHROMIUM, CHROMIUM_FLAGS) from /etc/panel-kiosk.conf.
#    The file is parsed, never executed.
# 2. Waits until $SERVER/healthz answers, so Chromium never shows a network-error page at boot.
# 3. Opens $SERVER/kiosk, which sends this device to its panel when it is paired (or allowlisted),
#    and to the /pair keypad otherwise. The pairing credential is a cookie kept in the persistent
#    Chromium profile: never put a code or token in the URL or in this script's config.
# 4. Relaunches Chromium whenever it exits (crash, or someone closing it with a keyboard).
#
# Flags: --kiosk is fullscreen without browser UI and already suppresses the "Restore pages?" bubble;
# --hide-crash-restore-bubble and the Preferences fix below are belt and braces (UNVERIFIED on the Pi's
# Chromium build). Never use --incognito: the pairing cookie must survive reboots.
set -euo pipefail

CONF=${PANEL_KIOSK_CONF:-/etc/panel-kiosk.conf}

log() {
    printf '%s panel-kiosk: %s\n' "$(date '+%Y-%m-%dT%H:%M:%S')" "$*" >&2
    if command -v logger >/dev/null; then
        logger -t panel-kiosk -- "$*" 2>/dev/null || true
    fi
}

conf_get() { # KEY [DEFAULT]: the last KEY=value; surrounding quotes removed, or a trailing " # comment" dropped
    local key=$1 default=${2-} value=""
    if [[ -r $CONF ]]; then
        value=$(sed -n "s/^[[:space:]]*${key}[[:space:]]*=[[:space:]]*//p" "$CONF" | tail -n 1)
        case $value in
        \"*) value=${value#\"}; value=${value%%\"*} ;;
        \'*) value=${value#\'}; value=${value%%\'*} ;;
        *) value=$(sed -e 's/[[:space:]]\{1,\}#.*$//' -e 's/[[:space:]]*$//' <<<"$value") ;;
        esac
    fi
    printf '%s' "${value:-$default}"
}

SERVER=$(conf_get SERVER)
PANEL=$(conf_get PANEL)
PROFILE_DIR=$(conf_get PROFILE_DIR "$HOME/.local/share/panel-kiosk")
CHROMIUM=$(conf_get CHROMIUM)
EXTRA_FLAGS=$(conf_get CHROMIUM_FLAGS)

SERVER=${SERVER%/}
if [[ -z $SERVER ]]; then
    log "SERVER is not set in $CONF (e.g. SERVER=http://192.168.50.2:8000)"
    exit 1
fi
# Scheme, host and port only: no path, no query string, no user:password@.
if ! [[ $SERVER =~ ^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$ || $SERVER =~ ^https?://\[[0-9A-Fa-f:.]+\](:[0-9]{1,5})?$ ]]; then
    log "SERVER must look like http://<host>:<port> with nothing after the port (got: $SERVER)"
    exit 1
fi
URL="$SERVER/kiosk"
if [[ -n $PANEL ]]; then # only meaningful for a panel in "open" auth mode; the slug is not a secret
    [[ $PANEL =~ ^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$ ]] || { log "PANEL is not a valid slug: $PANEL"; exit 1; }
    URL="$URL?panel=$PANEL"
fi

if [[ -z $CHROMIUM ]]; then
    CHROMIUM=$(command -v chromium || command -v chromium-browser || true)
fi
[[ -n $CHROMIUM ]] || { log "chromium is not installed (sudo apt install chromium)"; exit 1; }

# One launcher per session, even if the compositor runs autostart again.
LOCK="${XDG_RUNTIME_DIR:-/tmp}/panel-kiosk.lock"
exec 9>"$LOCK"
if ! flock -n 9; then
    log "another panel-kiosk is already running"
    exit 0
fi

mkdir -p -- "$PROFILE_DIR"
chmod 0700 -- "$PROFILE_DIR"

FLAGS=(
    --kiosk
    --noerrdialogs
    --disable-infobars
    --no-first-run
    --start-maximized
    --hide-crash-restore-bubble
    --disable-pinch
    --disable-features=OverscrollHistoryNavigation
    --password-store=basic
    --check-for-update-interval=31536000
    "--user-data-dir=$PROFILE_DIR"
)
if [[ -n $EXTRA_FLAGS ]]; then
    read -r -a extra <<<"$EXTRA_FLAGS"
    FLAGS+=("${extra[@]}")
fi

wait_for_server() {
    local waited=0
    until curl -fs -o /dev/null --max-time 3 "$SERVER/healthz"; do
        if ((waited % 60 == 0)); then
            log "waiting for $SERVER/healthz"
        fi
        sleep 2
        waited=$((waited + 2))
    done
}

clear_crash_flag() { # fallback for "Restore pages?" after a power cut
    local prefs="$PROFILE_DIR/Default/Preferences"
    [[ -f $prefs ]] || return 0
    sed -i -e 's/"exit_type":"[^"]*"/"exit_type":"Normal"/' \
        -e 's/"exited_cleanly":false/"exited_cleanly":true/' "$prefs" || true
}

log "starting: $URL"
while :; do
    wait_for_server
    clear_crash_flag
    "$CHROMIUM" "${FLAGS[@]}" "$URL" || log "chromium exited with status $?"
    sleep 2
done
