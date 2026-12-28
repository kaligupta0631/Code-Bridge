#!/usr/bin/env bash
# Back up all accounts, projects and jobs:  ./backup.sh [folder]      keeps the last 7. Run it from cron as root.
# Restore: docker compose down, unpack the archive over the empty data folder, docker compose up -d.
set -euo pipefail
cd "$(dirname "$0")"
data=$(grep -E '^CODEBRIDGE_DATA=' .env | cut -d= -f2-)
to=${1:-/var/backups/codebridge}
install -d -m 700 "$to"
file="$to/codebridge-$(date +%Y%m%d-%H%M%S).tar.gz"
# paused, not stopped: nothing is written while the archive is made, and running jobs go on afterwards
trap 'docker compose unpause web worker >/dev/null' EXIT
docker compose pause web worker >/dev/null
(umask 077; tar -C "$data" -czf "$file" .)
ls -1t "$to"/codebridge-*.tar.gz | tail -n +8 | xargs -r rm --
echo "$file"
