#!/usr/bin/env bash
set -euo pipefail

env_file="${HERMES_HOME:-$HOME/.hermes}/.env"
lock_file="${env_file}.lock"

mkdir -p "$(dirname "$env_file")"
touch "$env_file"
chmod 0600 "$env_file"

if [[ -t 0 ]]; then
    IFS= read -r -s -p "MAX bot token: " token
    printf '\n'
else
    IFS= read -r token
fi

if (( ${#token} < 20 )); then
    printf 'Token is too short\n' >&2
    exit 1
fi

umask 077
exec 9>"$lock_file"
flock 9

temp_file="$(mktemp "${env_file}.max.XXXXXX")"
trap 'rm -f "$temp_file"' EXIT

awk '!/^MAX_(BOT_TOKEN|TRANSPORT|REQUIRE_MENTION|BACKLOG_MODE|ALLOW_ALL_USERS)=/' \
    "$env_file" > "$temp_file"

printf '\n# MAX messenger platform plugin\n' >> "$temp_file"
printf 'MAX_BOT_TOKEN=%s\n' "$token" >> "$temp_file"
printf 'MAX_TRANSPORT=polling\n' >> "$temp_file"
printf 'MAX_REQUIRE_MENTION=true\n' >> "$temp_file"
printf 'MAX_BACKLOG_MODE=process\n' >> "$temp_file"
printf 'MAX_ALLOW_ALL_USERS=false\n' >> "$temp_file"

chmod 0600 "$temp_file"
mv "$temp_file" "$env_file"
trap - EXIT
printf 'token-configured\n'
