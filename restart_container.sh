#!/bin/sh
# Rebuild the image and restart via docker compose.
# Usage:  ./restart_container.sh          (incremental rebuild)
#         ./restart_container.sh --no-cache (full clean rebuild)
set -e
WD="$(cd "$(dirname "$0")" && pwd)"
NO_CACHE=${1:-}

# Read CONTAINER_NAME from .env (falls back to the docker-compose default)
# Uses grep rather than sourcing the file so unquoted values with spaces don't cause errors
if [ -f "${WD}/.env" ]; then
    _cn=$(grep -E '^CONTAINER_NAME=' "${WD}/.env" | head -1 | cut -d= -f2- | tr -d '"'"'")
    CONTAINER_NAME=${_cn:-iptv-app}
else
    CONTAINER_NAME=iptv-app
fi

# COMPOSE_FILE in .env chooses the compose file. Without it, the script uses docker-compose.yml.
cd "${WD}"
if [ -f .env ] && grep -qE '^COMPOSE_FILE=.' .env; then
    unset COMPOSE_FILE
else
    COMPOSE_FILE=docker-compose.yml
    export COMPOSE_FILE
fi

# Build first: if the build fails, the running copy stays up.
# shellcheck disable=SC2086
docker compose build ${NO_CACHE}

# Stop and remove any stray container with the same name that compose can't own
docker stop "${CONTAINER_NAME}" 2>/dev/null || true
docker compose rm -f 2>/dev/null || true

docker compose up -d --force-recreate

echo "Done — container restarted via docker compose"
