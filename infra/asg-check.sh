#!/usr/bin/env bash
# Check the design's scaling/replacement requirements against the running ASG:
#   1. a link created on one instance resolves on every other instance;
#   2. clicks made on different instances all land in the shared count;
#   3. with --replace: after the instance that created the link is terminated and
#      the ASG replaces it, the link still resolves (on the new instance) and its
#      click count is intact.
# The ALB only accepts traffic from the Locust instance, and our permission set
# can't use SSM Run Command, so this opens an SSM port-forwarding tunnel to each
# instance (local ports 18080, 18081, ...) and curls it from here.
# Needs the Session Manager plugin (see README: Deploying).
# Usage: ./asg-check.sh [--replace]
set -euo pipefail
cd "$(dirname "$0")"
source ./config.env

REPLACE=false
[ "${1:-}" = --replace ] && REPLACE=true

ASG=$(aws cloudformation describe-stacks --region "$REGION" --stack-name p2-session \
  --query "Stacks[0].Outputs[?OutputKey=='AppAsgName'].OutputValue" --output text)

in_service() {
  aws autoscaling describe-auto-scaling-groups --region "$REGION" --auto-scaling-group-names "$ASG" \
    --query "AutoScalingGroups[0].Instances[?LifecycleState=='InService'&&HealthStatus=='Healthy'].InstanceId" \
    --output text
}

fail() { echo "FAIL: $*" >&2; exit 1; }

# ---------- SSM tunnels ----------
TUNNEL_PIDS=()
close_tunnels() {
  for pid in ${TUNNEL_PIDS[@]+"${TUNNEL_PIDS[@]}"}; do
    # Killing `aws` alone leaves its session-manager-plugin child holding the port.
    pkill -P "$pid" 2>/dev/null || true
    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true   # reap it quietly (no "Terminated" job message)
  done
  TUNNEL_PIDS=()
}
trap close_tunnels EXIT

# open_tunnel <instance-id> <local-port>: forward localhost:<port> to the instance's :8080.
open_tunnel() {
  aws ssm start-session --region "$REGION" --target "$1" \
    --document-name AWS-StartPortForwardingSession \
    --parameters "{\"portNumber\":[\"8080\"],\"localPortNumber\":[\"$2\"]}" >/dev/null 2>&1 &
  TUNNEL_PIDS+=($!)
  for _ in $(seq 60); do
    backend=$(curl -sf "localhost:$2/backend" 2>/dev/null) && {
      # /backend reports the instance ID, so this proves the port reaches the right instance.
      grep -q "$1" <<<"$backend" || fail "port $2 answered as $backend, expected $1 (port in use?)"
      return 0
    }
    sleep 1
  done
  fail "could not open a tunnel to $1 on port $2"
}

redirect_status() {  # <port> <code> -> HTTP status of GET /u/<code> (307 expected)
  curl -s -o /dev/null -w '%{http_code}' "localhost:$1/u/$2"
}

clicks_on() {        # <port> <code> -> click count from /stats
  curl -sf "localhost:$1/stats/$2" | python3 -c 'import json,sys; print(json.load(sys.stdin)["clicks"])'
}

# ---------- 1-2: cross-instance ----------
read -r -a INSTANCES <<<"$(in_service)"
echo "In service: ${INSTANCES[*]:-none}"
[ "${#INSTANCES[@]}" -ge 1 ] || fail "no healthy instances; run ./wait-healthy.sh"
[ "${#INSTANCES[@]}" -ge 2 ] || echo "Only one instance: the cross-instance check is trivial (./scale.sh 2)."

for i in "${!INSTANCES[@]}"; do
  open_tunnel "${INSTANCES[$i]}" $((18080 + i))
done
N=${#INSTANCES[@]}

CREATOR="${INSTANCES[0]}"
CODE=$(curl -sf -X POST localhost:18080/links -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com/asg-check"}' |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["code"])') ||
  fail "could not create a link on $CREATOR"
echo "Created /u/$CODE on $CREATOR"

for i in "${!INSTANCES[@]}"; do
  status=$(redirect_status $((18080 + i)) "$CODE")
  echo "  ${INSTANCES[$i]}  GET /u/$CODE -> $status"
  [ "$status" = 307 ] || fail "${INSTANCES[$i]} did not redirect"
done

CLICKS=$(clicks_on $((18080 + N - 1)) "$CODE")
echo "Clicks recorded: $CLICKS (expected $N)"
[ "$CLICKS" = "$N" ] || fail "click count is wrong"
echo "PASS: link resolves on every instance and the click count is shared."

$REPLACE || exit 0

# ---------- 3: replacement ----------
close_tunnels
echo
echo "Terminating $CREATOR; the ASG should launch a replacement (capacity unchanged)."
aws autoscaling terminate-instance-in-auto-scaling-group --region "$REGION" \
  --instance-id "$CREATOR" --no-should-decrement-desired-capacity >/dev/null
while in_service | grep -qw "$CREATOR"; do sleep 5; done
./wait-healthy.sh

NEW=""
for id in $(in_service); do
  printf '%s\n' "${INSTANCES[@]}" | grep -qx "$id" || NEW="$id"
done
[ -n "$NEW" ] || fail "no replacement instance found"
echo "Replacement: $NEW"
open_tunnel "$NEW" 18080

status=$(redirect_status 18080 "$CODE")
echo "  $NEW  GET /u/$CODE -> $status"
[ "$status" = 307 ] || fail "replacement did not resolve the link"
CLICKS=$(clicks_on 18080 "$CODE")
echo "Clicks recorded: $CLICKS (expected $((N + 1)))"
[ "$CLICKS" = "$((N + 1))" ] || fail "click count was lost"
echo "PASS: link and click count survived replacing the instance that created it."
