#!/usr/bin/env bash
# Wrapper for subs-audit.py: resolves the ts-sonarr container IP, reads the
# Sonarr API key from config.xml under CONFIG_ROOT and the media path from
# MEDIA_ROOT, then runs the audit. All arguments are passed through
# (e.g. --all, --verdict upgrade, --json).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# '|| true' keeps set -e from exiting silently when grep finds no match.
CONFIG_ROOT="$(grep '^CONFIG_ROOT=' "$REPO_ROOT/.env" | cut -d= -f2 || true)"
MEDIA_ROOT="$(grep '^MEDIA_ROOT=' "$REPO_ROOT/.env" | cut -d= -f2 || true)"
if [[ -z "$CONFIG_ROOT" || -z "$MEDIA_ROOT" ]]; then
    echo "error: CONFIG_ROOT or MEDIA_ROOT not found in $REPO_ROOT/.env" >&2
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

# Sonarr sees the library at /data/tvshows (services/sonarr/sonarr.yml).
SONARR_URL="http://$SONARR_IP:8989" SONARR_API_KEY="$SONARR_API_KEY" \
    MEDIA_MAP="/data/tvshows=$MEDIA_ROOT/tvshows" \
    exec python3 "$REPO_ROOT/scripts/subs-audit.py" "$@"
