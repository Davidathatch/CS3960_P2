# CS3960_P2

The P1 URL shortener ([rstutsman/url-shortener](https://github.com/rstutsman/url-shortener))
scaled out to several instances behind an internal ALB, with links stored in
DynamoDB. See [docs/design.md](docs/design.md) for the design.

> **Status:** the infrastructure deploys and serves the app. The app (in
> [`app/`](app/)) now stores links and click counts in DynamoDB, so a link
> created on one instance resolves on any other (checked on AWS with two
> instances). The per-instance cache and the Locust load generator aren't set up yet.

## `app/`

The P1 URL shortener ([rstutsman/url-shortener, `p1` branch](https://github.com/rstutsman/url-shortener/tree/p1))
with its in-memory dictionaries replaced by the shared DynamoDB table:

| Endpoint | DynamoDB calls |
|---|---|
| `POST /links` | `PutItem` with `attribute_not_exists(code)`, so two instances can't claim the same code; retries with a new code if taken |
| `GET /u/{code}` | `GetItem` for the URL (eventually consistent, retried once strongly consistent on a miss), then `UpdateItem ADD clicks 1` (atomic, so no lost clicks) |
| `GET /stats/{code}` | `GetItem`, strongly consistent |
| `GET /links` | `Scan` of the whole table (for the web page; keep it out of load tests) |

It reads `TABLE_NAME`, `AWS_REGION` and `BACKEND_ID` from the environment
(`session.yaml` sets them). The tests use a fake DynamoDB
([moto](https://docs.getmoto.org/)), so they need no AWS account:

```bash
cd app
uv run python -m unittest discover -s tests -v
```

## `infra/`

| File | What it is |
|---|---|
| `persistent.yaml` | CloudFormation stack `p2-persistent`. Free or nearly free while idle, so it stays up between sessions: DynamoDB table, artifact S3 bucket, S3/DynamoDB gateway endpoints. Re-exports the course security groups for the session stack. |
| `session.yaml` | CloudFormation stack `p2-session`. **Billed hourly**, so create it for a work session and delete it after: IAM roles, SSM interface endpoints, internal ALB, auto-scaling group of app instances, and (optionally) the Locust instance. |
| `build.sh` | Builds `build/app.tar.gz`: the app in `../app` plus all its dependencies as ARM/Python 3.12 wheels, because the instances have no internet access. |
| `up.sh` | Starts a session: deploys `p2-persistent`, uploads the bundles, deploys `p2-session`. |
| `down.sh` | Ends a session: deletes `p2-session`. Leaves `p2-persistent` alone. |
| `scale.sh` | Changes the number of app instances (1–4) in a running session through CloudFormation, then waits for them to be healthy. |
| `wait-healthy.sh` | Waits until every ASG instance passes the ALB health check. `up.sh` and `scale.sh` call it. |
| `asg-check.sh` | Checks that a link created on one instance resolves on all of them, and with `--replace` that it survives the instance being replaced. |
| `config.env` | Team network settings (VPC, subnets, route table, security groups). Copy from `config.env.example`. |

### How it fits together

```
Locust (LocustSG) --:80--> internal ALB (AlbSG) --:8080--> app instances (AppSG, ASG)
                                                               |
                                    DynamoDB / S3 via gateway endpoints (no internet)
You --SSM Session Manager--> SSM interface endpoints (EndpointSG) --> instances
```

No instance has a public IP or accepts traffic from the internet. The instances
install packages and download their bundles from S3, reach DynamoDB through the
gateway endpoints, and accept shell sessions over SSM.

### Course account constraints

Our `P2Team03` permission set limits what the templates can do, so:

- Everything goes in the team VPC and subnets from the course stack
  `cs3960-team03-p2-baseline`, not the default VPC.
- We can't create security groups; the templates use the course-provided ones.
- Every IAM role must have the `P2Team03RuntimeBoundary` permissions boundary.
- We can't read SSM parameters, so the AMI is the course's approved ARM AMI
  (Amazon Linux 2023), set as a plain ID.
- Allowed instance types: `t3.small`, `c7g.medium`, `t4g.small`, `t4g.medium`;
  disks must be gp3, at most 20 GB.
- No KMS access, so the table uses DynamoDB's default encryption.

To read the current values:

```bash
aws cloudformation describe-stacks --stack-name cs3960-team03-p2-baseline \
  --query "Stacks[0].[Parameters,Outputs]"
```

## Deploying

Prerequisites: the AWS CLI, the
[Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html),
`git`, Python 3, and an SSO login for the `P2Team03` permission set
(`aws sso login`). The region is `us-west-2`.

```bash
cd infra
cp config.env.example config.env   # first time only; fill in from the baseline stack

./build.sh            # build build/app.tar.gz from ../app
./up.sh false 1       # args: cache=true|false, number of app instances (1-4)
```

- `up.sh` runs `build.sh` itself if there's no bundle. **After the app changes,
  rerun `./build.sh`**, because an existing bundle isn't rebuilt.
- `up.sh` waits until every instance passes the ALB health check, so when it
  finishes the service is ready to test.
- Rerunning `up.sh` on a running session with a different cache setting or a
  rebuilt bundle replaces the instances (a rolling update, two at a time, one
  always serving). Every instance in a run has the same settings. Each batch
  takes about 4 minutes. The bundle is uploaded as `app-<hash>.tar.gz`, so a
  new build is what triggers the replacement.
- `./scale.sh N` changes the instance count without touching anything else.
- The first build installs `uv` into `infra/build/.tools` and downloads a
  Python 3.12 for building wheels.
- The Locust instance is only created once `build/locust.tar.gz` exists.
- If the stack fails to create, find the first failure. It's usually a
  permission the course policy doesn't allow:

  ```bash
  aws cloudformation describe-stack-events --stack-name p2-session \
    --query "StackEvents[?contains(ResourceStatus,'FAILED')].[LogicalResourceId,ResourceStatusReason]" \
    --output text
  ```

  `up.sh` deletes a stack left in `ROLLBACK_COMPLETE` automatically, so you can
  just rerun it.

### When you're done

```bash
./down.sh
```

The session stack costs money the whole time it's up, mostly from the ALB, the
SSM endpoints and the instances. `p2-persistent` stays up; its DynamoDB table is
kept even if the stack is deleted (`DeletionPolicy: Retain`).

## Testing

### 1. Instances are healthy

Within about 3–4 minutes of `up.sh` finishing, each instance should pass the
ALB health check (`GET /health`):

```bash
TG=$(aws cloudformation describe-stack-resource --stack-name p2-session \
  --logical-resource-id TargetGroup --query StackResourceDetail.PhysicalResourceId --output text)
aws elbv2 describe-target-health --target-group-arn "$TG" \
  --query "TargetHealthDescriptions[].[Target.Id,TargetHealth.State]" --output text
```

Healthy targets mean the instance booted, installed the app and is reachable
from the ALB.

### 2. Use the app from your laptop

The ALB is internal, so tunnel to one instance with SSM port forwarding. First
get an instance ID:

```bash
aws autoscaling describe-auto-scaling-groups \
  --query "AutoScalingGroups[?starts_with(AutoScalingGroupName,'p2-session')].Instances[].InstanceId" \
  --output text
```

Then open a tunnel and leave it running:

```bash
aws ssm start-session --target <instance-id> \
  --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["8080"],"localPortNumber":["8080"]}'
```

In another terminal:

```bash
curl localhost:8080/health
curl -X POST localhost:8080/links -H 'Content-Type: application/json' \
  -d '{"url":"https://www.utah.edu"}'
curl -i localhost:8080/u/CODE      # 307 redirect to the URL
curl localhost:8080/stats/CODE     # click count goes up
```

`http://localhost:8080/` serves the web page and `http://localhost:8080/docs`
the API docs. This path skips the ALB; only the Locust instance can send
traffic through the ALB.

### 3. Scaling and replacement

The design requires that a link created through one instance resolves through
any other, and that links and click counts survive an instance being replaced.
`asg-check.sh` tests both directly on the instances. Only Locust can reach the
ALB, and our permission set can't use SSM Run Command, so it opens an SSM
port-forwarding tunnel to each instance (local ports 18080 and up):

```bash
./scale.sh 2               # at least two instances for the cross-instance check
./asg-check.sh             # create a link on one, resolve it on every one, check the shared count
./asg-check.sh --replace   # also terminate the creator, wait for the ASG to replace it, check again
```

`--replace` uses `terminate-instance-in-auto-scaling-group` without lowering
the desired count, so the ASG launches a replacement (about 4 minutes). The ASG
also replaces any instance that fails the ALB health check on its own. In
CloudWatch, the target group's `HealthyHostCount` shows scaling and replacement
(ASG group metrics would be clearer, but our permission set can't enable them).

### 4. Debugging an instance

```bash
aws ssm start-session --target <instance-id>
sudo less /var/log/cloud-init-output.log   # boot script: dnf, download, pip install
sudo systemctl status shortener
sudo journalctl -u shortener -n 50         # app logs
curl localhost:8080/health
```
