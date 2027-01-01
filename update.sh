#!/bin/sh
# Pull latest code from origin and rebuild/restart the container.
# Your settings in .env, data/, logos/ and library/ stay.
# Usage:  ./update.sh            (incremental rebuild after pull)
#         ./update.sh --no-cache (full clean rebuild after pull)
#         ./update.sh --beta     (also gets a version that isn't official yet, when there is one)
set -e
WD="$(cd "$(dirname "$0")" && pwd)"

echo "Pulling latest code..."
git -C "${WD}" pull --ff-only origin
if [ "${1:-}" = --beta ]; then
  git -C "${WD}" pull --ff-only origin beta
  shift
fi

echo "Rebuilding and restarting container..."
sh "${WD}/restart_container.sh" "${1:-}"

echo "This is version $(cat "${WD}/VERSION")."
