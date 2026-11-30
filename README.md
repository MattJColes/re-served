# re-served

A restaurant table-booking and kitchen-ticket platform on AWS, written in Python: AWS CDK for the infrastructure, FastAPI and an SQS worker on ECS Fargate.

Diners look up a restaurant's free tables and book one. Restaurant staff set up their tables, see their bookings and send orders to the kitchen. A worker emails booking reminders, turns orders into kitchen tickets and writes a nightly covers report.

## Purpose

re-served is a **review target**, the second test workload for Fathom (an app that explains cloud workloads) and a target for code-review tools, linters and AI reviewers. Where dis-patchy, the first, is serverless and event-driven, re-served is the classic shape: a container service behind a load balancer, a relational database, a cache and a queue. It looks and builds like a real product, and it contains deliberately planted defects.

The planted defects are bugs and gaps in reliability and correctness. They are **not security holes**; see [Security](#security). That makes it safe to deploy into a sandbox account. It is still not production software.

The list of planted defects is kept separately, so reviewers can't peek.

## Architecture

![re-served architecture](docs/architecture.png)

Four CDK stacks. Each stack takes what it needs from the stacks before it as constructor arguments; consumer stacks open the security groups they need, so no stack depends on a later one.

| Stack | What it does | Main services |
|---|---|---|
| `ReServed-Network` | VPC across two AZs: public subnets for the NAT gateway, private subnets for the load balancer and tasks, isolated subnets for the data stores. Flow logs, an S3 gateway endpoint, and the SNS topic every alarm notifies | VPC, NAT gateway, CloudWatch Logs, SNS |
| `ReServed-Data` | Postgres for restaurants, tables, bookings and orders: Multi-AZ, with automated backups, TLS required and credentials rotated every 30 days. A Valkey availability cache with AUTH, TLS and a replica for failover. The Cognito user pool with `diners` and `restaurants` groups, and a trigger that copies `custom:restaurant_id` into access tokens | RDS PostgreSQL 17 (t4g.micro), ElastiCache Valkey 8 (2 × t4g.micro), Secrets Manager, Cognito, Lambda |
| `ReServed-Worker` | The work queue, a Fargate worker that consumes it, the 02:00 UTC schedule for the covers report, the private report bucket and the SES sender identity | SQS, ECS Fargate (ARM64), EventBridge Scheduler, S3, SES |
| `ReServed-Api` | The public HTTP API with a Cognito JWT authoriser on every route, a VPC Link to an internal ALB, and the FastAPI service behind it, autoscaled from 2 tasks | API Gateway HTTP API, VPC Link, ALB, ECS Fargate (ARM64) |

A booking moves through the system like this:

1. Restaurant staff sign in and call `POST /restaurants` to create or update their restaurant and its tables. The restaurant id comes from the `custom:restaurant_id` claim in their token, never from the request.
2. A diner calls `GET /restaurants/{id}/availability?date=…&party_size=…`. The api answers from Valkey when it can, and otherwise computes the free tables per 90-minute seating from Postgres and caches the result for five minutes.
3. The diner calls `POST /bookings` with a table and a start time, optionally with an `Idempotency-Key` header so a retry returns the original booking. The api checks the table is free, stores the booking, clears the cached availability for that day and queues a `BookingReminder`.
4. The worker picks up the reminder, looks up the diner's email in Cognito and sends it through SES.
5. The diner (or the restaurant) can read the booking, list bookings, or cancel with `POST /bookings/{id}/cancel`.

A kitchen order moves like this:

1. Staff call `POST /orders` with the items and a required `Idempotency-Key`. The order id is derived from the restaurant and the key, so a retry finds the same order. The api stores it as `received` and queues a `KitchenOrder`; if the queue is unavailable it answers `503` and the client retries with the same key.
2. The worker marks the order `ticketed` and logs the kitchen ticket, once per order.
3. Staff poll `GET /orders/{id}` until the status is `ticketed`.

Every night at 02:00 UTC the scheduler queues a `CoversReport`. The worker counts the previous day's bookings, covers and cancellations per restaurant and writes `covers/<date>.csv` to the report bucket.

## Security

- The only entry point from the internet is the HTTP API, and every route requires a Cognito access token issued to one of this app's clients. Self sign-up is off. Staff can act only on the restaurant in their token, and diners only on their own bookings.
- The ALB is internal and accepts traffic only from the VPC Link's security group. Tasks have no public IPs.
- People sign in through `AppClient` with SRP only, so their passwords never reach Cognito or the network. `SmokeTestClient` is the one client that accepts `USER_PASSWORD_AUTH`, for `scripts/smoke-test.sh`: anyone with its id and a user's password can sign in through it. It has the same token lifetimes and cannot write `custom:restaurant_id` either. It exists only when deployed with `-c smokeTestClient=true`, as the sandbox commands below do; a production deployment leaves the flag off.
- MFA (TOTP) is optional rather than required, because the scripted smoke-test users cannot answer a TOTP challenge. Real users should turn it on; require it for a production pool.
- Access and ID tokens expire after 15 minutes, so a leaked token is useful only briefly; refresh tokens last 30 days and can be revoked.
- Postgres and Valkey sit in isolated subnets with no route to the internet, and accept connections only from the task security groups (and, for Postgres, the credential-rotation Lambda).
- Connections to Postgres (`rds.force_ssl`) and Valkey use TLS; Valkey also requires an AUTH token. The tasks connect to Postgres with `sslmode=verify-full` against the RDS CA bundle in [services/shared/certs](services/shared/certs/README.md), so they check the server's certificate and host name.
- The database, cache, queue and report bucket are encrypted at rest. The bucket blocks all public access and enforces TLS.
- No secret is in code, templates or environment variables. The database credentials and the Valkey token live in Secrets Manager, and ECS injects them into the tasks at start.

Known limits of the sandbox design:

- Throttling is the HTTP API stage's shared limit (200 requests/s, burst 400) for all callers together, with no per-client limits and no WAF in front, so one noisy caller can use up everyone's share.
- The api and worker connect as the database master user, because the api creates its schema at startup; a production design would run migrations as a deploy step and give each service its own least-privilege role.
- Traffic from the VPC Link to the internal ALB is plain HTTP inside the VPC, because the demo has no domain name or certificate to terminate TLS with.

## Layout

```
app.py                  CDK composition root: wires the stacks, no resources
infra/                  one module per stack, plus shared task helpers
infra/lambdas/          the Cognito pre-token-generation trigger
services/api/           FastAPI app (Fargate service `api`)
services/worker/        SQS consumer (Fargate service `worker`)
services/shared/        settings, database, models, auth and message contracts
tests/                  pytest
scripts/smoke-test.sh   end-to-end check of a deployment
docs/architecture.py    diagram source (renders docs/architecture.png)
```

## Deploying

### Prerequisites

- Python 3.13 and [uv](https://docs.astral.sh/uv/)
- Node.js 20+ (the CDK CLI runs on Node, and `npx` fetches it)
- Podman or Docker to build the two ARM64 images. With Podman, set `CDK_DOCKER=podman`.
- AWS credentials for a **sandbox** account

### Steps

```sh
# 1. Install, lint, test and synthesise (synth needs no Docker or credentials)
uv sync
uv run ruff check . && uv run ruff format --check .
uv run pytest
shellcheck scripts/*.sh
npx -y aws-cdk@2.1149.0 synth -q

# 2. Bootstrap the account/region once
npx -y aws-cdk@2.1149.0 bootstrap

# 3. Review, then deploy all four stacks (~25 minutes; RDS and ElastiCache take the longest)
export CDK_DOCKER=podman   # if you use Podman
npx -y aws-cdk@2.1149.0 diff -c senderEmail=you@example.com -c smokeTestClient=true
npx -y aws-cdk@2.1149.0 deploy --all -c senderEmail=you@example.com -c smokeTestClient=true
```

`senderEmail` is the From address for booking reminders. Without it the stacks use `reminders@example.com`, which can't be verified. `smokeTestClient=true` adds the password sign-in client that `scripts/smoke-test.sh` needs; leave it off outside a sandbox.

### After deploying

1. **Verify the sender:** SES emails the `senderEmail` address a verification link. Click it.
2. **Verify recipients:** new accounts are in the SES sandbox, so every diner's email address must also be a verified identity. That's fine for testing.
3. **Subscribe to alarms:** add your email to the alarm topic in `ReServed-Network`.
4. **Create users:** create users in the Cognito user pool. Diners need the `diners` group. Staff need the `restaurants` group and the `custom:restaurant_id` attribute set to a UUID of your choice; their first `POST /restaurants` creates that restaurant.

The `ReServed-Api` stack outputs `ApiUrl`, `UserPoolId` and `UserPoolClientId` (the app's client, SRP sign-in), and, when deployed with `-c smokeTestClient=true`, `SmokeTestClientId` (password sign-in, used by the smoke test).

## Testing the deployed app

One command walks a booking and a kitchen order through the deployment and checks every response along the way:

```sh
AWS_PROFILE=sandbox AWS_REGION=us-west-2 scripts/smoke-test.sh
```

It takes under a minute and needs `aws`, `jq`, `curl` and `openssl`. `AWS_REGION` defaults to `us-west-2`.

- It reads the `ReServed-Api` outputs, then creates or refreshes two test users, `smoke-diner@reserved.test` (`diners`) and `smoke-staff@reserved.test` (`restaurants`, with a fixed test restaurant id), Each run sets a fresh random password and enables them; on exit, pass or fail, it disables both again, so they can't sign in between runs.
- It checks that an unauthenticated request is rejected, sets up a restaurant with two tables, reads tomorrow's availability, books a table and retries the booking with the same `Idempotency-Key`, cancels it, places a kitchen order and waits up to 60 seconds for the worker to ticket it.
- On failure it prints the step and the API's error. It never prints tokens or passwords.
- The booking is cancelled at the end, so no reminder email is expected to arrive; the `.test` addresses aren't SES-verified anyway.

To make the calls by hand, follow the script: each step is a plain `curl`.

## What it costs to run

These are **rough monthly estimates in `us-west-2`**, at on-demand list prices, ignoring the free tier. Prices change, so check the [AWS Pricing Calculator](https://calculator.aws/) before relying on them.

### Idle: deployed with no traffic, about $125–135/month

Unlike a serverless workload, most of this bills by the hour whether or not anyone books a table.

| Item | Cost |
|---|---|
| Fargate ARM64: 2 api tasks (0.5 vCPU, 1 GB) and 1 worker (0.25 vCPU, 0.5 GB) | ~$36 |
| NAT gateway, 1 (hourly, plus its public IPv4 address) | ~$33 + ~$4 |
| ElastiCache Valkey, 2 × cache.t4g.micro | ~$19 |
| Application Load Balancer (hourly, minimum LCUs) | ~$16–18 |
| RDS PostgreSQL db.t4g.micro and 20 GB of storage | ~$12 + ~$2.50 |
| CloudWatch: Container Insights metrics, 6 alarms, logs and flow logs at low volume | ~$3–5 |
| Secrets Manager, 2 secrets | ~$0.80 |
| ECR image storage, S3, SQS long polling, the rotation Lambda | <$1 |
| API Gateway HTTP API, VPC Link, SES, Cognito (Essentials, under 10k MAUs) | $0 (no requests) |

### Busy: about $210–240/month

This assumes 10,000 bookings a day (≈300k a month), each with a few availability reads, plus 20,000 kitchen orders a day: roughly 3M API requests a month.

| Item | Cost |
|---|---|
| Fargate: the api averaging 4 tasks, plus the worker | ~$65 |
| NAT gateway (hourly, IPv4 and ~50 GB processed: image pulls and AWS API calls) | ~$40 |
| SES (one reminder per booking, ≈300k emails) | ~$30 |
| ALB (hourly plus LCUs) | ~$22–25 |
| ElastiCache Valkey, 2 nodes | ~$19 |
| RDS (instance, storage, backup storage) | ~$15–17 |
| CloudWatch Logs ingestion (app, access and flow logs, ~20 GB) | ~$10–15 |
| API Gateway HTTP API (~3M requests) | ~$3 |
| CloudWatch metrics and alarms, Secrets Manager, SQS, S3 | ~$5 |
| **Total** | **~$210–240** |

Cost is driven by the always-on pieces: tasks, NAT, the load balancer and the cache. The first levers are VPC interface endpoints in place of NAT traffic, Fargate Spot for the worker, and fewer api tasks off-peak.

## Tearing down

```sh
npx -y aws-cdk@2.1149.0 destroy --all -c senderEmail=you@example.com
```

Some resources are retained on purpose: a final snapshot of the Postgres database, the covers report bucket, the Cognito user pool (which also has deletion protection on) and the CloudWatch log groups. Delete them by hand in the console once you're sure; turn off the user pool's deletion protection first.

## Regenerating the diagram

The diagram needs [Graphviz](https://graphviz.org/) (`brew install graphviz`).

```sh
uv run --with diagrams python docs/architecture.py
```

## Contributing

Conventional Commits, one logical change per commit. Review each change with
[lgtmaybe](https://lgtmaybe.coles.codes/) before committing; `.lgtmaybe.yml` sets the
reviewer to Bedrock `global.openai.gpt-5.6-sol`:

```sh
git add -A && lgtmaybe review --uncommitted --format agent
```
