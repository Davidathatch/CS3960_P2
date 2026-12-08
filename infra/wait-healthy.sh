#!/usr/bin/env bash
# Wait until the ALB target group has exactly as many healthy targets as the
# ASG's desired capacity, and no others (booting, unhealthy or draining).
# CloudFormation can't tell us this itself: the instances have no route to the
# CloudFormation API, so they can't cfn-signal when they're up.
# Usage: ./wait-healthy.sh [timeout-seconds=900]
set -euo pipefail
cd "$(dirname "$0")"
source ./config.env

TIMEOUT="${1:-900}"
output() {
  aws cloudformation describe-stacks --region "$REGION" --stack-name p2-session \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
ASG=$(output AppAsgName)
TG=$(output TargetGroupArn)

deadline=$((SECONDS + TIMEOUT))
while :; do
  desired=$(aws autoscaling describe-auto-scaling-groups --region "$REGION" \
    --auto-scaling-group-names "$ASG" \
    --query "AutoScalingGroups[0].DesiredCapacity" --output text)
  states=$(aws elbv2 describe-target-health --region "$REGION" --target-group-arn "$TG" \
    --query "TargetHealthDescriptions[].TargetHealth.State" --output text)
  healthy=0; total=0
  for s in $states; do
    total=$((total + 1))
    [ "$s" = healthy ] && healthy=$((healthy + 1))
  done
  echo "$(date +%H:%M:%S)  desired=$desired  healthy=$healthy  registered=$total"
  if [ "$healthy" = "$desired" ] && [ "$total" = "$desired" ]; then
    echo "All $desired instances are healthy behind the ALB."
    exit 0
  fi
  if [ "$SECONDS" -ge "$deadline" ]; then
    echo "Timed out after ${TIMEOUT}s. Check an instance's boot log (README: Debugging an instance)." >&2
    aws elbv2 describe-target-health --region "$REGION" --target-group-arn "$TG" \
      --query "TargetHealthDescriptions[].[Target.Id,TargetHealth.State,TargetHealth.Reason]" \
      --output text >&2
    exit 1
  fi
  sleep 15
done
