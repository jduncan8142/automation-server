#!/usr/bin/env bash
# Install or update automation-server on Debian or Raspberry Pi OS (systemd).
#
#   sudo deploy/install.sh                                  # this checkout + the neutral demo pack
#   sudo deploy/install.sh --pack /path/to/site-pack        # this checkout + a site's instance pack
#   sudo deploy/install.sh --git <url> [--ref <branch|tag>] # clone or update the code from git instead
#
# Idempotent: run it again to update the code and dependencies. It:
#   1. installs missing apt packages (curl, ca-certificates; git with --git; python3-venv if uv is absent)
#   2. creates the system user "automation" (no login shell, no home under /home)
#   3. puts the code in /opt/automation-server (root-owned; tracked files of this checkout, or a git clone)
#   4. stops a running service, then builds /opt/automation-server/.venv with uv (uv sync --locked
#      --no-dev), keeping the Python interpreter under /opt/automation-server/python so the service can
#      run with ProtectHome=yes
#   5. creates the data directory /var/lib/automation-server (0700) from the instance pack ONCE; an
#      existing data directory is never overwritten (only secrets and DB migrations are ensured)
#   6. installs and enables automation-server.service, (re)starts it and waits for /healthz (no answer
#      within 60 s fails the run); a failed or interrupted run that stopped the service starts it again
#   7. installs /usr/local/bin/automation-server, the admin CLI wrapper (runs as the service user)
#
# --prefix, --data-dir and --user are remembered (in that wrapper): a later plain run updates the same
# installation, and a run with different values is refused instead of silently re-targeting the service.
# The code and data directories must be dedicated to automation-server: absent, empty, or already an
# automation-server code/data directory; system directories such as /opt or /var/lib are refused.
#
# It never asks for, stores or prints a password, PIN or token. Create the first admin, the PIN and
# kiosk pairing codes afterwards; the summary at the end lists the commands.
#
# See docs/runbooks/install-server.md.
set -euo pipefail
umask 022 # code and the virtualenv are world-readable; the data directory sets its own 0700

PREFIX=/opt/automation-server
DATA_DIR=/var/lib/automation-server
DEFAULT_DATA_DIR=/var/lib/automation-server
SERVICE_USER=automation
SERVICE_GROUP=automation # the user's primary group, read once the user exists
PACK=examples/demo
PACK_DIR="" # PACK resolved to an absolute directory (only needed for a new data directory)
GIT_URL=""
GIT_REF=main
START=1
APT=1
UV_BIN=""
UV_VERSION=0.9.26 # matches CI; only used when uv has to be bootstrapped
UNIT=automation-server.service
WRAPPER=/usr/local/bin/automation-server
PREFIX_SET=0
DATA_DIR_SET=0
USER_SET=0
WAS_ACTIVE=0        # the service was running when this run started
RESTART_ON_EXIT=0   # set while the service is stopped for the update
HEALTH_TIMEOUT_S=60 # how long to wait for GET /healthz after (re)starting the service

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
SOURCE_DIR=$(cd -- "$SCRIPT_DIR/.." && pwd)
CALLER_PWD=$PWD # relative --pack paths are tried here first

log() { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33mwarning:\033[0m %s\n' "$*" >&2; }
die() {
    printf '\033[31merror:\033[0m %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<EOF
Usage: sudo $0 [options]

Options:
  --pack DIR       instance pack for a NEW data directory (default: $PACK; a relative path is looked
                   up in the current directory, then in this checkout, then in the code directory)
  --git URL        install the code from this git repository instead of this checkout
                   (https:// for a public repository; ssh:// or git@host:path with a deploy key for a
                   private fork; no user:password@ in https URLs)
  --ref REF        branch or tag to check out with --git (default: $GIT_REF)
  --prefix DIR     dedicated code directory (default: $PREFIX; remembered for later runs)
  --data-dir DIR   dedicated data directory (default: $DATA_DIR; remembered for later runs)
  --user NAME      service account (default: $SERVICE_USER; remembered for later runs)
  --uv PATH        use this uv binary (default: uv on PATH, else a pinned uv $UV_VERSION in PREFIX/.tools)
  --no-start       install and enable the service, but do not start it (a service that was running
                   before the update is started again anyway)
  --no-apt         do not install apt packages
  -h, --help       show this help
EOF
}

while (($#)); do
    case $1 in
    --pack) PACK=${2:?--pack needs a directory}; shift 2 ;;
    --git) GIT_URL=${2:?--git needs a URL}; shift 2 ;;
    --ref) GIT_REF=${2:?--ref needs a branch or tag}; shift 2 ;;
    --prefix) PREFIX=${2:?--prefix needs a directory}; PREFIX_SET=1; shift 2 ;;
    --data-dir) DATA_DIR=${2:?--data-dir needs a directory}; DATA_DIR_SET=1; shift 2 ;;
    --user) SERVICE_USER=${2:?--user needs a name}; USER_SET=1; shift 2 ;;
    --uv) UV_BIN=${2:?--uv needs a path}; shift 2 ;;
    --no-start) START=0; shift ;;
    --no-apt) APT=0; shift ;;
    -h | --help) usage; exit 0 ;;
    *) usage >&2; die "unknown option: $1" ;;
    esac
done

# ------------------------------------------------------------------------------------------ checks
[[ $EUID -eq 0 ]] || die "run as root (sudo $0 ...)"

remembered() { # KEY: the value install.sh wrote into the installed CLI wrapper, if any
    [[ -f $WRAPPER ]] || return 0
    sed -n "s/^$1=//p" "$WRAPPER" | head -n 1
}

adopt_installed() { # OPTION KEY CURRENT WAS_SET: print the value to use, or refuse a re-target
    local option=$1 key=$2 current=$3 was_set=$4 installed
    installed=$(remembered "$key")
    if [[ -z $installed || $installed == "$current" ]]; then
        printf '%s' "$current"
    elif ((was_set)); then
        die "this host's installation uses $option $installed ($WRAPPER), not $current. Re-run with" \
            "$option $installed, or uninstall first to move it (docs/runbooks/install-server.md#uninstall)."
    else
        printf '%s' "$installed"
    fi
}

PREFIX=$(adopt_installed --prefix PREFIX "${PREFIX%/}" "$PREFIX_SET")
DATA_DIR=$(adopt_installed --data-dir DATA_DIR "${DATA_DIR%/}" "$DATA_DIR_SET")
SERVICE_USER=$(adopt_installed --user SERVICE_USER "$SERVICE_USER" "$USER_SET")

check_dir_option() { # OPTION DIR: an absolute, normalised path that is not a system directory
    local option=$1 dir=$2
    [[ $dir =~ ^/[A-Za-z0-9._/-]+$ ]] || die "$option must be an absolute path of letters, digits and ._/-"
    [[ /$dir/ != */./* && /$dir/ != */../* && $dir != *//* ]] ||
        die "$option must not contain '.', '..' or empty path components: $dir"
    [[ $dir =~ ^/[^/]+/[^/]+ ]] || die "$option must be a dedicated directory such as /opt/automation-server, not $dir"
    case $dir in
    /usr/local | /usr/bin | /usr/sbin | /usr/lib | /usr/lib32 | /usr/lib64 | /usr/libexec | /usr/share | \
        /usr/src | /usr/include | /usr/local/bin | /usr/local/sbin | /usr/local/lib | /usr/local/share | \
        /usr/local/src | /usr/local/etc | /usr/local/include | /var/lib | /var/cache | /var/log | /var/tmp | \
        /var/opt | /var/local | /var/spool | /var/mail | /var/backups | /var/www | /etc/* | /proc/* | /sys/* | \
        /dev/* | /run/* | /boot/* | /tmp/*)
        die "$option must be a dedicated directory such as /opt/automation-server, not $dir" ;;
    esac
    # The unit runs with ProtectHome=yes: /home, /root and /run/user do not exist for the service, so code
    # or data there cannot work (and an in-place install would leave root-owned files in a checkout).
    local resolved
    resolved=$(realpath -m -- "$dir" 2>/dev/null || printf '%s' "$dir")
    case "$dir:$resolved" in
    /home/*:* | /root/*:* | *:/home/* | *:/root/*)
        die "$option must not be under /home or /root ($dir): the service runs with ProtectHome=yes and" \
            "cannot see them. Use the default, or a dedicated directory such as /srv/automation-server." ;;
    esac
}

is_code_dir() { # DIR: absent, empty, or an automation-server code directory
    local dir=$1
    [[ -e $dir ]] || return 0
    [[ -d $dir && ! -L $dir ]] || return 1
    [[ -n $(ls -A -- "$dir") ]] || return 0
    [[ -f $dir/pyproject.toml ]] && grep -Eq '^name[[:space:]]*=[[:space:]]*"automation-server"' "$dir/pyproject.toml"
}

is_data_dir() { # DIR: absent, empty, or an automation-server data directory
    local dir=$1
    [[ -e $dir ]] || return 0
    [[ -d $dir && ! -L $dir ]] || return 1
    [[ -n $(ls -A -- "$dir") ]] || return 0
    [[ -f $dir/config.toml ]]
}

check_dir_option --prefix "$PREFIX"
check_dir_option --data-dir "$DATA_DIR"
[[ $PREFIX != "$DATA_DIR" && $DATA_DIR != "$PREFIX"/* && $PREFIX != "$DATA_DIR"/* ]] ||
    die "--prefix and --data-dir must be separate directories"
is_code_dir "$PREFIX" ||
    die "$PREFIX is not empty and not an automation-server code directory; refusing to write into it (--prefix)"
is_data_dir "$DATA_DIR" ||
    die "$DATA_DIR is not empty and has no config.toml; refusing to use it as the data directory (--data-dir)"
[[ $SERVICE_USER =~ ^[a-z_][a-z0-9_-]{0,31}$ && $SERVICE_USER != root ]] || die "--user must be a valid system user name (not root)"
[[ $GIT_REF =~ ^[A-Za-z0-9._/-]+$ && $GIT_REF != -* ]] || die "--ref may only contain letters, digits and ._/-"
if [[ -n $GIT_URL ]]; then
    [[ $GIT_URL != -* ]] || die "--git URL must not start with '-'"
    [[ ! $GIT_URL =~ ^[Hh][Tt][Tt][Pp][Ss]?://[^/]*@ ]] ||
        die "--git: no credentials in the URL (they would be logged and kept in $PREFIX/.git/config). Use an" \
            "SSH URL with a read-only deploy key: docs/runbooks/install-server.md"
fi
command -v systemctl >/dev/null || die "systemd is required (systemctl not found)"
if [[ -r /etc/os-release ]]; then
    # shellcheck source=/dev/null
    os_id=$(. /etc/os-release && printf '%s %s' "${ID:-}" "${ID_LIKE:-}")
    [[ $os_id == *debian* || $os_id == *raspbian* ]] || warn "not a Debian-family system ($os_id); continuing"
fi
cd / # commands below run as the service user, which cannot read the caller's working directory

# ------------------------------------------------------------------------------------------ steps
apt_install() {
    ((APT)) || return 0
    local pkg missing=()
    for pkg in "$@"; do
        grep -q 'install ok installed' <<<"$(dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null)" || missing+=("$pkg")
    done
    ((${#missing[@]})) || return 0
    log "installing apt packages: ${missing[*]}"
    # A fresh cloud VM (Ubuntu, Debian) runs unattended-upgrades at first boot: wait for the dpkg lock.
    DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 update -qq
    DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -y -qq --no-install-recommends \
        "${missing[@]}"
}

needs_pack() { [[ ! -f $DATA_DIR/config.toml ]]; }

resolve_pack() { # BASE...: set PACK_DIR to the first BASE/PACK (or PACK itself) that has a config.toml
    local base candidate
    if [[ $PACK == /* ]]; then
        [[ -f $PACK/config.toml ]] && PACK_DIR=$PACK
        return 0
    fi
    for base in "$@"; do
        candidate=${base%/}/$PACK
        if [[ -f $candidate/config.toml ]]; then
            PACK_DIR=$(cd -- "$candidate" && pwd)
            return 0
        fi
    done
}

ensure_user() {
    if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
        log "creating system user $SERVICE_USER"
        useradd --system --user-group --home-dir "$DATA_DIR" --no-create-home \
            --shell /usr/sbin/nologin --comment "automation-server service" "$SERVICE_USER"
    fi
    SERVICE_GROUP=$(id -gn "$SERVICE_USER")
    if [[ -f $DATA_DIR/config.toml ]]; then # an existing data directory must already be the service's
        local owner
        owner=$(stat -c %U -- "$DATA_DIR")
        [[ $owner == "$SERVICE_USER" ]] ||
            die "$DATA_DIR belongs to $owner, not $SERVICE_USER; chown -R $SERVICE_USER: it first if it is meant to be used"
    fi
}

source_files() { # NUL-separated paths (relative to SOURCE_DIR) that make up the code
    if git -c safe.directory="$SOURCE_DIR" -C "$SOURCE_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        # Tracked files only (local edits included): never .venv, instance data or other untracked files.
        git -c safe.directory="$SOURCE_DIR" -C "$SOURCE_DIR" ls-files -z
        return 0
    fi
    # Not a git checkout: an explicit allowlist, minus anything that holds instance data.
    local item items=()
    for item in src pyproject.toml uv.lock .python-version README.md LICENSE CONTEXT.md deploy docs examples scripts; do
        [[ -e $SOURCE_DIR/$item ]] && items+=("$item")
    done
    (cd -- "$SOURCE_DIR" && find "${items[@]}" \
        \( -name secrets -o -name backups -o -name .venv -o -name __pycache__ -o -name '*.db' -o -name '*.db-*' \) \
        -prune -o \( -type f -o -type l \) -print0)
}

install_code_from_checkout() {
    if [[ $SOURCE_DIR -ef $PREFIX ]]; then
        log "code: using $PREFIX in place"
        return 0
    fi
    [[ -f $SOURCE_DIR/pyproject.toml && -f $SOURCE_DIR/uv.lock ]] ||
        die "$SOURCE_DIR does not look like an automation-server checkout"
    if source_files | grep -zE '(^|/)secrets/' >/dev/null; then # no -q: a SIGPIPE would hide a match
        die "$SOURCE_DIR contains a secrets/ directory in the files to copy; move instance data out of the checkout"
    fi
    log "code: copying $SOURCE_DIR -> $PREFIX"
    install -d -m 0755 -o root -g root "$PREFIX"
    rm -rf -- "${PREFIX:?}/src" # no stale modules from an older version
    source_files | tar -C "$SOURCE_DIR" --null --files-from=- --ignore-failed-read -cf - |
        tar -C "$PREFIX" --no-same-owner -xf -
}

install_code_from_git() {
    apt_install git
    if [[ -d $PREFIX/.git ]]; then
        log "code: updating $PREFIX to $GIT_REF from $GIT_URL"
        git -C "$PREFIX" remote set-url origin "$GIT_URL"
        git -C "$PREFIX" fetch --depth 1 origin "$GIT_REF"
        git -C "$PREFIX" reset --hard FETCH_HEAD # a deployment checkout: no local work to keep
    elif [[ -e $PREFIX/pyproject.toml ]]; then
        die "$PREFIX exists but is not a git checkout; remove it or install without --git"
    else
        log "code: cloning $GIT_URL ($GIT_REF) -> $PREFIX"
        git clone --depth 1 --branch "$GIT_REF" -- "$GIT_URL" "$PREFIX"
    fi
}

ensure_uv() {
    if [[ -n $UV_BIN ]]; then
        [[ -x $UV_BIN ]] || die "--uv $UV_BIN is not executable"
    elif command -v uv >/dev/null; then
        UV_BIN=$(command -v uv)
    elif [[ -x $PREFIX/.tools/bin/uv ]]; then
        UV_BIN=$PREFIX/.tools/bin/uv
    else
        log "bootstrapping uv $UV_VERSION into $PREFIX/.tools (pip, from PyPI)"
        apt_install python3 python3-venv
        python3 -m venv "$PREFIX/.tools"
        "$PREFIX/.tools/bin/pip" install --quiet --disable-pip-version-check --no-input "uv==$UV_VERSION"
        UV_BIN=$PREFIX/.tools/bin/uv
    fi
    log "uv: $UV_BIN ($("$UV_BIN" --version))"
}

restart_after_failure() { # EXIT trap: start the service again if this run stopped it and did not restart it
    ((RESTART_ON_EXIT)) || return 0
    RESTART_ON_EXIT=0
    # Whatever ended the run (an error, Ctrl-C, a dropped SSH session, a closed output pipe), start the
    # service BEFORE printing anything: with the terminal or pipe gone, any write could end this trap.
    trap '' HUP INT PIPE TERM
    local started=1 out=""
    out=$(systemctl start "$UNIT" 2>&1) || started=0
    {
        warn "the update did not finish while $UNIT was stopped; it was started again and may now run a"
        warn "half-updated version: fix the error above and run this installer again."
        ((started)) || warn "could not start $UNIT ($out): journalctl -u $UNIT -n 50"
    } || true
}

stop_for_update() { # the venv, the package and the database schema must not change under a live process
    systemctl is-active --quiet "$UNIT" || return 0
    WAS_ACTIVE=1
    log "systemd: stopping $UNIT for the update (panels show \"Reconnecting\" until it is back)"
    # A signal ends the run with a non-zero status and runs the EXIT trap, which starts the service again.
    trap restart_after_failure EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 141' PIPE
    trap 'exit 143' TERM
    RESTART_ON_EXIT=1
    systemctl stop "$UNIT"
}

sync_environment() {
    log "dependencies: uv sync --locked --no-dev (Python under $PREFIX/python)"
    install -d -m 0755 /var/cache/automation-server
    # --no-editable + --reinstall-package: the service runs an installed copy of the package (compiled
    # to bytecode, so nothing needs to be written under the read-only /opt at runtime), rebuilt from
    # the current sources on every run.
    (cd "$PREFIX" && env \
        UV_PYTHON_INSTALL_DIR="$PREFIX/python" \
        UV_CACHE_DIR=/var/cache/automation-server/uv \
        UV_LINK_MODE=copy \
        UV_COMPILE_BYTECODE=1 \
        "$UV_BIN" sync --locked --no-dev --no-editable --reinstall-package automation-server --quiet)
    # Readable by the service whatever the checkout's modes were (PREFIX is dedicated: checked above);
    # git metadata stays root-only.
    chmod -R u+rwX,go+rX,go-w -- "$PREFIX"
    if [[ -d $PREFIX/.git ]]; then
        chmod -R go-rwx -- "$PREFIX/.git"
    fi
}

as_service() { runuser -u "$SERVICE_USER" -- "$@"; }

init_data_dir() {
    local cli=("$PREFIX/.venv/bin/automation-server" --data-dir "$DATA_DIR")
    if [[ -f $DATA_DIR/config.toml ]]; then
        install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_GROUP" "$DATA_DIR"
        log "data: $DATA_DIR exists; ensuring secrets and migrations (nothing is overwritten)"
        as_service "${cli[@]}" init
    else
        local stage
        [[ -n $PACK_DIR ]] || die "instance pack $PACK has no config.toml"
        install -d -m 0700 -o "$SERVICE_USER" -g "$SERVICE_GROUP" "$DATA_DIR"
        log "data: creating $DATA_DIR from $PACK_DIR"
        # The service user cannot read arbitrary paths (e.g. under /root): hand it a private copy.
        stage=$(mktemp -d)
        cp -R -- "$PACK_DIR/." "$stage/"
        chown -R "$SERVICE_USER:$SERVICE_GROUP" "$stage"
        as_service "${cli[@]}" init --from "$stage"
        rm -rf -- "$stage"
    fi
    if ! as_service "${cli[@]}" check; then
        warn "the site configuration has errors (above); fix them in the admin console or the seed"
    fi
}

install_unit() {
    local dest=/etc/systemd/system/$UNIT tmp
    tmp=$(mktemp)
    sed -e "s|/opt/automation-server|$PREFIX|g" \
        -e "s|^User=automation\$|User=$SERVICE_USER|" \
        -e "s|^Group=automation\$|Group=$SERVICE_GROUP|" \
        "$PREFIX/deploy/systemd/$UNIT" >"$tmp"
    if ! cmp -s "$tmp" "$dest"; then
        log "systemd: installing $dest"
        install -m 0644 "$tmp" "$dest"
    fi
    rm -f -- "$tmp"
    local dropin=/etc/systemd/system/$UNIT.d/data-dir.conf
    if [[ $DATA_DIR != "$DEFAULT_DATA_DIR" ]]; then
        install -d -m 0755 "$(dirname "$dropin")"
        printf '[Service]\nEnvironment=AUTOMATION_DATA_DIR=%s\nReadWritePaths=%s\n' "$DATA_DIR" "$DATA_DIR" >"$dropin"
    else
        rm -f -- "$dropin"
    fi
    systemctl daemon-reload
    systemctl enable --quiet "$UNIT"
}

install_wrapper() {
    local tmp
    tmp=$(mktemp)
    sed -e "s|^PREFIX=.*|PREFIX=$PREFIX|" \
        -e "s|^DATA_DIR=.*|DATA_DIR=$DATA_DIR|" \
        -e "s|^SERVICE_USER=.*|SERVICE_USER=$SERVICE_USER|" \
        "$PREFIX/deploy/bin/automation-server" >"$tmp"
    install -m 0755 "$tmp" "$WRAPPER"
    rm -f -- "$tmp"
}

server_address() { # prints "host port" as the service will see them (config.toml + defaults)
    as_service env AUTOMATION_DATA_DIR="$DATA_DIR" "$PREFIX/.venv/bin/python" -c \
        'from automation_server.settings import Settings; s = Settings(); print(s.server.host, s.server.port)'
}

start_service() {
    local host="" port="" probe probe_host i code=""
    read -r host port < <(server_address) || true
    [[ $port =~ ^[0-9]+$ ]] || die "could not read [server] settings from $DATA_DIR/config.toml"
    if [[ $host == 127.* || $host == localhost || $host == ::1 ]]; then
        warn "[server] host is $host: kiosks and admin laptops cannot connect. Set host = \"0.0.0.0\" and"
        warn "list the server's names/IPs in allowed_hosts in $DATA_DIR/config.toml, then restart."
    fi
    if ((!START && !WAS_ACTIVE)); then
        log "service enabled, not started (--no-start)"
        return 0
    fi
    ((START)) || log "starting $UNIT although --no-start was given: it was running before the update"
    log "systemd: (re)starting $UNIT"
    systemctl restart "$UNIT"
    RESTART_ON_EXIT=0
    case $host in # probe the address the service listens on
    "" | 0.0.0.0 | 127.* | localhost) probe_host=127.0.0.1 ;;
    :: | ::1) probe_host="[::1]" ;;
    *:*) probe_host="[$host]" ;;
    *) probe_host=$host ;;
    esac
    probe="http://$probe_host:$port/healthz"
    # Quiet attempts: the first ones run before uvicorn has bound the port and are expected to fail.
    for ((i = 0; i < HEALTH_TIMEOUT_S; i++)); do
        code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 "$probe") || true
        case $code in
        200)
            log "healthy: $probe"
            return 0 ;;
        400) # TrustedHostMiddleware: the server runs, but refuses the probe's Host header
            warn "$UNIT is running, but answers $probe with HTTP 400: ${probe_host//[\[\]]/} is not in"
            warn "[server] allowed_hosts in $DATA_DIR/config.toml. Add it (and every name/IP kiosks and admins"
            warn "use), then: systemctl restart $UNIT"
            return 0 ;;
        esac
        sleep 1
    done
    warn "no answer from $probe after $HEALTH_TIMEOUT_S s (last HTTP status: ${code:-none}). Last attempt:"
    curl -sS -o /dev/null --max-time 2 "$probe" || true # prints curl's own error, e.g. "Failed to connect"
    systemctl --no-pager --lines=20 status "$UNIT" || true
    die "$UNIT did not become healthy; see journalctl -u $UNIT -n 50 (re-run this installer once fixed)"
}

summary() {
    local host="" port=""
    read -r host port < <(server_address) || true
    [[ $host == 0.0.0.0 || $host == :: ]] && host=$(hostname -I 2>/dev/null | awk '{print $1}')
    cat <<EOF

automation-server is installed.
  code:     $PREFIX            data: $DATA_DIR
  service:  systemctl status $UNIT     logs: journalctl -u $UNIT -f
  address:  http://${host:-<server-ip>}:$port/

Next steps (the CLI wrapper runs as '$SERVICE_USER' on the data directory):
  1. Review $DATA_DIR/config.toml: [server] allowed_hosts (every name/IP kiosks and admins use),
     [brand], [security] admin_cidrs. Then: sudo systemctl restart $UNIT
  2. Create the first admin (prompts for a password of at least 15 characters):
       automation-server user create <name> --role admin
  3. Set the advanced-page PIN:   automation-server pin set
  4. Sign in at http://${host:-<server-ip>}:$port/admin and check Devices and Panels.
  5. Pair each wall kiosk: set it up with deploy/kiosk/install-kiosk.sh, then issue a code in
     Admin -> Panels -> "Pair a kiosk" (or: automation-server panel pair-code <slug>) and type it
     on the kiosk's /pair screen.
  6. Keep time in step on an offline network: deploy/chrony/chrony.conf.example.
  7. Copy backups off this box regularly: docs/runbooks/operations.md.
EOF
}

# ------------------------------------------------------------------------------------------ main
if needs_pack; then # fail before the slow steps when the pack cannot be found
    resolve_pack "$CALLER_PWD" "$SOURCE_DIR"
    [[ -n $PACK_DIR || -n $GIT_URL ]] ||
        die "instance pack $PACK not found (no config.toml in ${CALLER_PWD%/}/$PACK or $SOURCE_DIR/$PACK)"
fi
apt_install ca-certificates curl
ensure_user
if [[ -n $GIT_URL ]]; then
    install_code_from_git
else
    install_code_from_checkout
fi
if needs_pack && [[ -z $PACK_DIR ]]; then
    resolve_pack "$PREFIX"
    [[ -n $PACK_DIR ]] || die "instance pack $PACK not found (no config.toml in it, here or in $PREFIX)"
fi
ensure_uv
stop_for_update
sync_environment
init_data_dir
install_unit
install_wrapper
start_service
summary
