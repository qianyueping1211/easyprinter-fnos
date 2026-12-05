#!/bin/bash
set -euo pipefail

app_dir=$(cd -- "$(dirname -- "$0")" && pwd)
data_dir=/var/apps/easyprinter/shares/easyprinter/data
settings="$data_dir/onlyoffice.env"
project=easyprinter
compose_file="$app_dir/docker-compose.yaml"

case "$1" in
    start)
        if [ ! -f "$settings" ]; then
            umask 077
            pending=$(mktemp "$data_dir/.onlyoffice-env.XXXXXX")
            trap 'rm -f -- "$pending"' EXIT
            token=$(python3 -c 'import secrets; print(secrets.token_urlsafe(36))')
            printf 'ONLYOFFICE_PORT=16380\nONLYOFFICE_JWT_SECRET=%s\n' "$token" > "$pending"
            ln -- "$pending" "$settings" 2>/dev/null || test -f "$settings"
        fi
        port=$(sed -n 's/^ONLYOFFICE_PORT=//p' "$settings")
        if ! [[ "$port" =~ ^[0-9]{1,5}$ ]] || (( 10#$port < 1 || 10#$port > 65535 )); then
            echo "Invalid ONLYOFFICE_PORT in $settings" >&2
            exit 1
        fi
        if [ "$(curl -fsS --max-time 2 "http://127.0.0.1:$port/healthcheck" 2>/dev/null || true)" = true ]; then
            exit 0
        fi
        if ! grep -qE '^ONLYOFFICE_JWT_SECRET=[^[:space:]]+' "$settings"; then
            echo "Missing ONLYOFFICE_JWT_SECRET in $settings" >&2
            exit 1
        fi
        docker compose -p "$project" --env-file "$settings" -f "$compose_file" --profile managed-onlyoffice up -d --no-deps onlyoffice
        ;;
    stop)
        if [ -f "$settings" ]; then
            docker compose -p "$project" --env-file "$settings" -f "$compose_file" --profile managed-onlyoffice stop -t 25 onlyoffice
        fi
        ;;
    *)
        exit 2
        ;;
esac
