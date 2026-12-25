#!/usr/bin/env bash
set -euo pipefail

fail() {
    echo "$*" >&2
    exit 1
}

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
repo=$(pwd -P)
venv=${TRACKER_VENV:-venv}
[[ $venv = /* ]] || venv="$repo/$venv"
service=${TRACKER_SERVICE:-aircraft-tracker.service}
port=${TRACKER_PORT:-8000}

[[ $EUID != 0 ]] || fail "Run as the non-root account that owns the tracker checkout, not with sudo."
[[ $service =~ ^[a-zA-Z0-9_.-]+\.service$ ]] || fail "Invalid TRACKER_SERVICE: $service"
[[ $port =~ ^[0-9]{1,5}$ ]] && (( 10#$port >= 1024 && 10#$port <= 65535 )) ||
    fail "TRACKER_PORT must be between 1024 and 65535."
[[ -w $repo ]] || fail "The service account needs write access to $repo for SQLite."
for path in "$repo" "$venv"; do
    [[ $path != *[[:cntrl:]]* ]] || fail "Tracker paths cannot contain control characters."
done

if [[ ! -x $venv/bin/python ]]; then
    python3 -m venv "$venv"
fi
"$venv/bin/python" -m pip install -r requirements.txt
sha256sum requirements.txt > "$venv/.tracker-requirements"

unit_escape() {
    local value=${1//\\/\\\\}
    value=${value//\"/\\\"}
    printf '%s' "${value//%/%%}"
}

unit=$(mktemp)
trap 'rm -f -- "$unit"' EXIT
cat > "$unit" <<EOF
[Unit]
Description=Local Aircraft Tracker API
After=network.target

[Service]
Type=exec
User=$(id -un)
WorkingDirectory=$(unit_escape "$repo")
ExecStart=:"$(unit_escape "$venv/bin/python")" -m uvicorn main:app --host 0.0.0.0 --port $((10#$port)) --workers 1
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo install -m 0644 "$unit" "/etc/systemd/system/$service"
sudo systemctl daemon-reload
sudo systemctl enable --now "$service"
