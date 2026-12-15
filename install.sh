#!/bin/bash
# SPDX-FileCopyrightText: 2026 UAB Kurokesu
# SPDX-License-Identifier: GPL-3.0-or-later
#
# camlab installer. Orchestrates scripts/setup/* primitives.
# Installs to /opt/camlab as boot kiosk (camlab.service).
# Partial reconfig: run individual scripts/setup/ scripts.
#
# Usage, as camlab-setup after an apt install or as ./install.sh from a clone:
#   sudo camlab-setup                                # full install
#   sudo camlab-setup --no-readonly                  # keep root fs writable (dev install)
#   sudo camlab-setup --display vc4-kms-dsi-7inch    # CM5 DSI panel (Pi 5 auto-detects)
#   camlab-setup --help                              # this message
#
# Requirements:
#   - Raspberry Pi CM5 + IO board, or a Pi 5
#   - Raspberry Pi OS Lite (trixie 64-bit)
#   - Internet connection (apt)

set -euo pipefail

# realpath: the package installs /usr/bin/camlab-setup as a symlink to this
REPO_DIR="$(dirname "$(realpath "${BASH_SOURCE[0]}")")"
LOG_FILE="/var/log/camlab-install.log"
# shellcheck disable=SC2034  # log tag read by common.sh
CAMLAB_TAG="install"

# shellcheck source=scripts/common.sh
source "$REPO_DIR/scripts/common.sh"

# Subshell keeps manifest keys out of installer variables, packages are deps.sh's
# shellcheck source=apt-packages
OS_CODENAME="$(source "$REPO_DIR/apt-packages" && printf '%s' "$OS_CODENAME")"

DO_READONLY=1
DISPLAY_OVERLAY=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --no-readonly) DO_READONLY=0; shift ;;
        --display) DISPLAY_OVERLAY="${2:?--display needs an overlay name}"; shift 2 ;;
        -h|--help) help_text; exit 0 ;;
        *) die "Unknown argument: $1" ;;
    esac
done

require_root

# Log file drops color codes and in-place progress, terminal keeps both
exec > >(tee >(sed -u 's/\x1b\[[0-9;?]*[A-Za-z]//g; s/\r$//; s/.*\r//' >> "$LOG_FILE")) 2>&1
header "camlab install started at $(date)"
log "Logging to $LOG_FILE"

# Hold off apt's background jobs so they cannot grab the dpkg lock mid-install
systemctl stop apt-daily.timer apt-daily-upgrade.timer \
    apt-daily.service apt-daily-upgrade.service 2>/dev/null || true
trap 'systemctl start apt-daily.timer apt-daily-upgrade.timer 2>/dev/null || true' EXIT

# Fresh images carry a stale trim stamp, so the timer fires minutes into first
# boot and a lying card can eat the boot files setup writes. Stop, not mask
systemctl stop fstrim.timer fstrim.service 2>/dev/null || true

header "Platform check"
MODEL="$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || true)"
case "$MODEL" in
    "Raspberry Pi"*) log "Model: $MODEL" ;;
    *) die "Raspberry Pi required (detected: ${MODEL:-unknown hardware})" ;;
esac
ARCH="$(uname -m)"
[ "$ARCH" = "aarch64" ] || die "64-bit OS required (detected: $ARCH)"
log "Architecture: $ARCH"
[ -f /etc/os-release ] || die "cannot detect OS (/etc/os-release missing)"
. /etc/os-release
log "OS: ${PRETTY_NAME:-unknown}"
[ "${VERSION_CODENAME:-}" = "$OS_CODENAME" ] \
    || die "unsupported OS: ${PRETTY_NAME:-unknown}," \
           "need Raspberry Pi OS Lite ($OS_CODENAME 64-bit)"
# Desktop image boots graphical.target and fights kiosk for tty1. Lite uses multi-user
if [ "$(systemctl get-default)" = "graphical.target" ]; then
    die "Raspberry Pi OS Desktop detected. Use the Lite image."
fi
log "Install user: $CAMLAB_USER (uid=$CAMLAB_UID)"

# Fixed app location. app-deploy.sh skips copy when run from $APP_DIR
APP_DIR="$CAMLAB_APP_DIR"
"$REPO_DIR/scripts/setup/app-deploy.sh"

# Primitives run from $APP_DIR. Kernel trim before drivers
"$APP_DIR/scripts/setup/deps.sh"
"$APP_DIR/scripts/setup/kernel.sh"
"$APP_DIR/scripts/setup/drivers.sh"
# Display before camera: config.sh picks CSI port panel does not claim
if [ -n "$DISPLAY_OVERLAY" ]; then
    "$APP_DIR/scripts/setup/display.sh" --overlay "$DISPLAY_OVERLAY"
fi
"$APP_DIR/scripts/setup/config.sh"
"$APP_DIR/scripts/setup/update.sh"
"$APP_DIR/scripts/setup/boot.sh"
"$APP_DIR/scripts/setup/splash.sh"
"$APP_DIR/scripts/setup/service.sh" --enable

header "Installing camlabctl command"
ln -sf "$APP_DIR/scripts/camlabctl.sh" /usr/local/bin/camlabctl
log "Symlinked /usr/local/bin/camlabctl -> $APP_DIR/scripts/camlabctl.sh"

if [ "$DO_READONLY" -eq 1 ]; then
    "$APP_DIR/scripts/setup/readonly.sh"
    READONLY_STAGED=1
else
    log "Skipping overlay-root (--no-readonly)"
    READONLY_STAGED=0
fi
# After overlay-root, journal moves onto the data mount it creates
"$APP_DIR/scripts/setup/journald.sh"

header "Installation complete"
cat <<EOF
camlab installed.

  User:    $CAMLAB_USER
  Service: camlab.service (enabled, auto-starts on boot)
  App:     $APP_DIR

Install log: $LOG_FILE
EOF

if [ "$READONLY_STAGED" -eq 1 ]; then
    cat <<'EOF'

Read-only root: next reboot triggers one more automatic reboot to lock it in.
EOF
fi
