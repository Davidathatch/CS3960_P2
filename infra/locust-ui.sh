#!/usr/bin/env bash
# Open Locust's web UI at http://localhost:8089 to watch a run live (charts of
# req/s, response times and failures; handy for screenshots). Keeps the SSM
# tunnel open until Ctrl-C. Start the recorded runs with ./experiment.sh, not
# from this page, so every run is configured and saved the same way.
# Usage: ./locust-ui.sh
set -euo pipefail
cd "$(dirname "$0")"
source ./config.env

LOCUST_ID=$(aws cloudformation describe-stacks --region "$REGION" --stack-name p2-session \
  --query "Stacks[0].Outputs[?OutputKey=='LocustInstanceId'].OutputValue" --output text)
if [ -z "$LOCUST_ID" ] || [ "$LOCUST_ID" = None ]; then
  echo "p2-session has no Locust instance; run ./build.sh, then ./up.sh" >&2
  exit 1
fi

echo "Open http://localhost:8089 in your browser (Ctrl-C here to close the tunnel)."
exec aws ssm start-session --region "$REGION" --target "$LOCUST_ID" \
  --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["8089"],"localPortNumber":["8089"]}'
