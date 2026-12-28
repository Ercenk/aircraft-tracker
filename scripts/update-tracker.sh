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
health_url=${TRACKER_HEALTH_URL:-http://127.0.0.1:$port/health}
# Two minutes by default: the first start after an upgrade can run a database migration.
health_attempts=${TRACKER_HEALTH_ATTEMPTS:-60}
stamp="$venv/.tracker-requirements"

[[ $EUID != 0 ]] || fail "Run as the checkout owner, not with sudo."
[[ $service =~ ^[a-zA-Z0-9_.-]+\.service$ ]] || fail "Invalid TRACKER_SERVICE: $service"
[[ $health_attempts =~ ^[1-9][0-9]{0,3}$ ]] || fail "TRACKER_HEALTH_ATTEMPTS must be a positive integer."
[[ -x $venv/bin/python ]] || fail "Virtualenv not found at $venv; install the service or set TRACKER_VENV."
changes=$(git status --porcelain --untracked-files=all)
[[ -z $changes ]] || fail "Checkout is dirty; commit or set aside local changes before updating."
git symbolic-ref --quiet HEAD >/dev/null || fail "Check out a branch before updating."
git rev-parse --verify '@{upstream}' >/dev/null 2>&1 || fail "The branch has no configured upstream."
git fetch
target=$(git rev-parse --verify '@{upstream}')
git merge-base --is-ancestor HEAD "$target" ||
    fail "The branch cannot fast-forward to its upstream; reconcile local commits before updating."
git merge --ff-only "$target"

if [[ ! -f $stamp ]] || ! sha256sum --check --status "$stamp"; then
    "$venv/bin/python" -m pip install -r requirements.txt ||
        fail "Python dependency installation failed; the tracker was not restarted."
    sha256sum requirements.txt > "$stamp"
fi

sudo systemctl restart "$service"
for (( attempt = 1; attempt <= health_attempts; attempt++ )); do
    if curl --fail --silent --max-time 2 --output /dev/null -- "$health_url"; then
        systemctl is-active --quiet "$service" ||
            fail "The API responded at $health_url, but $service is not active; check journalctl -u $service."
        echo "Tracker API is responding at $health_url"
        exit 0
    fi
    if (( attempt < health_attempts )); then
        sleep 2
    fi
done
fail "Tracker API did not respond at $health_url after $health_attempts attempts; check journalctl -u $service."
