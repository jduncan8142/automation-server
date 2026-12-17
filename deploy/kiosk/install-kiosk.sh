#!/usr/bin/env bash
# Set up a Raspberry Pi OS (Bookworm/Trixie, labwc) desktop as a wall-panel kiosk.
#
#   sudo deploy/kiosk/install-kiosk.sh --server http://192.168.50.2:8000 --user kiosk
#        [--panel <slug>|''] [--blank-after <seconds>] [--rotate <0|90|180|270>] [--output <name>]
#        [--ntp <server-ip>] [--no-apt] [--allow-admin-user]
#
# Idempotent. It:
#   - refuses a kiosk user that can become root (sudo group, sudoers rule): Chromium runs in a public room
#   - installs chromium and curl (plus swayidle/wlopm with --blank-after, wlr-randr with --rotate, chrony
#     with --ntp)
#   - installs /usr/local/bin/panel-kiosk and writes /etc/panel-kiosk.conf (SERVER, optional PANEL; other
#     settings in an existing file are kept)
#   - writes a managed Chromium policy that locks the browser to SERVER (no DevTools, downloads,
#     printing, file dialogs or other sites, whatever keyboard is plugged in)
#   - adds the panel-kiosk block to the user's ~/.config/labwc/autostart (managed between markers)
#   - with --rotate, rotates the output there (wlr-randr) and maps every touchscreen to that output with a
#     udev rule (WL_OUTPUT), so the compositor applies the same transform to touch
#   - creates the persistent Chromium profile directory and warns if the root filesystem is an overlay
#   - with --ntp, points chrony at the automation server so the kiosk clock is right without internet
# Everything in the kiosk user's home is done as that user (runuser), never as root.
#
# It stores no secret: the kiosk shows /pair on first boot and an admin types a one-time code there.
# Desktop autologin for the kiosk user is set up separately: docs/runbooks/kiosk-setup.md.
set -euo pipefail
umask 022

CONF=/etc/panel-kiosk.conf
POLICY_NAME=panel-kiosk.json
SERVER=""
SERVER_SET=0
PANEL=""
PANEL_SET=0
KIOSK_USER=${SUDO_USER:-}
BLANK_AFTER=""
ROTATE=""
OUTPUT=""
NTP=""
APT=1
ALLOW_ADMIN_USER=0
BEGIN_MARK='# >>> panel-kiosk >>>'
END_MARK='# <<< panel-kiosk <<<'
TOUCH_RULE=/etc/udev/rules.d/90-panel-kiosk-touch.rules
DEFAULT_OUTPUT=DSI-1

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

log() { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33mwarning:\033[0m %s\n' "$*" >&2; }
die() {
    printf '\033[31merror:\033[0m %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<EOF
Usage: sudo $0 --server URL --user NAME [options]

  --server URL         control server, e.g. http://192.168.50.2:8000 (scheme, host, port only);
                       required on the first run, kept on later runs unless given again
  --user NAME          the dedicated, non-admin desktop user that autologins into labwc
                       (default: the sudo caller, which is usually an admin: pass --user)
  --panel SLUG         only for a panel in "open" auth mode on a server with several panels;
                       kept on later runs, --panel '' removes it
  --blank-after SECS   turn the screen off after SECS idle with swayidle + wlopm (e.g. 1800);
                       kept on later runs unless given again; 0 turns it off
  --rotate DEG         rotate the display, and touch with it, by 0, 90, 180 or 270 degrees (wlr-randr), e.g.
                       for a portrait-native Touch Display 2 mounted landscape; kept on later runs unless
                       given again; 0 removes it
  --output NAME        the output --rotate turns (default: $DEFAULT_OUTPUT; run wlr-randr in the kiosk session
                       to list them); kept with the rotation on later runs unless given again
  --ntp HOST           use this NTP server (normally the automation server) via chrony
  --no-apt             do not install packages
  --allow-admin-user   accept a kiosk user that can become root (not recommended)
  -h, --help           show this help
EOF
}

while (($#)); do
    case $1 in
    --server) SERVER=${2:?--server needs a URL}; SERVER_SET=1; shift 2 ;;
    --user) KIOSK_USER=${2:?--user needs a name}; shift 2 ;;
    --panel) PANEL=${2?--panel needs a slug (or '' to remove it)}; PANEL_SET=1; shift 2 ;;
    --blank-after) BLANK_AFTER=${2:?--blank-after needs seconds}; shift 2 ;;
    --rotate) ROTATE=${2:?--rotate needs 0, 90, 180 or 270}; shift 2 ;;
    --output) OUTPUT=${2:?--output needs an output name, e.g. DSI-1}; shift 2 ;;
    --ntp) NTP=${2:?--ntp needs a host}; shift 2 ;;
    --no-apt) APT=0; shift ;;
    --allow-admin-user) ALLOW_ADMIN_USER=1; shift ;;
    -h | --help) usage; exit 0 ;;
    *) usage >&2; die "unknown option: $1" ;;
    esac
done

conf_get() { # FILE KEY: the last KEY=value; surrounding quotes removed, or a trailing " # comment" dropped
    local file=$1 key=$2 value=""
    [[ -r $file ]] || return 0
    value=$(sed -n "s/^[[:space:]]*${key}[[:space:]]*=[[:space:]]*//p" "$file" | tail -n 1)
    case $value in
    \"*) value=${value#\"}; value=${value%%\"*} ;;
    \'*) value=${value#\'}; value=${value%%\'*} ;;
    *) value=$(sed -e 's/[[:space:]]\{1,\}#.*$//' -e 's/[[:space:]]*$//' <<<"$value") ;;
    esac
    printf '%s' "$value"
}

conf_set() { # FILE KEY VALUE: set the active KEY= line (or the first "#KEY=" example); empty VALUE comments it out
    local file=$1 key=$2 value=$3 tmp
    tmp=$(mktemp)
    awk -v key="$key" -v value="$value" '
        function active(line) { return line ~ ("^[[:space:]]*" key "[[:space:]]*=") }
        function example(line) { return line ~ ("^#[[:space:]]*" key "=") }
        NR == FNR { if (active($0)) has_active = 1; else if (example($0) && !first_example) first_example = FNR; next }
        active($0) {
            if (value == "") print "#" $0
            else if (!written) { print key "=" value; written = 1 }
            next
        }
        FNR == first_example && !has_active && value != "" { print key "=" value; written = 1; next }
        { print }
        END { if (value != "" && !written) print key "=" value }
    ' "$file" "$file" >"$tmp"
    cat -- "$tmp" >"$file"
    rm -f -- "$tmp"
}

# ------------------------------------------------------------------------------------------ checks
[[ $EUID -eq 0 ]] || die "run as root (sudo $0 ...)"
[[ -n $KIOSK_USER ]] || die "--user is required when not run through sudo"
[[ $KIOSK_USER != root ]] || die "the kiosk must not run as root; pass --user <desktop user>"
id -u "$KIOSK_USER" >/dev/null 2>&1 || die "no such user: $KIOSK_USER"
KIOSK_HOME=$(getent passwd "$KIOSK_USER" | cut -d: -f6)
[[ $KIOSK_HOME == /* && -d $KIOSK_HOME ]] || die "home directory of $KIOSK_USER not found"
cd / # commands below run as the kiosk user, which may not be able to read the caller's directory

((SERVER_SET)) || SERVER=$(conf_get "$CONF" SERVER)
((PANEL_SET)) || PANEL=$(conf_get "$CONF" PANEL)
SERVER=${SERVER%/}
[[ -n $SERVER ]] || die "--server is required on the first run"
[[ $SERVER =~ ^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$ || $SERVER =~ ^https?://\[[0-9A-Fa-f:.]+\](:[0-9]{1,5})?$ ]] ||
    die "--server must look like http://<host>:<port> (no path, no query, no credentials): $SERVER"
[[ -z $PANEL || $PANEL =~ ^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$ ]] || die "--panel must be a panel slug"
[[ -z $BLANK_AFTER || $BLANK_AFTER =~ ^[0-9]+$ ]] || die "--blank-after must be a number of seconds"
[[ -z $ROTATE || $ROTATE =~ ^(0|90|180|270)$ ]] || die "--rotate must be 0, 90, 180 or 270"
[[ -z $OUTPUT || $OUTPUT =~ ^[A-Za-z0-9._-]+$ ]] || die "--output must be an output name such as DSI-1 or HDMI-A-1"
[[ -z $NTP || $NTP =~ ^[A-Za-z0-9.:-]+$ ]] || die "--ntp must be a host name or IP address"

admin_reasons=()
for group in $(id -nG "$KIOSK_USER"); do
    case $group in
    sudo | wheel | admin | root) admin_reasons+=("member of the '$group' group") ;;
    adm) warn "$KIOSK_USER is in the 'adm' group (can read system logs); remove it: sudo gpasswd -d $KIOSK_USER adm" ;;
    esac
done
if command -v sudo >/dev/null && grep -q 'may run the following commands' <<<"$(LC_ALL=C sudo -n -l -U "$KIOSK_USER" 2>/dev/null)"; then
    admin_reasons+=("allowed to run sudo (sudo -l -U $KIOSK_USER)")
fi
if ((${#admin_reasons[@]})); then
    if ((ALLOW_ADMIN_USER)); then
        warn "the kiosk user '$KIOSK_USER' can become root (${admin_reasons[*]}); continuing (--allow-admin-user)"
    else
        die "the kiosk user '$KIOSK_USER' can become root (${admin_reasons[*]}). Anyone who escapes Chromium on" \
            "the wall panel would be root on the AV network. Create a dedicated desktop user without sudo" \
            "(docs/runbooks/kiosk-setup.md, step 1) and pass --user, or pass --allow-admin-user."
    fi
fi

as_kiosk() { runuser -u "$KIOSK_USER" -- "$@"; }

apt_install() {
    ((APT)) || return 0
    local pkg missing=()
    for pkg in "$@"; do
        grep -q 'install ok installed' <<<"$(dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null)" || missing+=("$pkg")
    done
    ((${#missing[@]})) || return 0
    log "installing apt packages: ${missing[*]}"
    DEBIAN_FRONTEND=noninteractive apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "${missing[@]}"
}

autostart_dir="$KIOSK_HOME/.config/labwc"
autostart="$autostart_dir/autostart"
existing=""
if as_kiosk test -f "$autostart"; then
    existing=$(as_kiosk cat -- "$autostart")
fi
outside=$(sed -e "/^$BEGIN_MARK\$/,/^$END_MARK\$/d" <<<"$existing")
if [[ -z $BLANK_AFTER ]]; then # keep the blanking a previous run enabled (inside the managed block only)
    BLANK_AFTER=$(sed -n "/^$BEGIN_MARK\$/,/^$END_MARK\$/s/^swayidle -w timeout \([0-9][0-9]*\) .*/\1/p" <<<"$existing" | head -n 1)
fi
[[ $BLANK_AFTER == 0 ]] && BLANK_AFTER="" # --blank-after 0 turns it off
# Keep the rotation a previous run enabled ("wlr-randr --output NAME --transform DEG", managed block only).
previous_rotation=$(sed -n "/^$BEGIN_MARK\$/,/^$END_MARK\$/s/^wlr-randr --output \([A-Za-z0-9._-]*\) --transform \([0-9]*\)\$/\1 \2/p" \
    <<<"$existing" | head -n 1)
if [[ -n $previous_rotation ]]; then
    [[ -n $ROTATE ]] || ROTATE=${previous_rotation#* }
    [[ -n $OUTPUT ]] || OUTPUT=${previous_rotation%% *}
fi
OUTPUT=${OUTPUT:-$DEFAULT_OUTPUT}
[[ $ROTATE == 0 ]] && ROTATE="" # --rotate 0 removes it
[[ -z $ROTATE && $OUTPUT != "$DEFAULT_OUTPUT" ]] && warn "--output $OUTPUT has no effect without --rotate"

packages=(chromium curl)
[[ -n $BLANK_AFTER ]] && packages+=(swayidle wlopm)
[[ -n $ROTATE ]] && packages+=(wlr-randr)
[[ -n $NTP ]] && packages+=(chrony)
apt_install "${packages[@]}"

log "installing /usr/local/bin/panel-kiosk"
install -m 0755 -o root -g root "$SCRIPT_DIR/panel-kiosk.sh" /usr/local/bin/panel-kiosk

# ------------------------------------------------------------------------------------------ config
tmp=$(mktemp)
if [[ -f $CONF ]]; then
    cat -- "$CONF" >"$tmp"
else
    cat -- "$SCRIPT_DIR/kiosk.conf.example" >"$tmp"
fi
# Lines whose value does not change are left alone (with any trailing comment).
[[ $(conf_get "$tmp" SERVER) == "$SERVER" ]] || conf_set "$tmp" SERVER "$SERVER"
[[ $(conf_get "$tmp" PANEL) == "$PANEL" ]] || conf_set "$tmp" PANEL "$PANEL"
if ! cmp -s "$tmp" "$CONF"; then
    log "writing $CONF (SERVER=$SERVER${PANEL:+, PANEL=$PANEL})"
    install -m 0644 -o root -g root "$tmp" "$CONF"
fi
rm -f -- "$tmp"

# ------------------------------------------------------------------------------------------ browser policy
# Chromium reads every JSON file in its managed policy directory (Debian's chromium: /etc/chromium;
# older Raspberry Pi builds named chromium-browser may use /etc/chromium-browser: UNVERIFIED, so both).
case $SERVER in
https://*) ws_origin="wss://${SERVER#https://}" ;;
*) ws_origin="ws://${SERVER#http://}" ;;
esac
policy=$(mktemp)
cat >"$policy" <<EOF
{
  "DeveloperToolsAvailability": 2,
  "URLBlocklist": ["*"],
  "URLAllowlist": ["$SERVER", "$ws_origin", "about:blank"],
  "DownloadRestrictions": 3,
  "PrintingEnabled": false,
  "AllowFileSelectionDialogs": false,
  "IncognitoModeAvailability": 1,
  "BrowserGuestModeEnabled": false,
  "BrowserAddPersonEnabled": false,
  "BrowserSignin": 0,
  "SyncDisabled": true,
  "PasswordManagerEnabled": false,
  "AutofillAddressEnabled": false,
  "AutofillCreditCardEnabled": false,
  "TranslateEnabled": false,
  "SpellcheckEnabled": false,
  "BookmarkBarEnabled": false,
  "MetricsReportingEnabled": false,
  "BackgroundModeEnabled": false,
  "TaskManagerEndProcessEnabled": false,
  "AllowDinosaurEasterEgg": false,
  "ScreenCaptureAllowed": false,
  "AudioCaptureAllowed": false,
  "VideoCaptureAllowed": false,
  "DefaultNotificationsSetting": 2,
  "DefaultGeolocationSetting": 2
}
EOF
policy_dirs=(/etc/chromium/policies/managed)
if [[ -d /etc/chromium-browser ]] || command -v chromium-browser >/dev/null; then
    policy_dirs+=(/etc/chromium-browser/policies/managed)
fi
for dir in "${policy_dirs[@]}"; do
    install -d -m 0755 -o root -g root "$dir"
    if ! cmp -s "$policy" "$dir/$POLICY_NAME"; then
        log "writing $dir/$POLICY_NAME (Chromium locked to $SERVER; no DevTools, downloads or printing)"
        install -m 0644 -o root -g root "$policy" "$dir/$POLICY_NAME"
    fi
done
rm -f -- "$policy"

# ------------------------------------------------------------------------------------------ home directory
log "updating $autostart${ROTATE:+ (rotate $OUTPUT by $ROTATE degrees)}${BLANK_AFTER:+ (screen off after $BLANK_AFTER s idle)}"
block_edits=(-e '') # sed needs at least one expression
if [[ -n $ROTATE ]]; then
    block_edits+=(-e "s|^#wlr-randr --output [^ ]* --transform [0-9]*\$|wlr-randr --output $OUTPUT --transform $ROTATE|")
fi
if [[ -n $BLANK_AFTER ]]; then
    block_edits+=(-e "s|^#swayidle -w timeout [0-9]*|swayidle -w timeout $BLANK_AFTER|")
fi
block=$(sed "${block_edits[@]}" -- "$SCRIPT_DIR/labwc-autostart")
if grep -Eq '(^|[[:space:]/])(panel-kiosk|chromium|chromium-browser)([[:space:]]|$)' <<<"$outside"; then
    warn "$autostart already starts chromium or panel-kiosk outside the managed block; remove it"
fi
if grep -Eq '^[[:space:]]*swayidle([[:space:]]|$)' <<<"$outside"; then
    warn "$autostart runs swayidle outside the managed block (raspi-config's Screen Blanking adds one):"
    warn "turn Screen Blanking off in raspi-config (Display Options) and use --blank-after instead"
fi
if grep -Eq '^[[:space:]]*(wlr-randr|kanshi)([[:space:]]|$)' <<<"$outside"; then
    warn "$autostart runs wlr-randr or kanshi outside the managed block, which can undo --rotate:"
    warn "remove it and use --rotate (and --output) instead"
fi
content=$block
[[ -n $outside ]] && content="$outside"$'\n'"$block"
# shellcheck disable=SC2016 # $1 expands in the kiosk user's shell (sh -c '...' sh ARG), not here
as_kiosk sh -c 'umask 077; mkdir -p -- "$1"' sh "$autostart_dir"
# shellcheck disable=SC2016
printf '%s\n' "$content" |
    as_kiosk sh -c 'umask 022; cat >"$1.panel-kiosk-new" && mv -f -- "$1.panel-kiosk-new" "$1"' sh "$autostart"

profile=$(conf_get "$CONF" PROFILE_DIR)
profile=${profile:-$KIOSK_HOME/.local/share/panel-kiosk}
[[ $profile == /* ]] || die "PROFILE_DIR in $CONF must be an absolute path"
# shellcheck disable=SC2016
as_kiosk sh -c 'umask 077; mkdir -p -- "$1" && chmod 0700 -- "$1"' sh "$profile" ||
    warn "could not create the Chromium profile $profile as $KIOSK_USER (the launcher retries at login)"

if [[ $(findmnt -n -o FSTYPE / 2>/dev/null || true) == overlay ]]; then
    warn "the root filesystem is an overlay (Overlay File System is on): the Chromium profile in"
    warn "$profile is lost at every reboot, and with it the pairing. Turn Overlay FS off, set"
    warn "PROFILE_DIR in $CONF to a writable partition, or use allowlist mode."
fi

# ------------------------------------------------------------------------------------------ touch
# wlroots (labwc) passes a touch through the output's transform only when the touchscreen is mapped to that
# output; libinput gives the compositor the mapping from the udev property WL_OUTPUT. A kiosk has one
# display, so every touchscreen goes to the rotated output. udev applies it when the device is added: at
# the next boot.
if [[ -n $ROTATE ]]; then
    rule=$(mktemp)
    printf '%s\n' \
        '# Installed by install-kiosk.sh --rotate: map every touchscreen to the rotated output, so the compositor' \
        "# applies the output's transform to touch. install-kiosk.sh --rotate 0 removes this file." \
        "ACTION!=\"remove\", SUBSYSTEM==\"input\", KERNEL==\"event*\", ENV{ID_INPUT_TOUCHSCREEN}==\"1\", ENV{WL_OUTPUT}=\"$OUTPUT\"" \
        >"$rule"
    if ! cmp -s "$rule" "$TOUCH_RULE"; then
        log "writing $TOUCH_RULE (touchscreens follow $OUTPUT; applies at the next boot)"
        install -d -m 0755 -o root -g root "${TOUCH_RULE%/*}"
        install -m 0644 -o root -g root "$rule" "$TOUCH_RULE"
        udevadm control --reload-rules 2>/dev/null || true
    fi
    rm -f -- "$rule"
elif [[ -e $TOUCH_RULE ]]; then
    log "removing $TOUCH_RULE (no rotation)"
    rm -f -- "$TOUCH_RULE"
    udevadm control --reload-rules 2>/dev/null || true
fi

# ------------------------------------------------------------------------------------------ time
if [[ -n $NTP ]]; then
    log "chrony: using $NTP as the time source"
    install -d -m 0755 /etc/chrony/sources.d
    printf '# Installed by install-kiosk.sh: the automation server serves time on the AV network.\nserver %s iburst prefer\n' \
        "$NTP" >/etc/chrony/sources.d/automation-server.sources
    if grep -Eq '^[[:space:]]*sourcedir[[:space:]]+/etc/chrony/sources.d' /etc/chrony/chrony.conf 2>/dev/null; then
        systemctl restart chrony || warn "could not restart chrony"
    else
        warn "/etc/chrony/chrony.conf has no 'sourcedir /etc/chrony/sources.d' line; add it or add"
        warn "'server $NTP iburst prefer' to chrony.conf yourself"
    fi
fi

rotation=none
[[ -n $ROTATE ]] && rotation="$OUTPUT by $ROTATE degrees (touch: $TOUCH_RULE)"
cat <<EOF

Kiosk installed for user '$KIOSK_USER'.
  launcher: /usr/local/bin/panel-kiosk      config: $CONF
  autostart: $autostart
  profile:   $profile (keeps the pairing cookie)
  policy:    ${policy_dirs[*]/%//$POLICY_NAME}
  rotation:  $rotation

Next:
  1. Make sure the desktop logs in automatically as '$KIOSK_USER' (docs/runbooks/kiosk-setup.md, step 1).
  2. Reboot. The panel shows the pairing keypad (/pair).
  3. In the admin console: Panels -> <panel> -> "Pair a kiosk", then type the 6-digit code on the panel.
  4. Network and physical hardening (kiosk VLAN, enclosure over USB ports, SSH keys only, no keyboard
     shortcuts): docs/runbooks/kiosk-setup.md, step 4.
EOF
