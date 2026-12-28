#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT
git init -q --bare "$temp/remote.git"
git init -q -b main "$temp/source"
cd "$temp/source"
git config user.email tracker-test@example.invalid
git config user.name "Tracker test"
git remote add origin "$temp/remote.git"
printf 'fastapi\n' > requirements.txt
printf 'venv/\n' > .gitignore
git add .
git commit -qm initial
git push -qu origin main
git clone -qb main "$temp/remote.git" "$temp/checkout"

mkdir -p "$temp/bin" "$temp/checkout/scripts" "$temp/checkout/venv/bin"
if [[ ! -f $root/scripts/update-tracker.sh ]]; then
    echo "Missing scripts/update-tracker.sh" >&2
    exit 1
fi
cp "$root/scripts/update-tracker.sh" "$temp/checkout/scripts/"
printf 'scripts/\n' >> "$temp/checkout/.git/info/exclude"
export TEST_LOG="$temp/calls"
export PATH="$temp/bin:$PATH"
cat > "$temp/checkout/venv/bin/python" <<'MOCK'
#!/usr/bin/env bash
echo "pip $*" >> "$TEST_LOG"
[[ ${PIP_FAIL:-0} == 0 ]]
MOCK
cat > "$temp/bin/sudo" <<'MOCK'
#!/usr/bin/env bash
echo "$*" >> "$TEST_LOG"
[[ "$*" == 'systemctl restart aircraft-tracker.service' ]]
MOCK
cat > "$temp/bin/curl" <<'MOCK'
#!/usr/bin/env bash
echo "health" >> "$TEST_LOG"
[[ ${HEALTH_FAIL:-0} == 0 ]]
MOCK
cat > "$temp/bin/systemctl" <<'MOCK'
#!/usr/bin/env bash
echo "$*" >> "$TEST_LOG"
[[ "$*" == 'is-active --quiet aircraft-tracker.service' && ${SERVICE_NOT_ACTIVE:-0} == 0 ]]
MOCK
printf '#!/usr/bin/env bash\nexit 0\n' > "$temp/bin/sleep"
chmod +x "$temp/checkout/venv/bin/python" "$temp/bin/"*

run_update() {
    bash "$temp/checkout/scripts/update-tracker.sh" > "$temp/output" 2>&1
}

expect_failure() {
    if run_update; then
        echo "Expected the updater to fail: $1" >&2
        exit 1
    fi
    grep -q -- "$1" "$temp/output"
}

assert_no_call() {
    if grep -q -- "$1" "$TEST_LOG"; then
        echo "Unexpected call: $1" >&2
        exit 1
    fi
}

touch "$temp/checkout/local-change"
expect_failure dirty
[[ ! -e $TEST_LOG ]]
rm -- "$temp/checkout/local-change"

run_update
grep -q '^pip -m pip install -r requirements.txt$' "$TEST_LOG"
grep -q '^systemctl restart aircraft-tracker.service$' "$TEST_LOG"
grep -q '^health$' "$TEST_LOG"
: > "$TEST_LOG"
run_update
assert_no_call '^pip '

printf 'uvicorn\n' >> requirements.txt
git commit -qam dependencies
git push -q
: > "$TEST_LOG"
PIP_FAIL=1 expect_failure 'dependency installation failed'
assert_no_call '^systemctl '
: > "$TEST_LOG"
run_update
grep -q '^pip ' "$TEST_LOG"
grep -q '^systemctl ' "$TEST_LOG"
[[ $(git -C "$temp/checkout" rev-parse HEAD) == "$(git rev-parse HEAD)" ]]

: > "$TEST_LOG"
HEALTH_FAIL=1 expect_failure 'API did not respond'
# The first start after an upgrade may run a database migration, so the default wait is long.
[[ $(grep -c '^health$' "$TEST_LOG") -eq 60 ]]
: > "$TEST_LOG"
TRACKER_HEALTH_ATTEMPTS=3 HEALTH_FAIL=1 expect_failure 'API did not respond'
[[ $(grep -c '^health$' "$TEST_LOG") -eq 3 ]]
: > "$TEST_LOG"
TRACKER_HEALTH_ATTEMPTS=0 expect_failure 'TRACKER_HEALTH_ATTEMPTS'

: > "$TEST_LOG"
SERVICE_NOT_ACTIVE=1 expect_failure 'not active'
grep -q '^health$' "$TEST_LOG"

git -C "$temp/checkout" -c user.name=test -c user.email=test@example.invalid commit --allow-empty -qm local
git commit --allow-empty -qm remote
git push -q
: > "$TEST_LOG"
expect_failure 'cannot fast-forward'
[[ ! -s $TEST_LOG ]]
