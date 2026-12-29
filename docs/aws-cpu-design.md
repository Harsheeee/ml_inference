# AWS CPU worker design

[System architecture](architecture.md) · [API example](API.md#try-the-remote-cpu-queue) · [Operator guide](#operator-guide)

## Verified deployment

On 28 December 2026, a single On-Demand `t3.small` in `ap-south-1` enrolled over HTTPS and completed `demo/cpu-double` with R2 disabled. Input `[3,-7,0.5]` produced `[6,-14,1]`. Cleanup found no remaining project instances or volumes, removed the schedule and destroyed the Terraform resources. This check covered correctness and cleanup. End-to-end AWS API performance and final billed cost remain unmeasured.

On 29 December, two separate tests measured the [ONNX engine on EC2](../benchmarks/aws_cpu_engine.md) and verified [six runtimes using R2](../benchmarks/aws_r2_smoke.md). The latter used an isolated replay environment. Keep `cpu.remote` registrations on ONNX.

### If the temporary tunnel fails

If the temporary hostname returns `NXDOMAIN`, the controller cannot verify the relay. Check name resolution and the HTTPS readiness probe before launching. The December API benchmark encountered repeated DNS failures. A successful direct EC2 replay does not test this network path. If a launch fails after submission, check for queued work and follow the cleanup steps below.

## Scope and cost decisions

Demonstrate distributed inference with the existing laptop control plane, local RTX 2050 and one disposable EC2 CPU worker. A fresh checkout must support tests without an AWS account. No always-on compute, GPU quota, account upgrade, NAT gateway, load balancer, managed queue, S3 bucket or reserved IP is required.

Use Mumbai by default. Start with Linux x86-64 `t3.small` in standard CPU credit mode for short demonstrations. This trades sustained throughput for lower cost. Allow `c7i-flex.large` only when selected explicitly for more RAM and sustained CPU work. Both appear on the [EC2 Free Tier list](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-free-tier-usage.html). Check eligibility in the selected account and region before launch. A Free Tier label does not establish the user's remaining credit or guarantee zero cost.

Each manually armed run may start **one** instance with a ten-minute termination target. An empty queue never starts EC2. End the session after one minute without work. The operator must explicitly start another run after failure or termination. No replacement loop, fallback instance type or recurring schedule. Estimate a full run with (compute hourly price + public IPv4 hourly price + 8 GiB gp3 monthly price / 730) / 6, plus any applicable transfer, scheduler and tax charges. A billing alert is not a spending cap.

## Data flow

1. Submit a prediction to `demo/cpu-double` or a ready model registered on `cpu.remote`. The registry resolves a single tier. Local GPU and existing remote GPU traffic keep their own queues.
2. The Go broker publishes with routing key `infer.cpu.remote` to queue `cpu.remote`. A local Boto3 controller watches queue depth and worker heartbeats in the private metrics endpoint. Cold starts require offline queueing. Clients use the existing job ID polling interface.
3. Terraform prepares an outbound-only security group in a default VPC and a tag-scoped EventBridge Scheduler role. Terraform never manages running instances, access keys or enrollment codes. The controller verifies the selected account, subnet, instance type and public Ubuntu 24.04 image. It refuses duplicate launches and checks permissions before requesting compute.
4. A transient worker-only HTTPS relay on the laptop issues a single-use enrollment code. EC2 user data contains the short-lived code, relay origin and compressed allowlisted worker source. It contains no laptop .env, permanent worker secret, AWS credentials, database credentials or R2 keys. No inbound ports or instance profile are required.
5. Cloud-init creates a Python virtual environment and installs the CPU build of ONNX Runtime. The unprivileged worker self-tests, heartbeats, pulls batches and renews leases. The relay pins the CPU tier. Only assigned model versions can request temporary download URLs. The synthetic demo needs no R2 requests.
6. Results, retries, stale completions, dead letters and owner analytics follow the existing paths. Expired jobs return to their original tier. A lost worker can leave queued work until the next manually armed run. Prometheus reports the CPU queue and live workers separately from GPU utilization.

## Cleanup and failure modes

Set shutdown behavior to terminate and delete the encrypted root volume on termination. Schedule guest shutdown before installing packages. Immediately after receiving an instance ID, create a one-time [EventBridge Scheduler target](https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-targets-universal.html) for EC2 termination. On scheduling failure, bootstrap timeout, loss of the tunnel, idle timeout, normal exit or interruption, request termination from the controller and check the final state. Leave the schedule as a backup until termination succeeds. A crash between launch and schedule creation, an AWS outage or missing permissions can still require manual cleanup. Keep a tagged-instance status and cleanup command available.

Only an explicitly enabled launch command may start EC2. Use named AWS profiles with temporary credentials. Refuse to switch to a paid plan or bypass missing service permissions. Do not expose the full API via the worker tunnel. The laptop and its network must remain online during a run.

## Acceptance checks

- Exercise CPU inference locally with the same Python worker, including the preflight, relay, real broker, polling and lease lifecycle. Check that a CPU heartbeat never satisfies GPU admission.
- Validate Terraform and use simulated AWS calls for idle queues, eligibility, duplicate instances, automatic termination and errors. Inspect the bootstrap payload for secrets and size.
- When AWS access is configured, use one synthetic prediction first. Confirm the expected output, zero new R2 operations, no surviving EC2 instance or root volume and record the actual credit change when billing data arrives. Publish cloud timings only after measuring them.

## Operator guide

### 1. Prove the path offline

Run from the repository root on Linux. The default command generates the payload in memory. It never calls AWS. The isolated suite uses a temporary TLS listener, disposable Docker services and a real ONNX prediction. To use the exact EC2 dependencies in that test, create a separate virtual environment.

```bash
.venv/bin/python -m pip install -r requirements-aws.txt
.venv/bin/python aws_worker.py plan
.venv/bin/python -m unittest test_aws_worker
python3.12 -m venv /tmp/inference-cpu
/tmp/inference-cpu/bin/python -m pip install -r infra/aws-cpu/requirements.txt
TEST_CPU_PYTHON=/tmp/inference-cpu/bin/python .venv/bin/python tests/run.py
```

Install the regular test dependencies first as described in the [README](../README.md#try-the-tests-without-cloud-credentials). Existing installations need [migration 007](../db/007_model_inputs.sql) before restarting the API, including installations with migration 006. It retains the remote CPU tier and adds versioned input schemas. New installations use `provision.py`. EC2 serves ONNX only. Test enrollment offline with `.venv/bin/python -m unittest -v worker.test_enroll`.

### 2. Prepare a named profile and infrastructure

Use Terraform 1.6+ and AWS CLI 2.32+ with a named temporary-credential profile. Keep permanent AWS keys out of the application, guest and repository. The example uses [browser sign-in](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sign-in.html) with an existing least-privilege identity. Stay on the Free Plan. [AWS account plan rules](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html) list joining AWS Organizations as an automatic upgrade trigger. Skip any setup that requires upgrading.

```bash
source .venv/bin/activate
aws login --profile ml-inference --region ap-south-1
export AWS_PROFILE=ml-inference
export TF_VAR_account_id=$(aws sts get-caller-identity --query Account --output text)
export TF_VAR_region=ap-south-1
terraform -chdir=infra/aws-cpu init
terraform -chdir=infra/aws-cpu validate
terraform -chdir=infra/aws-cpu plan
```

Check that the account is on the Free Plan, the region has a default VPC with a public default subnet, and the services are available. Review the plan before applying it. Terraform creates one security group, one scheduler role and an inline policy. It launches no compute. Keep local state for cleanup. If the account cannot use a required service, continue with the offline test.

The provisioning identity needs permission to read VPC metadata and manage these security group and IAM resources. The runtime profile needs STS identity, Free Tier plan read access, EC2 Describe access, RunInstances, CreateTags and TerminateInstances, plus scheduler:GetScheduleGroup, scheduler:CreateSchedule and iam:PassRole for the termination role. Limit RunInstances to the chosen instance type, subnet, security group, AMI and tagged resources. Restrict termination to the project tag. No instance role is attached.

Set the following in the laptop's private `.env`. Match the profile, account and region used for Terraform.

```dotenv
AWS_CPU_ENABLED=false
AWS_PROFILE=ml-inference
AWS_ACCOUNT_ID=replace-with-12-digit-account-id
AWS_REGION=ap-south-1
AWS_CPU_TYPE=t3.small
REQUIRE_ONLINE_WORKER=false
R2_ENABLED=false
```

```bash
terraform -chdir=infra/aws-cpu apply
.venv/bin/python aws_worker.py check
```

The check calls [GetAccountPlanState](https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_freetier_GetAccountPlanState.html), requires over USD 20 remaining and more than one hour before expiry, checks instance and image eligibility, and makes an EC2 DryRun request. The threshold is a reserve check, not a spend cap. Check regional rates and outstanding charges separately. A DryRun cannot guarantee capacity or that Scheduler will accept the termination request.

### 3. Run one short session

Keep the API and port 9108 metrics listener running locally. Install [cloudflared](https://github.com/cloudflare/cloudflared/releases) for your platform as an executable at `.venv/bin/cloudflared`. Install curl for the DNS fallback. Set `AWS_CPU_ENABLED=true` only when ready to spend credits. Choose **one** command.

- `.venv/bin/python aws_worker.py smoke` requires an empty CPU queue, no remote leases and disabled R2. It submits one in-memory demo, checks that `[3,-7,0.5]` returns `[6,-14,1]` and immediately requests termination. This is the recommended first cloud run.
- `.venv/bin/python aws_worker.py run` waits up to 60 seconds for queued work. In a second terminal, follow the [API guide](API.md) with `demo/cpu-double`. A registered model must specify `hardware_tier: cpu.remote` and have accessible weights. The controller stops after 60 seconds with an empty CPU queue and no remote leases. Concurrent T4 leases can delay that idle check until the session deadline.

Only run one controller on one laptop. The file lock is local and AWS inventory can be eventually consistent. A failed launch may leave a demo queued. Drain it with `CONTROL_URL=http://127.0.0.1:8000 WORKER_TIER=cpu.remote WORKER_MINUTES=1 .venv/bin/python -m worker.remote` using the local development environment. No EC2 instance is needed for this command.

### 4. Confirm cleanup

Reset `AWS_CPU_ENABLED=false`. Check `.venv/bin/python aws_worker.py status` for an empty list. If needed run `.venv/bin/python aws_worker.py terminate --id i-...` with the exact tagged ID. Review EC2 instances and volumes tagged `Project=ml-inference-cpu` in the selected region, especially after a timeout. Terminate any leftover worker and check that its root volume disappears. A stopped instance may retain billable storage. The one-time termination schedule deletes itself after execution. Once the instance and schedule are gone, use `terraform -chdir=infra/aws-cpu destroy` to remove the supporting resources.

The controller allows five minutes for the first heartbeat. The guest schedules shutdown nine minutes after bootstrap starts. The ten-minute AWS deadline is a fallback. Scheduler has minute-level precision and can retry. If boot or IAM configuration fails, always verify the final state in EC2.
