#!/usr/bin/env bash
# Tests health_probe from deploy.sh on its own, with a fake curl. Deploys nothing.
#   bash infra/test_health_probe.sh
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
eval "$(sed -n '/^health_probe() {/,/^}/p' "$here/deploy.sh" | tr -d '\r')"
HEALTH_URL=http://example.invalid/health

status=0
check() {  # name, fake curl's output, fake curl's exit code, expected
  local got
  FAKE_OUT="$2" FAKE_RC="$3"
  got="$(health_probe)"
  if [ "$got" = "$4" ]; then echo "ok   $1"; else echo "FAIL $1: got '$got', want '$4'"; status=1; fi
}
curl() { printf '%s' "$FAKE_OUT"; return "$FAKE_RC"; }

check "healthy reply"                     200 0  200
check "server error is reported as is"    503 0  503
check "no reply gives a single 000"       000 7  000
check "certificate check failure"         000 35 000
check "reply cut short is not a success"  200 23 000
exit $status
