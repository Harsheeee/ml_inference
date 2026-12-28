"""One opt-in CPU inference session, with zero instances between runs."""
import argparse
import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import io
import json
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import time
import zipfile

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import dotenv_values
import requests

from worker.transport import relay, tunnel

INFRA = Path("infra/aws-cpu")
PROJECT = "ml-inference-cpu"
TYPES = ("t3.small", "c7i-flex.large")
TTL = 600
IDLE = 60
BOOT = 300
RESERVE = 20
TAG = {"Key": "Project", "Value": PROJECT}


def bundle():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in ("__init__", "fixture", "engine", "remote", "enroll"):
            archive.write(f"worker/{name}.py")
        archive.write(INFRA/"requirements.txt", "requirements.txt")
    return data.getvalue()


def bootstrap(origin, ticket):
    if not re.fullmatch(r"https://[a-z0-9-]+\.trycloudflare\.com", origin):
        raise ValueError("Expected a verified temporary HTTPS tunnel")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", ticket):
        raise ValueError("Invalid enrollment code")
    text = (INFRA/"bootstrap.sh").read_text()
    text = text.replace("__ARCHIVE__", base64.b64encode(bundle()).decode())
    text = text.replace("__ORIGIN__", origin).replace("__TICKET__", ticket)
    if len(text.encode()) > 16384:
        raise ValueError("EC2 user data exceeds 16 KiB")
    return text


@dataclass(frozen=True)
class Traffic:
    queued: int
    workers: int
    leases: int


def traffic():
    response = requests.get("http://127.0.0.1:9108/metrics", timeout=6)
    response.raise_for_status()
    samples = dict(line.split()[:2] for line in response.text.splitlines()
                   if line.startswith("inference_"))
    return Traffic(int(samples['inference_queue_ready{queue="cpu.remote"}']),
                   int(samples['inference_workers{tier="cpu.remote"}']),
                   int(samples["inference_leases"]))


def wait_for_work():
    deadline = time.monotonic()+60
    while time.monotonic() < deadline:
        state = traffic()
        if state.workers:
            raise RuntimeError("CPU worker already online")
        if state.queued:
            return True
        time.sleep(3)
    return False


API = "http://127.0.0.1:8000/v1/"


def submit_demo(env):
    state = traffic()
    if state.queued or state.workers or state.leases or env.get("R2_ENABLED") != "false":
        raise RuntimeError("Smoke requires an idle CPU tier, no remote leases and R2 disabled")
    headers = {"Authorization": "Bearer "+env["API_KEY"]}
    response = requests.post(API+"models/demo/cpu-double/predict", headers=headers,
                             json={"inputs": [3, -7, 0.5]}, timeout=10, allow_redirects=False)
    if response.status_code != 202:
        raise RuntimeError(f"Demo rejected with {response.status_code}. Check offline queueing and API key.")
    job = response.json()["job_id"]
    if not re.fullmatch(r"[a-f0-9]{32}", job):
        raise RuntimeError("Invalid job ID")
    print("Demo job", job, flush=True)

    def completed():
        reply = requests.get(API+"jobs/"+job, headers=headers, timeout=5, allow_redirects=False)
        if reply.status_code != 200:
            raise RuntimeError("Cannot retrieve demo result")
        record = reply.json()
        if record.get("status") in ("queued", "processing"):
            return False
        if record.get("status") != "completed" or record.get("result") != [6, -14, 1]:
            raise RuntimeError("Incorrect demo result")
        print("Verified demo/cpu-double", flush=True)
        return True

    return completed


def monitor(proc, started, completed=None):
    ready = False
    idle_since = None
    while time.monotonic()-started < TTL:
        if proc.poll() is not None:
            raise RuntimeError("Worker tunnel closed")
        state = traffic()
        now = time.monotonic()
        if not state.workers:
            if ready or now-started >= BOOT:
                raise RuntimeError("CPU worker unavailable")
        else:
            if not ready:
                print("CPU worker online", flush=True)
            ready = True
            if completed and completed():
                return
            if state.queued or state.leases:
                idle_since = None
            elif idle_since is None:
                idle_since = now
            elif now-idle_since >= IDLE:
                if completed:
                    raise RuntimeError("Timed out waiting for the demo result")
                return
        time.sleep(5)
    if completed:
        raise RuntimeError("Deadline reached before the demo completed")


def check_plan(plan, account):
    credit = plan.get("accountPlanRemainingCredits") or {}
    if (plan.get("accountId") != account or plan.get("accountPlanType") != "FREE"
            or plan.get("accountPlanStatus") != "ACTIVE" or credit.get("unit") != "USD"
            or not credit.get("amount", 0) > RESERVE
            or not plan.get("accountPlanExpirationDate")
            or plan["accountPlanExpirationDate"] <= datetime.now(timezone.utc)+timedelta(hours=1)):
        raise RuntimeError("Require an active Free Plan, over $20 remaining and at least an hour left")


def filters(**kwargs):
    return [{"Name": key, "Values": [value]} for key, value in kwargs.items()]


class AWS:
    def __init__(self, env):
        self.account = env.get("AWS_ACCOUNT_ID", "")
        if not re.fullmatch("[0-9]{12}", self.account):
            raise ValueError("Set AWS_ACCOUNT_ID in .env")
        self.region = env.get("AWS_REGION", "ap-south-1")
        self.kind = env.get("AWS_CPU_TYPE", TYPES[0])
        session = boto3.Session(profile_name=env.get("AWS_PROFILE") or "ml-inference",
                                region_name=self.region)
        conf = Config(connect_timeout=4, read_timeout=10, retries={"total_max_attempts": 3})
        if session.client("sts", config=conf).get_caller_identity()["Account"] != self.account:
            raise RuntimeError("AWS profile and account do not match")
        self.ec2 = session.client("ec2", config=conf)
        self.scheduler = session.client("scheduler", config=conf)
        self.free = session.client("freetier", region_name="us-east-1", config=conf)

    def instances(self, client_token=None):
        query = filters(**{"tag:Project": PROJECT})
        query.append({"Name": "instance-state-name",
                      "Values": ["pending", "running", "stopping", "stopped", "shutting-down"]})
        if client_token:
            query += filters(**{"client-token": client_token})
        pages = self.ec2.get_paginator("describe_instances").paginate(Filters=query)
        return [i["InstanceId"] for page in pages for r in page["Reservations"] for i in r["Instances"]]

    def preflight(self):
        if self.kind not in TYPES or self.instances():
            raise RuntimeError("Unsupported type or existing tagged instance")
        check_plan(self.free.get_account_plan_state(), self.account)
        info, = self.ec2.describe_instance_types(InstanceTypes=[self.kind])["InstanceTypes"]
        if not info.get("FreeTierEligible"):
            raise RuntimeError("Instance type is not Free Tier eligible")
        local_tf = Path(sys.executable).with_name("terraform")
        infra = json.loads(subprocess.check_output(
            [str(local_tf) if local_tf.is_file() else "terraform", "-chdir="+str(INFRA), "output", "-json", "worker"], timeout=20))
        if (infra["account_id"], infra["region"]) != (self.account, self.region):
            raise RuntimeError("Terraform account or region mismatch")
        self.role = infra["role"]
        group, = self.ec2.describe_security_groups(GroupIds=[infra["group"]])["SecurityGroups"]
        if group["IpPermissions"] or TAG not in group.get("Tags", []):
            raise RuntimeError("Expected worker security group with no inbound rules")
        subnets = self.ec2.describe_subnets(Filters=filters(**{
            "vpc-id": group["VpcId"], "state": "available", "default-for-az": "true"}))["Subnets"]
        zones = self.ec2.describe_instance_type_offerings(
            LocationType="availability-zone",
            Filters=filters(**{"instance-type": self.kind}))["InstanceTypeOfferings"]
        supported = {z["Location"] for z in zones}
        subnet = next((s["SubnetId"] for s in subnets if s["AvailabilityZone"] in supported), None)
        if not subnet:
            raise RuntimeError("No default subnet offering this instance type")
        images = self.ec2.describe_images(Owners=["099720109477"], Filters=filters(**{
            "name": "ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*",
            "state": "available", "free-tier-eligible": "true"}))["Images"]
        if not images:
            raise RuntimeError("No eligible Canonical Ubuntu 24.04 AMI")
        image = max(images, key=lambda i: i["CreationDate"])
        options = dict(
            ImageId=image["ImageId"], InstanceType=self.kind, MinCount=1, MaxCount=1,
            InstanceInitiatedShutdownBehavior="terminate",
            MetadataOptions={"HttpTokens": "required", "HttpPutResponseHopLimit": 1},
            NetworkInterfaces=[dict(DeviceIndex=0, AssociatePublicIpAddress=True, SubnetId=subnet,
                                    Groups=[infra["group"]], DeleteOnTermination=True)],
            BlockDeviceMappings=[dict(DeviceName=image["RootDeviceName"], Ebs=dict(
                VolumeType="gp3", VolumeSize=8, Encrypted=True, DeleteOnTermination=True))],
            TagSpecifications=[dict(ResourceType=t, Tags=[TAG]) for t in ("instance", "volume")])
        if self.kind == "t3.small":
            options["CreditSpecification"] = {"CpuCredits": "standard"}
        # Do not spend compute waiting to discover the scheduler is unavailable.
        self.scheduler.get_schedule_group(Name="default")
        try:
            self.ec2.run_instances(**options, DryRun=True)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "DryRunOperation":
                raise
        else:
            raise RuntimeError("EC2 did not confirm dry run")
        return options

    def schedule(self, instance, deadline):
        self.scheduler.create_schedule(
            Name=PROJECT+"-"+instance, ActionAfterCompletion="DELETE",
            ScheduleExpression=deadline.strftime("at(%Y-%m-%dT%H:%M:%S)"),
            ScheduleExpressionTimezone="UTC", FlexibleTimeWindow={"Mode": "OFF"},
            Target={"Arn": "arn:aws:scheduler:::aws-sdk:ec2:terminateInstances", "RoleArn": self.role,
                    "Input": json.dumps({"InstanceIds": [instance]}),
                    "RetryPolicy": {"MaximumEventAgeInSeconds": 180, "MaximumRetryAttempts": 2}})

    def terminate(self, instance):
        print("Terminating", instance, flush=True)
        self.ec2.terminate_instances(InstanceIds=[instance])
        self.ec2.get_waiter("instance_terminated").wait(
            InstanceIds=[instance], WaiterConfig={"Delay": 5, "MaxAttempts": 24})
        print("Terminated", instance, flush=True)

    def run(self, options, origin, ticket, proc, demo=None):
        data = bootstrap(origin, ticket)
        if self.instances() or proc.poll() is not None:
            raise RuntimeError("Duplicate worker or closed tunnel")
        completed = submit_demo(demo) if demo is not None else None
        state = traffic()
        if not state.queued or state.workers:
            if completed:
                raise RuntimeError("Queue changed before launch")
            return
        token = secrets.token_hex(24)
        started = time.monotonic()
        deadline = datetime.now(timezone.utc)+timedelta(seconds=TTL)
        instance = None
        try:
            result = self.ec2.run_instances(**options, UserData=data, ClientToken=token)
            instance = result["Instances"][0]["InstanceId"]
            print("Started", instance, flush=True)
            self.schedule(instance, deadline)
            monitor(proc, started, completed)
        finally:
            # RunInstances may have succeeded even when its response was lost.
            if instance:
                self.terminate(instance)
            else:
                for found in self.instances(token):
                    self.terminate(found)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["plan", "check", "run", "smoke", "status", "terminate"],
                        default="plan", nargs="?")
    parser.add_argument("--id", help="Exact tagged instance for manual cleanup")
    args = parser.parse_args()
    env = dotenv_values(".env")
    if args.action == "plan":
        size = len(bootstrap("https://example.trycloudflare.com", secrets.token_urlsafe(32)))
        print("Offline plan:", env.get("AWS_REGION", "ap-south-1"), env.get("AWS_CPU_TYPE", TYPES[0]),
              "one instance, 60s idle, 10m deadline,", size, "user-data bytes")
        return
    if args.action in ("run", "smoke") and env.get("AWS_CPU_ENABLED") != "true":
        raise SystemExit("AWS launch disabled. Read docs/aws-cpu-design.md first.")
    aws = AWS(env)
    if args.action == "status":
        print("Tagged instances:", aws.instances())
    elif args.action == "terminate":
        if args.id not in aws.instances():
            raise SystemExit("Specify --id of an existing project instance")
        aws.terminate(args.id)
    elif args.action == "check":
        aws.preflight()
        print("Read-only checks passed. Scheduler creation and boot require a live run.")
    else:
        with Path(__file__).open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.action == "run":
                print("Waiting up to 60 seconds for cpu.remote work", flush=True)
                if not wait_for_work():
                    print("Idle. No instance requested.")
                    return
            options = aws.preflight()
            with relay("cpu.remote") as (port, ticket), tunnel(port) as (origin, proc):
                aws.run(options, origin, ticket, proc, env if args.action == "smoke" else None)


if __name__ == "__main__":
    def interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)
    try:
        main()
    except ClientError as error:
        raise SystemExit("AWS request failed: "+error.response["Error"]["Code"]) from None
    except (BotoCoreError, OSError, RuntimeError, ValueError, subprocess.SubprocessError,
            requests.RequestException) as error:
        raise SystemExit(f"{type(error).__name__}: {error}") from None
