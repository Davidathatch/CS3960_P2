#!/usr/bin/env bash
# Change the number of app instances in a running session, then wait until they
# are all healthy behind the ALB. Goes through CloudFormation (not
# set-desired-capacity) so the stack's DesiredCapacity stays the source of truth
# and the next up.sh doesn't silently undo it. Every other parameter (cache,
# bundle, Locust) keeps its current value.
# Usage: ./scale.sh <instances 1-4>
set -euo pipefail
cd "$(dirname "$0")"
source ./config.env

COUNT="${1:?usage: ./scale.sh <instances 1-4>}"
case "$COUNT" in 1|2|3|4) ;; *) echo "instances must be 1-4 (design cap)" >&2; exit 1 ;; esac

aws cloudformation deploy --region "$REGION" \
  --stack-name p2-session --template-file session.yaml \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides DesiredCapacity="$COUNT" \
  --no-fail-on-empty-changeset

./wait-healthy.sh
