#!/usr/bin/env bash
# Start a work session: make sure the persistent stack exists, upload artifacts,
# then create the temporary session stack.
# Usage: ./up.sh [cache=true|false] [instances=2]
set -euo pipefail
cd "$(dirname "$0")"
source ./config.env   # REGION, VPC_ID, ROUTE_TABLE_IDS, *_SUBNETS, *_SG

# A failed first create leaves the stack in ROLLBACK_COMPLETE, which can't be
# updated -- only deleted. Clear it so the deploy below can start fresh.
for s in p2-persistent p2-session; do
  if [ "$(aws cloudformation describe-stacks --region "$REGION" --stack-name "$s" \
          --query 'Stacks[0].StackStatus' --output text 2>/dev/null)" = ROLLBACK_COMPLETE ]; then
    echo "Removing failed stack $s"
    aws cloudformation delete-stack --region "$REGION" --stack-name "$s"
    aws cloudformation wait stack-delete-complete --region "$REGION" --stack-name "$s"
  fi
done

CACHE="${1:-false}"
COUNT="${2:-2}"

aws cloudformation deploy --region "$REGION" \
  --stack-name p2-persistent --template-file persistent.yaml \
  --parameter-overrides VpcId="$VPC_ID" RouteTableIds="$ROUTE_TABLE_IDS" \
    AlbSecurityGroupId="$ALB_SG" AppSecurityGroupId="$APP_SG" \
    LocustSecurityGroupId="$LOCUST_SG" EndpointSecurityGroupId="$ENDPOINT_SG" \
  --no-fail-on-empty-changeset

BUCKET=$(aws cloudformation describe-stacks --region "$REGION" --stack-name p2-persistent \
  --query "Stacks[0].Outputs[?OutputKey=='ArtifactBucket'].OutputValue" --output text)
[ -f build/app.tar.gz ] || ./build.sh   # run ./build.sh yourself to pick up app changes
# Name the bundle after its hash: a rebuilt app gets a new key, which changes the
# launch template, so the ASG replaces the running instances with ones on the new code.
if command -v sha256sum >/dev/null; then HASH=$(sha256sum build/app.tar.gz)
else HASH=$(shasum -a 256 build/app.tar.gz); fi
APP_KEY="app-${HASH:0:12}.tar.gz"
aws s3 cp build/app.tar.gz "s3://$BUCKET/$APP_KEY"

# The Locust instance is only created once there is a Locust bundle to run.
LOCUST=false
if [ -f build/locust.tar.gz ]; then
  aws s3 cp build/locust.tar.gz "s3://$BUCKET/locust.tar.gz"
  LOCUST=true
fi

aws cloudformation deploy --region "$REGION" \
  --stack-name p2-session --template-file session.yaml \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides \
    InstanceSubnetIds="$INSTANCE_SUBNETS" EndpointSubnetIds="$ENDPOINT_SUBNETS" \
    CacheEnabled="$CACHE" DesiredCapacity="$COUNT" EnableLocust="$LOCUST" \
    AppBundleKey="$APP_KEY"

# CloudFormation returns once instances are launched, not once they serve
# traffic, so wait for every one to pass the ALB health check.
./wait-healthy.sh

aws cloudformation describe-stacks --region "$REGION" --stack-name p2-session \
  --query "Stacks[0].Outputs" --output table
echo "Session is up. Run ./down.sh when you're done -- it costs money while running."
