#!/usr/bin/env bash
# Build a ready-to-flash wall-panel image: Raspberry Pi OS Lite (Trixie, arm64) plus labwc, Chromium and
# this repository's kiosk installer. For a Raspberry Pi 5 with a Touch Display 2 on a PoE HAT.
#
#   sudo deploy/kiosk/image/build-image.sh [--ssh-key FILE.pub] [--server URL] [--hostname NAME]
#        [--timezone ZONE] [--admin NAME] [--base FILE.img.xz] [--out FILE.img.xz] [--work DIR]
#
# Needs a Linux host with about 12 GB free, loop devices and: curl xz-utils parted e2fsprogs mtools rsync
# python3, and on x86 qemu-user-static with binfmt_misc. The network is only used during the build: the panel
# needs no internet at first boot. The card's settings are in panel.txt on its bootfs partition.
set -euo pipefail

BASE_URL=https://downloads.raspberrypi.com/raspios_lite_arm64/images/raspios_lite_arm64-2026-12-24/2026-12-24-raspios-trixie-arm64-lite.img.xz
BASE_SHA256=32c714792587ada27dc9fb56fce9fe6f5232705d2321635ee6866078427e8e34
GROW=2500M # room for the packages; the first boot grows the filesystem to fill the card

HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
SSH_KEY="" SERVER="" NAME="" ZONE="" ADMIN=admin BASE="" OUT=wall-panel.img.xz WORK=""

die() { printf 'error: %s\n' "$*" >&2; exit 1; }
log() { printf '==> %s\n' "$*"; }
while (($#)); do
    case $1 in
    --ssh-key) SSH_KEY=$(realpath -- "${2:?}"); shift 2 ;;
    --server) SERVER=${2:?}; shift 2 ;;
    --hostname) NAME=${2:?}; shift 2 ;;
    --timezone) ZONE=${2:?}; shift 2 ;;
    --admin) ADMIN=${2:?}; shift 2 ;;
    --base) BASE=$(realpath -- "${2:?}"); shift 2 ;;
    --out) OUT=${2:?}; shift 2 ;;
    --work) WORK=${2:?}; shift 2 ;;
    -h | --help) sed -n '2,11s/^# \{0,1\}//p' "$0"; exit 0 ;;
    *) die "unknown option: $1" ;;
    esac
done
[[ $EUID -eq 0 ]] || die "run as root"
[[ $ADMIN =~ ^[a-z][a-z0-9-]*$ && $ADMIN != kiosk ]] || die "--admin must be a user name other than kiosk"
for tool in curl xz parted resize2fs mcopy rsync python3; do command -v "$tool" >/dev/null || die "missing tool: $tool"; done
if [[ -n $SSH_KEY ]]; then
    command -v ssh-keygen >/dev/null || die "missing tool: ssh-keygen"
    grep -q 'PRIVATE KEY' "$SSH_KEY" && die "--ssh-key must be the public key (.pub)"
    ssh-keygen -l -f "$SSH_KEY" >/dev/null || die "--ssh-key is not a public key: $SSH_KEY"
fi
OUT=$(realpath -m -- "$OUT")
[[ -n $WORK ]] || WORK=$(mktemp -d)
mkdir -p -- "$WORK/root"
IMG=$WORK/panel.img ROOT=$WORK/root

cleanup() {
    local m
    for m in dev/pts dev proc sys run boot/firmware; do
        if mountpoint -q "$ROOT/$m"; then umount -l "$ROOT/$m"; fi
    done
    if mountpoint -q "$ROOT"; then umount "$ROOT"; fi
}
trap cleanup EXIT

# ---------------------------------------------------------------------------------------- base image
if [[ -z $BASE ]]; then
    BASE=$WORK/base.img.xz
    log "downloading ${BASE_URL##*/}"
    curl -fL --retry 3 -o "$BASE" "$BASE_URL"
fi
echo "$BASE_SHA256  $BASE" | sha256sum -c --quiet || die "checksum mismatch: $BASE"
log "unpacking"
xz -dc -T0 -- "$BASE" >"$IMG"
truncate -s "+$GROW" "$IMG"
parted -s "$IMG" resizepart 2 100%
part() { parted -sm "$IMG" unit B print | awk -F: -v n="$1" -v f="$2" '$1 == n { sub("B", "", $f); print $f }'; }
BOOT="$IMG@@$(part 1 2)"
export MTOOLS_SKIP_CHECK=1
loop=$(losetup -f --show -o "$(part 2 2)" --sizelimit "$(part 2 4)" "$IMG")
e2fsck -fp "$loop" >/dev/null || (($? <= 1)) || die "e2fsck failed"
resize2fs "$loop" >/dev/null 2>&1
mount "$loop" "$ROOT"
losetup -d "$loop" # detaches when unmounted

# ---------------------------------------------------------------------------------------- packages
log "installing packages"
machine_id=$(cat "$ROOT/etc/machine-id")
mkdir -p "$WORK/bootfs"
mount --bind "$WORK/bootfs" "$ROOT/boot/firmware" # the real one is edited with mtools: no vfat module needed
mount -t proc proc "$ROOT/proc"
mount -t sysfs -o ro sysfs "$ROOT/sys"
mount --rbind /dev "$ROOT/dev"
mount --make-rslave "$ROOT/dev"
mount -t tmpfs tmpfs "$ROOT/run"
resolv=$(readlink "$ROOT/etc/resolv.conf" || true)
[[ -n $resolv ]] || cp -a "$ROOT/etc/resolv.conf" "$WORK/resolv.orig" 2>/dev/null || true
rm -f "$ROOT/etc/resolv.conf"
cp -L /etc/resolv.conf "$ROOT/etc/resolv.conf"
printf '#!/bin/sh\nexit 101\n' >"$ROOT/usr/sbin/policy-rc.d" # start no service in the chroot
chmod 0755 "$ROOT/usr/sbin/policy-rc.d"
in_root() { chroot "$ROOT" /usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/root LC_ALL=C.UTF-8 DEBIAN_FRONTEND=noninteractive "$@"; }
# The kernel and its initramfs stay as shipped: an initramfs built here would be made for the build host.
in_root dpkg-divert --quiet --local --rename --add /usr/sbin/update-initramfs
ln -s /bin/true "$ROOT/usr/sbin/update-initramfs"
mapfile -t held < <(in_root dpkg-query -W -f='${Package}\n' 'linux-image-*' 'raspi-firmware' 'initramfs-tools*' 2>/dev/null)
in_root apt-mark hold "${held[@]}" >/dev/null
in_root apt-get update -qq
in_root apt-get -y -qq upgrade
in_root apt-get install -y -qq --no-install-recommends labwc chromium curl wlr-randr wlopm swayidle swaybg \
    librsvg2-bin fonts-dejavu-core fonts-liberation chrony dbus-user-session libgles2 libegl1 libgl1-mesa-dri
in_root apt-mark unhold "${held[@]}" >/dev/null
rm "$ROOT/usr/sbin/update-initramfs"
in_root dpkg-divert --quiet --local --rename --remove /usr/sbin/update-initramfs
in_root apt-get clean
rm -rf "$ROOT"/var/lib/apt/lists/*

# ---------------------------------------------------------------------------------------- accounts
log "configuring"
printf '%s\n' "$ADMIN" >"$ROOT/etc/panel-admin-user"
in_root userdel -r pi 2>/dev/null || true
in_root useradd -m -u 1000 -s /bin/bash -G adm,sudo,video,render,input,netdev "$ADMIN"
in_root useradd -m -s /usr/sbin/nologin -G video,render kiosk
printf '%s ALL=(ALL) NOPASSWD: ALL\n' "$ADMIN" >"$ROOT/etc/sudoers.d/020_$ADMIN" # key-only account without a password
chmod 0440 "$ROOT/etc/sudoers.d/020_$ADMIN"
if [[ -n $SSH_KEY ]]; then
    install -d -m 0700 -o 1000 -g 1000 "$ROOT/home/$ADMIN/.ssh"
    install -m 0600 -o 1000 -g 1000 "$SSH_KEY" "$ROOT/home/$ADMIN/.ssh/authorized_keys"
fi
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\nAllowUsers %s\n' "$ADMIN" \
    >"$ROOT/etc/ssh/sshd_config.d/10-panel.conf"

# ---------------------------------------------------------------------------------------- kiosk
kiosk_uid=$(in_root id -u kiosk)
share=$ROOT/usr/local/share/panel-kiosk
install -d "$share"
install -m 0755 "$HERE/../install-kiosk.sh" "$HERE/../panel-kiosk.sh" "$share/"
install -m 0644 "$HERE/../labwc-autostart" "$HERE/../kiosk.conf.example" "$share/"
install -m 0755 "$HERE/files/panel-setup" "$ROOT/usr/local/sbin/panel-setup"
install -m 0755 "$HERE/files/panel-status" "$ROOT/usr/local/bin/panel-status"
install -m 0644 "$HERE/files/panel-setup.service" "$HERE/files/panel-session.service" "$ROOT/etc/systemd/system/"
install -d -o "$kiosk_uid" -g "$kiosk_uid" "$ROOT/home/kiosk/.config" "$ROOT/home/kiosk/.config/labwc"
install -m 0644 -o "$kiosk_uid" -g "$kiosk_uid" "$HERE/files/rc.xml" "$ROOT/home/kiosk/.config/labwc/rc.xml"
printf '/usr/local/bin/panel-status &\n' >"$ROOT/home/kiosk/.config/labwc/autostart"
chown "$kiosk_uid:$kiosk_uid" "$ROOT/home/kiosk/.config/labwc/autostart"

# An invisible pointer: a touch panel would otherwise show an arrow in the middle of the screen.
python3 -I - "$ROOT/usr/share/icons/panel-blank" <<'PY'
import pathlib, struct, sys

theme = pathlib.Path(sys.argv[1])
(theme / "cursors").mkdir(parents=True)
(theme / "index.theme").write_text("[Icon Theme]\nName=panel-blank\n")
image = struct.pack("<9I", 36, 0xFFFD0002, 24, 1, 1, 1, 0, 0, 0) + b"\0\0\0\0"
(theme / "cursors/default").write_bytes(b"Xcur" + struct.pack("<3I", 16, 0x10000, 1) + struct.pack("<3I", 0xFFFD0002, 24, 28) + image)
for name in "left_ptr pointer hand1 hand2 text xterm grab grabbing wait progress watch not-allowed move".split():
    (theme / "cursors" / name).symlink_to("default")
PY

# ---------------------------------------------------------------------------------------- system
touch "$ROOT/etc/cloud/cloud-init.disabled" # panel.txt replaces cloud-init; it would also create a "pi" user
in_root systemctl disable --quiet userconfig.service
in_root systemctl mask --quiet userconfig.service getty@tty1.service
in_root systemctl enable --quiet ssh.service panel-setup.service panel-session.service
in_root systemctl set-default --quiet graphical.target
install -d "$ROOT/etc/systemd/logind.conf.d" "$ROOT/etc/systemd/journald.conf.d"
printf '[Login]\nNAutoVTs=0\nReserveVT=0\nHandlePowerKey=ignore\n' >"$ROOT/etc/systemd/logind.conf.d/panel.conf"
printf '[Journal]\nStorage=persistent\nSystemMaxUse=64M\n' >"$ROOT/etc/systemd/journald.conf.d/panel.conf"

settings=$WORK/panel.txt
cp "$HERE/files/panel.txt" "$settings"
[[ -z $SERVER ]] || sed -i "s|^SERVER=.*|SERVER=$SERVER|" "$settings"
[[ -z $NAME ]] || sed -i "s|^HOSTNAME=.*|HOSTNAME=$NAME|" "$settings"
[[ -z $ZONE ]] || sed -i "s|^TIMEZONE=.*|TIMEZONE=$ZONE|" "$settings"
name=$(sed -n 's/^HOSTNAME=//p' "$settings")
printf '%s\n' "$name" >"$ROOT/etc/hostname"
sed -i '/^127\.0\.1\.1[[:space:]]/d' "$ROOT/etc/hosts"
printf '127.0.1.1\t%s\n' "$name" >>"$ROOT/etc/hosts"
mcopy -i "$BOOT" "$settings" ::panel.txt
mcopy -i "$BOOT" ::config.txt "$WORK/config.txt"
cat >>"$WORK/config.txt" <<'EOF'

# Wall panel. The Touch Display 2 is found by display_auto_detect above.
[pi5]
# A PoE HAT feeds the 5 V pins and cannot tell the Pi that it supplies 5 A.
usb_max_current_enable=1
[all]
EOF
mcopy -o -i "$BOOT" "$WORK/config.txt" ::config.txt
mcopy -i "$BOOT" ::cmdline.txt "$WORK/cmdline.txt"
sed -i '1s/$/ consoleblank=0/' "$WORK/cmdline.txt"
mcopy -o -i "$BOOT" "$WORK/cmdline.txt" ::cmdline.txt

# ---------------------------------------------------------------------------------------- finish
rm -f "$ROOT/usr/sbin/policy-rc.d" "$ROOT/etc/resolv.conf" "$ROOT"/etc/ssh/ssh_host_*
if [[ -n $resolv ]]; then ln -s "$resolv" "$ROOT/etc/resolv.conf"; elif [[ -e $WORK/resolv.orig ]]; then cp -a "$WORK/resolv.orig" "$ROOT/etc/resolv.conf"; fi
printf '%s' "${machine_id:+$machine_id$'\n'}" >"$ROOT/etc/machine-id" # as shipped: each card gets its own
fstrim "$ROOT" || true
cleanup
trap - EXIT
log "compressing"
xz -T0 -6 -c "$IMG" >"$OUT"
(cd "$(dirname "$OUT")" && sha256sum "$(basename "$OUT")" >"$(basename "$OUT").sha256")
log "done: $OUT"
