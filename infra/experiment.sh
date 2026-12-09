#!/usr/bin/env bash
# Run one load test on the Locust instance and save the results in ../results/<name>/.
# Drives Locust's web API through an SSM tunnel: seed links, warm up 30 s, reset
# the stats, measure, save, stop. --replace-at S terminates one app instance S
# seconds into the measurement.
# Usage: ./experiment.sh <name> <even|skewed> [minutes=5] [--replace-at SECONDS]
set -euo pipefail
cd "$(dirname "$0")"
source ./config.env

usage() { echo "usage: ./experiment.sh <name> <even|skewed> [minutes=5] [--replace-at SECONDS]" >&2; exit 1; }
fail() { echo "FAIL: $*" >&2; exit 1; }

NAME="${1:-}"; TRAFFIC="${2:-}"; MINUTES="${3:-5}"
[ -n "$NAME" ] || usage
case "$TRAFFIC" in even|skewed) ;; *) usage ;; esac
[[ "$MINUTES" =~ ^[0-9]+$ ]] && [ "$MINUTES" -ge 1 ] || usage
[ "$MINUTES" -le 10 ] || fail "runs are capped at 10 minutes (P2a cost plan)"
REPLACE_AT=""
if [ "${4:-}" = --replace-at ]; then
  REPLACE_AT="${5:-}"
  [[ "$REPLACE_AT" =~ ^[0-9]+$ ]] && [ "$REPLACE_AT" -lt $((MINUTES * 60)) ] || usage
fi

# 50 users at <= 2 req/s each: at most 100 req/s, the P2a limit.
USERS=50
SPAWN_RATE=10
WARMUP=30
PORT=18089
OUT="../results/$NAME"
[ ! -e "$OUT" ] || fail "$OUT already exists; pick another name"

output() {
  aws cloudformation describe-stacks --region "$REGION" --stack-name p2-session \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
param() {
  aws cloudformation describe-stacks --region "$REGION" --stack-name p2-session \
    --query "Stacks[0].Parameters[?ParameterKey=='$1'].ParameterValue" --output text
}
in_service() {
  aws autoscaling describe-auto-scaling-groups --region "$REGION" --auto-scaling-group-names "$ASG" \
    --query "AutoScalingGroups[0].Instances[?LifecycleState=='InService'&&HealthStatus=='Healthy'].InstanceId" \
    --output text
}

LOCUST_ID=$(output LocustInstanceId)
[ -n "$LOCUST_ID" ] && [ "$LOCUST_ID" != None ] ||
  fail "p2-session has no Locust instance; run ./build.sh, then ./up.sh"
ALB_DNS=$(output AlbDnsName)
ASG=$(output AppAsgName)
TG_ARN=$(output TargetGroupArn)
ALB_ARN=$(aws cloudformation describe-stack-resource --region "$REGION" --stack-name p2-session \
  --logical-resource-id Alb --query StackResourceDetail.PhysicalResourceId --output text)
TABLE=$(aws cloudformation describe-stacks --region "$REGION" --stack-name p2-persistent \
  --query "Stacks[0].Outputs[?OutputKey=='TableName'].OutputValue" --output text)
CACHE=$(param CacheEnabled)
APP_BUNDLE=$(param AppBundleKey)
INSTANCES=$(in_service)
echo "Run '$NAME': traffic=$TRAFFIC cache=$CACHE instances=[$INSTANCES] minutes=$MINUTES"

TUNNEL_PID=""
RUNNING=false
open_tunnel() {
  # Own process group (set -m), so Ctrl-C doesn't close the tunnel before
  # cleanup has used it to stop Locust.
  set -m
  aws ssm start-session --region "$REGION" --target "$LOCUST_ID" \
    --document-name AWS-StartPortForwardingSession \
    --parameters "{\"portNumber\":[\"8089\"],\"localPortNumber\":[\"$PORT\"]}" >/dev/null 2>&1 &
  TUNNEL_PID=$!
  set +m
}
locust_api() { curl -sf "localhost:$PORT$1" "${@:2}"; }   # <path> [curl args]
cleanup() {
  # Never leave load running if the script stops early.
  if $RUNNING; then
    echo "Stopping the Locust run..." >&2
    locust_api /stop -X POST >/dev/null 2>&1 ||
      echo "WARNING: couldn't reach Locust to stop it; it may still be sending load" >&2
  fi
  if [ -n "$TUNNEL_PID" ]; then
    kill -- -"$TUNNEL_PID" 2>/dev/null || true   # the whole group, incl. session-manager-plugin
    pkill -P "$TUNNEL_PID" 2>/dev/null || true
    kill "$TUNNEL_PID" 2>/dev/null || true
    wait "$TUNNEL_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM   # make Ctrl-C go through cleanup

live_stat() {
  locust_api /stats/requests | python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"
}
progress() {
  locust_api /stats/requests | python3 -c '
import json, sys
s = json.load(sys.stdin)
agg = next((r for r in s["stats"] if r["name"] == "Aggregated"), {})
print("  %s  %d users  %.1f req/s  %d requests  %d failures" % (
    s["state"], s["user_count"], s["total_rps"],
    agg.get("num_requests", 0), agg.get("num_failures", 0)))'
}
sleep_reporting() {  # wait <seconds>, printing live stats every 30 s
  local left=$1 step
  while [ "$left" -gt 0 ]; do
    step=$(( left < 30 ? left : 30 ))
    sleep "$step"
    left=$((left - step))
    progress || true
  done
}
now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

echo "Connecting to Locust on $LOCUST_ID (right after up.sh it can take a few minutes to install)..."
open_tunnel
for i in $(seq 120); do
  locust_api /stats/requests >/dev/null 2>&1 && break
  # The tunnel exits if the instance hasn't registered with SSM yet; reopen it.
  if ! kill -0 "$TUNNEL_PID" 2>/dev/null; then
    wait "$TUNNEL_PID" 2>/dev/null || true
    open_tunnel
  fi
  [ "$i" -lt 120 ] || fail "Locust didn't answer after 10 minutes (README: Debugging an instance; the service is 'locust')"
  sleep 5
done

STATE=$(live_stat state)
case "$STATE" in
  running|spawning) fail "Locust is already running a test (state=$STATE). Is a teammate using it?" ;;
esac

mkdir -p "$OUT"
STARTED=$(now)
locust_api /swarm -X POST \
  --data-urlencode "user_count=$USERS" --data-urlencode "spawn_rate=$SPAWN_RATE" \
  --data-urlencode "host=http://$ALB_DNS" --data-urlencode "traffic=$TRAFFIC" |
  grep -q '"success": *true' || fail "Locust refused to start the run"
RUNNING=true

echo "Seeding 1,000 links and starting $USERS users..."
for i in $(seq 60); do
  STATE=$(live_stat state)
  [ "$STATE" = running ] && break
  [ "$i" -lt 60 ] || fail "the run didn't start within 5 minutes (state=$STATE); check the Locust log on the instance"
  sleep 5
done

echo "Warming up for ${WARMUP}s..."
sleep_reporting "$WARMUP"
locust_api /stats/reset -X POST >/dev/null   # leaves seeding, ramp-up and the cold cache out
MEASURE_START=$(now)
echo "Measuring for $MINUTES minute(s) from $MEASURE_START..."

REPLACED=""
REPLACED_AT=""
if [ -n "$REPLACE_AT" ]; then
  sleep_reporting "$REPLACE_AT"
  REPLACED=$(in_service | awk '{print $1}')
  [ -n "$REPLACED" ] || fail "no in-service instance to replace"
  echo "Terminating $REPLACED; the ASG launches a replacement (desired capacity unchanged)."
  aws autoscaling terminate-instance-in-auto-scaling-group --region "$REGION" \
    --instance-id "$REPLACED" --no-should-decrement-desired-capacity >/dev/null
  REPLACED_AT=$(now)
  sleep_reporting $((MINUTES * 60 - REPLACE_AT))
else
  sleep_reporting $((MINUTES * 60))
fi
MEASURE_END=$(now)

locust_api /stats/requests > "$OUT/stats.json"
locust_api /stats/requests/csv > "$OUT/requests.csv"
locust_api /stats/failures/csv > "$OUT/failures.csv"
locust_api /exceptions/csv > "$OUT/exceptions.csv"
locust_api "/stats/report?download=1" > "$OUT/report.html"
locust_api /stop -X POST >/dev/null
RUNNING=false

COMMIT=$(git rev-parse --short HEAD)
[ -z "$(git status --porcelain -- ../app ../locust ../infra)" ] || COMMIT="$COMMIT+uncommitted"
# The CloudWatch dimension values go in meta.json so metrics.py works after ./down.sh.
export NAME TRAFFIC CACHE MINUTES WARMUP USERS SPAWN_RATE STARTED MEASURE_START MEASURE_END \
  REPLACE_AT REPLACED REPLACED_AT INSTANCES COMMIT APP_BUNDLE TABLE ASG LOCUST_ID REGION \
  ALB_DIM="${ALB_ARN#*:loadbalancer/}" TG_DIM="${TG_ARN##*:}"
python3 - "$OUT/meta.json" <<'EOF'
import json, os, sys
e = os.environ
meta = {
    "name": e["NAME"], "traffic": e["TRAFFIC"], "cache_enabled": e["CACHE"] == "true",
    "app_instances": e["INSTANCES"].split(), "users": int(e["USERS"]),
    "spawn_rate": int(e["SPAWN_RATE"]), "max_requests_per_user_per_second": 2,
    "warmup_seconds": int(e["WARMUP"]), "minutes": int(e["MINUTES"]),
    "started_utc": e["STARTED"], "measure_start_utc": e["MEASURE_START"],
    "measure_end_utc": e["MEASURE_END"],
    "replace_at_seconds": int(e["REPLACE_AT"]) if e["REPLACE_AT"] else None,
    "replaced_instance": e["REPLACED"] or None, "replaced_at_utc": e["REPLACED_AT"] or None,
    "commit": e["COMMIT"], "app_bundle": e["APP_BUNDLE"], "region": e["REGION"],
    "table": e["TABLE"], "alb": e["ALB_DIM"], "target_group": e["TG_DIM"],
    "asg": e["ASG"], "locust_instance": e["LOCUST_ID"],
}
with open(sys.argv[1], "w") as f:
    json.dump(meta, f, indent=2)
EOF

echo "Saved $OUT/ (requests.csv, failures.csv, report.html, stats.json, meta.json)."
python3 - "$OUT/stats.json" <<'EOF'
import json, sys
for r in json.load(open(sys.argv[1]))["stats"]:
    print("  %-22s %7d requests  %4d failures  median %4d ms  p99 %5d ms" % (
        r["name"], r["num_requests"], r["num_failures"],
        r["median_response_time"] or 0, r["response_time_percentile_0.99"] or 0))
EOF

if [ -n "$REPLACED" ]; then
  echo "Waiting for the replacement instance so the next run starts at full capacity..."
  ./wait-healthy.sh
fi
