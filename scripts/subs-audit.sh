#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

CONFIG_ROOT="$(grep '^CONFIG_ROOT=' "$REPO_ROOT/.env" | cut -d= -f2 || true)"
if [[ -z "$CONFIG_ROOT" ]]; then
    echo "error: CONFIG_ROOT not found in $REPO_ROOT/.env" >&2
    exit 1
fi

if ! command -v mkvmerge >/dev/null; then
    echo "error: mkvmerge not found — install it with: sudo apt install mkvtoolnix" >&2
    exit 1
fi

SONARR_IP="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' ts-sonarr 2>/dev/null || true)"
if [[ -z "$SONARR_IP" ]]; then
    echo "error: could not resolve ts-sonarr container IP — is the stack running?" >&2
    exit 1
fi

SONARR_API_KEY="$(sed -n 's:.*<ApiKey>\(.*\)</ApiKey>.*:\1:p' "$CONFIG_ROOT/Sonarr/Config/config.xml" 2>/dev/null || true)"
if [[ -z "$SONARR_API_KEY" ]]; then
    echo "error: could not read ApiKey from $CONFIG_ROOT/Sonarr/Config/config.xml" >&2
    exit 1
fi

SONARR_MOUNTS="$(docker inspect -f '{{range .Mounts}}{{printf "%s=%s\n" .Destination .Source}}{{end}}' sonarr 2>/dev/null || true)"
if [[ -z "$SONARR_MOUNTS" ]]; then
    echo "error: could not read the mounts of the sonarr container — is the stack running?" >&2
    exit 1
fi

SONARR_URL="http://$SONARR_IP:8989" SONARR_API_KEY="$SONARR_API_KEY" SONARR_MOUNTS="$SONARR_MOUNTS" \
    exec python3 "$REPO_ROOT/scripts/subs-audit.py" "$@"
