#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT
if [[ ! -f $root/scripts/install-service.sh ]]; then
    echo "Missing scripts/install-service.sh" >&2
    exit 1
fi

checkout="$temp/tracker checkout"
mkdir -p "$checkout/scripts" "$checkout/custom venv/bin" "$temp/bin"
cp "$root/scripts/install-service.sh" "$checkout/scripts/"
printf 'fastapi\n' > "$checkout/requirements.txt"
export TEST_DIR="$temp"
export PATH="$temp/bin:$PATH"
cat > "$checkout/custom venv/bin/python" <<'MOCK'
#!/usr/bin/env bash
echo "$*" >> "$TEST_DIR/pip"
MOCK
cat > "$temp/bin/sudo" <<'MOCK'
#!/usr/bin/env bash
if [[ $1 == install ]]; then
    cp -- "$4" "$TEST_DIR/${5##*/}"
else
    echo "$*" >> "$TEST_DIR/systemctl"
fi
MOCK
chmod +x "$checkout/custom venv/bin/python" "$temp/bin/sudo"

TRACKER_SERVICE=custom-tracker.service TRACKER_PORT=8123 TRACKER_VENV='custom venv' \
    bash "$checkout/scripts/install-service.sh"
grep -Fx -- '-m pip install -r requirements.txt' "$temp/pip"
grep -Fx -- 'systemctl enable --now custom-tracker.service' "$temp/systemctl"
grep -F -- '--port 8123 --workers 1' "$temp/custom-tracker.service"
grep -F -- "$checkout/custom venv/bin/python" "$temp/custom-tracker.service"
(cd "$checkout" && sha256sum --check 'custom venv/.tracker-requirements')
systemd-analyze verify "$temp/custom-tracker.service"
