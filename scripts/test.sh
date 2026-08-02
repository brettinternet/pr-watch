#!/usr/bin/env bash
set -euo pipefail

unset PUSHOVER_TOKEN PUSHOVER_USER_KEY
unset \
  PR_WATCH_REPOSITORY \
  PR_WATCH_ORGANIZATION \
  PR_WATCH_USER \
  PR_WATCH_INSTRUCTIONS \
  PR_WATCH_HOOK \
  PR_WATCH_PROVIDER \
  PR_WATCH_TARGET \
  PR_WATCH_STATE_DIR \
  PR_WATCH_LIMIT \
  PR_WATCH_WATCH \
  PR_WATCH_INTERVAL \
  PR_WATCH_REVIEW_TIMEOUT \
  PR_WATCH_REVIEW_JITTER \
  PR_WATCH_PR_URL

root=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d)
trap 'trash "$tmp"' EXIT
mkdir -p "$tmp/bin"

gc_log="$tmp/gc.log"
hook_log="$tmp/hook.log"

cat >"$tmp/bin/gh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
if [[ $1 == search && $2 == prs ]]; then
  if [[ ${FAKE_SEARCH_FAILURE:-0} == 1 ]]; then
    exit 42
  fi
  printf '%s\n' \
    'https://github.com/acme/widgets/pull/1' \
    'https://github.com/acme/widgets/pull/2'
  exit 0
fi
if [[ $1 == pr && $2 == view ]]; then
  case $3 in
    */1) printf 'head-one-%s\n' "${FAKE_HEAD_SUFFIX:-v1}" ;;
    */2) printf 'head-two-%s\n' "${FAKE_HEAD_SUFFIX:-v1}" ;;
  esac
  exit 0
fi
printf 'Unexpected gh invocation: %s\n' "$*" >&2
exit 1
EOF
chmod +x "$tmp/bin/gh"

cat >"$tmp/bin/gc" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >>"$GC_LOG"
EOF
chmod +x "$tmp/bin/gc"

cat >"$tmp/bin/sleep" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$1" >>"$SLEEP_LOG"
EOF
chmod +x "$tmp/bin/sleep"

cat >"$tmp/bin/curl" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >>"$CURL_LOG"
cat >>"$CURL_LOG"
EOF
chmod +x "$tmp/bin/curl"

cat >"$tmp/hook" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf '%s|%s\n' "$PR_WATCH_EVENT" "$PR_WATCH_PR_URL" >>"$HOOK_LOG"
EOF
chmod +x "$tmp/hook"

PATH="$tmp/bin:$PATH" \
GC_CITY="$root" \
GC_LOG="$gc_log" \
HOOK_LOG="$hook_log" \
"$root/scripts/watch-prs.sh" \
  --repo acme/widgets \
  --state-dir "$tmp/state" \
  --instructions 'Prioritize authorization changes.' \
  --hook "$tmp/hook"

PATH="$tmp/bin:$PATH" \
GC_CITY="$root" \
GC_LOG="$gc_log" \
HOOK_LOG="$hook_log" \
"$root/scripts/watch-prs.sh" \
  --repo acme/widgets \
  --state-dir "$tmp/state" \
  --instructions 'Prioritize authorization changes.' \
  --hook "$tmp/hook"

PATH="$tmp/bin:$PATH" \
GC_CITY="$root" \
GC_LOG="$gc_log" \
HOOK_LOG="$hook_log" \
FAKE_HEAD_SUFFIX=v2 \
"$root/scripts/watch-prs.sh" \
  --repo acme/widgets \
  --state-dir "$tmp/state" \
  --instructions 'Prioritize authorization changes.' \
  --hook "$tmp/hook"

test "$(wc -l <"$gc_log")" -eq 4
test "$(wc -l <"$hook_log")" -eq 4
grep -Fq -- $'https://github.com/acme/widgets/pull/1\thead-one-v1\t' "$tmp/state/dispatched-prs"
grep -Fq -- $'https://github.com/acme/widgets/pull/2\thead-two-v2\t' "$tmp/state/dispatched-prs"
grep -Fq -- 'review_instructions=Prioritize authorization changes.' "$gc_log"
grep -Fq -- 'reviewer-codex pr-review' "$gc_log"

PATH="$tmp/bin:$PATH" \
GC_CITY="$root" \
GC_LOG="$gc_log" \
"$root/scripts/dispatch-review.sh" \
  --pr https://github.com/acme/widgets/pull/3 \
  --provider omp
grep -Fq -- 'reviewer-omp pr-review' "$gc_log"

PATH="$tmp/bin:$PATH" \
GC_CITY="$root" \
GC_LOG="$gc_log" \
"$root/scripts/watch-prs.sh" \
  --repo acme/widgets \
  --state-dir "$tmp/no-hook"
test "$(wc -l <"$gc_log")" -eq 7

PATH="$tmp/bin:$PATH" \
GC_CITY="$root" \
GC_LOG="$gc_log" \
SLEEP_LOG="$tmp/sleep.log" \
"$root/scripts/watch-prs.sh" \
  --repo acme/widgets \
  --state-dir "$tmp/delayed" \
  --timeout 002 \
  --jitter 003
while IFS= read -r delay; do
  case $delay in
    2|3|4|5) ;;
    *) printf 'Unexpected review delay: %s\n' "$delay" >&2; exit 1 ;;
  esac
done <"$tmp/sleep.log"

PATH="$tmp/bin:$PATH" \
GC_CITY="$root" \
GC_LOG="$gc_log" \
CURL_LOG="$tmp/curl.log" \
PUSHOVER_TOKEN=token \
PUSHOVER_USER_KEY=user \
"$root/scripts/dispatch-review.sh" \
  --pr https://github.com/acme/widgets/pull/4
grep -Fq -- "notification_hook=$root/scripts/pushover-hook.sh" "$gc_log"
test ! -e "$tmp/curl.log"

PATH="$tmp/bin:$PATH" \
CURL_LOG="$tmp/curl.log" \
PUSHOVER_TOKEN=token \
PUSHOVER_USER_KEY=user \
PR_WATCH_EVENT=reviewed \
PR_WATCH_PR_URL=https://github.com/acme/widgets/pull/4 \
"$root/scripts/pushover-hook.sh"
grep -Fq -- 'token=token' "$tmp/curl.log"
grep -Fq -- 'user=user' "$tmp/curl.log"

if PATH="$tmp/bin:$PATH" GC_CITY="$root" "$root/scripts/dispatch-review.sh" --pr https://github.com/acme/widgets/pull/3 --provider unsupported; then
  printf 'Dispatcher accepted an unsupported provider.\n' >&2
  exit 1
fi

if PATH="$tmp/bin:$PATH" GC_CITY="$root" "$root/scripts/watch-prs.sh" --state-dir "$tmp/state"; then
  printf 'Watcher accepted a missing scope.\n' >&2
  exit 1
fi

if PATH="$tmp/bin:$PATH" GC_CITY="$root" FAKE_SEARCH_FAILURE=1 "$root/scripts/watch-prs.sh" --repo acme/widgets --state-dir "$tmp/failed-search"; then
  printf 'Watcher accepted a failed GitHub search.\n' >&2
  exit 1
fi

if PATH="$tmp/bin:$PATH" GC_CITY="$root" "$root/scripts/watch-prs.sh" --repo acme/widgets --timeout 9223372036854775808; then
  printf 'Watcher accepted an overflowing timeout.\n' >&2
  exit 1
fi

printf 'watcher integration test passed\n'
