#!/usr/bin/env bash
# End a work session: delete the temporary stack and wait until it's gone.
# The persistent stack (table, SGs, gateway endpoints, bucket) is left alone.
set -euo pipefail
cd "$(dirname "$0")"
source ./config.env

aws cloudformation delete-stack --region "$REGION" --stack-name p2-session
echo "Deleting p2-session..."
aws cloudformation wait stack-delete-complete --region "$REGION" --stack-name p2-session
echo "p2-session deleted."
