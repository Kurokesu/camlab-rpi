#!/bin/bash
# SPDX-FileCopyrightText: 2026 UAB Kurokesu
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Keep the journal across reboots, capped. Raspberry Pi OS keeps it in RAM, so
# a failed boot leaves nothing to read. On readonly.sh's data mount it outlives
# a read-only root, else it stays on the root filesystem.
# Safe to re-run. Requires sudo.
#
# Usage: sudo scripts/setup/journald.sh

set -euo pipefail

# shellcheck disable=SC2034  # log tag read by common.sh
CAMLAB_TAG="journald"

# shellcheck source=../common.sh
source "$(dirname "${BASH_SOURCE[0]}")/../common.sh"

for arg in "$@"; do
    case "$arg" in
        -h|--help) help_text; exit 0 ;;
        *) die "Unknown argument: $arg" ;;
    esac
done

require_root
REPO_DIR="$(resolve_repo_dir)"

DATA_MNT="/var/lib/camlab"
JOURNAL_DIR="$DATA_MNT/journal"
UNIT="var-log-journal.mount"
DROPIN_DIR="/etc/systemd/journald.conf.d"
# Sorts after Raspberry Pi OS 40-rpi-volatile-storage.conf, so Storage here wins
DROPIN="$DROPIN_DIR/camlab.conf"

header "Configuring journald"

if mountpoint -q "$DATA_MNT"; then
    install -d -m 2755 -g systemd-journal "$JOURNAL_DIR"
    install -m 0644 "$REPO_DIR/deploy/$UNIT" "/etc/systemd/system/$UNIT"
    systemctl daemon-reload
    # An update boot runs this, and a journal left in RAM must not fail the update
    if systemctl enable --now "$UNIT" >/dev/null; then
        log "Journal on $JOURNAL_DIR"
    else
        warn "Could not mount $JOURNAL_DIR, journal stays on root filesystem this boot"
    fi
    # App state shares the 32MB image, so the journal leaves room for it
    CAPS=$'SystemMaxUse=12M\nSystemKeepFree=6M\nSystemMaxFileSize=2M'
else
    log "No data mount, journal on root filesystem"
    CAPS="SystemMaxUse=200M"
fi

install -d -m 0755 "$DROPIN_DIR"
cat > "$DROPIN" <<EOF
# camlab: persistent, bounded journal (managed)
[Journal]
Storage=persistent
$CAPS
RuntimeMaxUse=64M
MaxRetentionSec=2week
EOF
log "Wrote $DROPIN"

# Default ACL for adm, before journald creates files that inherit it
systemd-tmpfiles --create --prefix /var/log/journal
systemctl restart systemd-journald
# Moves this boot's RAM journal to disk. Later boots flush on their own
journalctl --flush
log "Done."
