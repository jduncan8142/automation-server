#!/usr/bin/env bash
# One-line install or update of automation-server from GitHub on a fresh Ubuntu, Debian or Raspberry Pi
# OS box: downloads the repository tarball for a ref and runs its deploy/install.sh.
#
#   curl -fsSL https://raw.githubusercontent.com/<owner>/<repo>/main/deploy/bootstrap.sh | sudo bash
#   ... | sudo bash -s -- --pack /path/to/site-pack     # options after -- go to deploy/install.sh
#   sudo deploy/bootstrap.sh --ref v1.2.0 --no-start     # or run a downloaded copy
#
# Run it again to update: install.sh is idempotent and remembers its paths.
#
# The default repository is public and needs no credentials. A private fork (--repo) needs a read-only
# token in GITHUB_TOKEN (or GH_TOKEN): a fine-grained personal access token with "Contents: Read-only" on
# that one repository. It is sent only to api.github.com,
# through a 0600 header file in the temporary directory (never on a command line, so `ps` does not show
# it), is removed from the environment before install.sh runs, and is never printed or stored.
#
# See docs/runbooks/install-server.md#one-line-install.
set -euo pipefail

REPO=${AS_REPO:-jduncan8142/automation-server} # owner/name on GitHub; white-label forks set their own
REF=${AS_REF:-main}                            # branch, tag or commit
API=https://api.github.com

log() { printf '\033[1m==>\033[0m %s\n' "$*"; }
die() {
    printf '\033[31merror:\033[0m %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<EOF
Usage: curl -fsSL <url-of-this-script> | sudo bash -s -- [options] [install.sh options]
       sudo bash bootstrap.sh [options] [install.sh options]

Downloads <owner>/<repo> at REF from GitHub into a temporary directory and runs its deploy/install.sh
with every other option (e.g. --pack /path/to/site-pack, --no-start; see deploy/install.sh --help).

Options:
  --repo OWNER/NAME  GitHub repository (default: \$AS_REPO or $REPO)
  --ref REF          branch, tag or commit to install (default: \$AS_REF or $REF)
  -h, --help         show this help

Environment:
  GITHUB_TOKEN or GH_TOKEN  read-only token for a private repository (fine-grained PAT, Contents: read)
EOF
}

WORK="" # temporary directory: the download, the header file and the extracted sources
cleanup() {
    if [[ -n $WORK ]]; then
        rm -rf -- "$WORK"
    fi
}

need_tools() { # install curl, ca-certificates and tar when one is missing (apt-based systems)
    local missing=()
    command -v curl >/dev/null || missing+=(curl)
    command -v tar >/dev/null || missing+=(tar)
    [[ -f /etc/ssl/certs/ca-certificates.crt ]] || missing+=(ca-certificates)
    ((${#missing[@]})) || return 0
    command -v apt-get >/dev/null || die "install ${missing[*]} first (apt-get not found)"
    log "installing apt packages: ${missing[*]}"
    # A fresh cloud VM runs unattended-upgrades at first boot: wait for the dpkg lock instead of failing.
    DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 update -qq </dev/null
    DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -y -qq \
        --no-install-recommends "${missing[@]}" </dev/null
}

download() { # URL FILE HEADER_FILE: fetch the tarball, explain the HTTP status if it is not 200
    local url=$1 file=$2 header_file=$3 code auth=()
    if [[ -n $header_file ]]; then
        auth=(-H "@$header_file")
    fi
    code=$(curl -sS -L --proto '=https' --tlsv1.2 --retry 3 --connect-timeout 20 \
        -H 'Accept: application/vnd.github+json' -H 'X-GitHub-Api-Version: 2022-11-28' \
        "${auth[@]}" -o "$file" -w '%{http_code}' "$url") ||
        die "could not download $url (network, proxy or DNS problem; curl's error is above)"
    case $code in
    200) return 0 ;;
    404)
        if [[ -n $header_file ]]; then
            die "$REPO at '$REF' was not found (HTTP 404). Check --repo and --ref, and that the token can" \
                "read this repository (fine-grained PAT: Repository access includes $REPO, Contents: Read-only)."
        fi
        die "$REPO at '$REF' was not found (HTTP 404). Check --repo and --ref. A private repository needs a" \
            "token: export GITHUB_TOKEN=<fine-grained PAT with Contents: Read-only on $REPO> and pass it" \
            "through sudo (sudo --preserve-env=GITHUB_TOKEN bash); docs/runbooks/install-server.md#one-line-install" ;;
    401) die "GitHub refused the token (HTTP 401): it is wrong, expired or revoked" ;;
    403 | 429)
        die "GitHub refused the download (HTTP $code): the token lacks access to $REPO, or the API rate limit" \
            "for anonymous requests is used up (set GITHUB_TOKEN, or wait an hour)" ;;
    *) die "downloading $url failed with HTTP ${code:-no status}" ;;
    esac
}

main() {
    local args=()
    while (($#)); do
        case $1 in
        --repo) REPO=${2:?--repo needs OWNER/NAME}; shift 2 ;;
        --ref) REF=${2:?--ref needs a branch, tag or commit}; shift 2 ;;
        -h | --help) usage; return 0 ;;
        *) args+=("$1"); shift ;;
        esac
    done
    [[ $REPO =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || die "--repo must look like OWNER/NAME, not '$REPO'"
    [[ $REF =~ ^[A-Za-z0-9._/-]+$ && $REF != -* && $REF != *..* ]] ||
        die "--ref may only contain letters, digits and ._/- (got '$REF')"
    [[ $(id -u) == 0 ]] ||
        die "run as root: curl -fsSL <url-of-this-script> | sudo bash (or: sudo bash bootstrap.sh ...)"

    # Read the token once, then drop it from the environment: curl, tar and install.sh never see it.
    local token=${GITHUB_TOKEN:-${GH_TOKEN:-}}
    unset GITHUB_TOKEN GH_TOKEN
    [[ $token != *[[:space:]]* ]] || die "GITHUB_TOKEN/GH_TOKEN contains whitespace; paste the token alone"

    need_tools

    trap cleanup EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    WORK=$(mktemp -d)

    local header_file=""
    if [[ -n $token ]]; then
        header_file=$WORK/auth.header
        (umask 077 && printf 'Authorization: Bearer %s\n' "$token" >"$header_file") # printf: a builtin
    fi
    token=""

    log "downloading $REPO at $REF from GitHub${header_file:+ (with a token)}"
    download "$API/repos/$REPO/tarball/$REF" "$WORK/source.tar.gz" "$header_file"
    if [[ -n $header_file ]]; then
        rm -f -- "$header_file"
    fi

    local src=$WORK/source
    mkdir -m 0700 -- "$src"
    tar -xzf "$WORK/source.tar.gz" -C "$src" --strip-components=1 --no-same-owner ||
        die "the download from $REPO at $REF is not a valid tarball"
    rm -f -- "$WORK/source.tar.gz"
    local required
    for required in pyproject.toml uv.lock deploy/install.sh; do
        [[ -f $src/$required ]] || die "$REPO at $REF has no $required: is it an automation-server repository?"
    done

    # install.sh copies the code to its prefix (/opt/automation-server), so the temporary directory can go
    # afterwards. stdin is /dev/null: with `curl ... | sudo bash`, stdin is the rest of this script.
    log "running deploy/install.sh${args[*]:+ ${args[*]}}"
    bash "$src/deploy/install.sh" "${args[@]}" </dev/null
}

# Everything runs from main, so a download cut short by the network never runs half a script.
main "$@"
