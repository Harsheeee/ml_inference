"""Exercise the deployment and cleanup contract without credentials or API calls."""
from datetime import datetime, timedelta, timezone
import io
import json
import os
import subprocess
import unittest
from unittest.mock import Mock, patch
import zipfile

import botocore.session
from botocore.exceptions import ClientError
from botocore.validate import validate_parameters

import aws_worker as aws


ACCOUNT = "123456789012"
INSTANCE = "i-0123456789abcdef0"
ORIGIN = "https://example.trycloudflare.com"
CODE = "a"*43
BUSY = aws.Traffic(1, 0, 0)
IDLE = aws.Traffic(0, 0, 0)


def plan():
    return dict(accountId=ACCOUNT, accountPlanType="FREE", accountPlanStatus="ACTIVE",
                accountPlanRemainingCredits={"unit": "USD", "amount": 75},
                accountPlanExpirationDate=datetime.now(timezone.utc)+timedelta(days=3))


class ControllerTest(unittest.TestCase):
    def setUp(self):
        self.controller = c = aws.AWS.__new__(aws.AWS)
        c.account, c.region, c.kind = ACCOUNT, "ap-south-1", "t3.small"
        c.ec2, c.scheduler, c.free = Mock(), Mock(), Mock()
        c.instances = Mock(return_value=[])
        c.free.get_account_plan_state.return_value = plan()
        c.ec2.describe_instance_types.return_value = {"InstanceTypes": [{"FreeTierEligible": True}]}
        c.ec2.describe_security_groups.return_value = {
            "SecurityGroups": [dict(IpPermissions=[], VpcId="vpc-test", Tags=[aws.TAG])]}
        c.ec2.describe_subnets.return_value = {
            "Subnets": [dict(AvailabilityZone="ap-south-1a", SubnetId="subnet-test")]}
        c.ec2.describe_instance_type_offerings.return_value = {
            "InstanceTypeOfferings": [dict(Location="ap-south-1a")]}
        c.ec2.describe_images.return_value = {
            "Images": [dict(CreationDate="2026", RootDeviceName="/dev/sda1", ImageId="ami-test")]}
        c.ec2.run_instances.side_effect = [
            ClientError({"Error": {"Code": "DryRunOperation"}}, "RunInstances"),
            {"Instances": [{"InstanceId": INSTANCE}]}]
        self.enterContext(patch("aws_worker.subprocess.check_output", return_value=json.dumps(
            dict(region=c.region, account_id=ACCOUNT, group="sg-test",
                 role=f"arn:aws:iam::{ACCOUNT}:role/expiry"))))
        self.proc = Mock()
        self.proc.poll.return_value = None

    def test_free_plan_guards(self):
        aws.check_plan(plan(), ACCOUNT)
        for changes in [dict(accountId="wrong"), dict(accountPlanType="PAID"),
                        dict(accountPlanStatus="EXPIRED"), dict(accountPlanRemainingCredits=None),
                        dict(accountPlanRemainingCredits={"unit": "USD", "amount": 20}),
                        dict(accountPlanExpirationDate=datetime.now(timezone.utc))]:
            with self.assertRaises(RuntimeError):
                aws.check_plan(dict(plan(), **changes), ACCOUNT)

    @patch("aws_worker.AWS")
    @patch("aws_worker.dotenv_values", return_value={})
    @patch("sys.argv", ["aws_worker.py", "run"])
    def test_launch_disabled(self, _, client):
        with self.assertRaises(SystemExit):
            aws.main()
        client.assert_not_called()

    def test_bootstrap(self):
        with patch.dict(os.environ, WORKER_SECRET="never-copy-secret", API_KEY="test-private-key"):
            script = aws.bootstrap(ORIGIN, CODE)
        self.assertLess(len(script), 16384)
        self.assertNotIn("never-copy-secret", script)
        self.assertIn("poweroff", script)
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)
        with zipfile.ZipFile(io.BytesIO(aws.bundle())) as z:
            self.assertEqual(set(z.namelist()), {"worker/__init__.py", "worker/fixture.py",
                             "worker/engine.py", "worker/remote.py", "worker/enroll.py", "requirements.txt"})
        with self.assertRaises(ValueError):
            aws.bootstrap(ORIGIN+";exit", CODE)

    def test_ineligible_and_duplicate(self):
        c = self.controller
        c.ec2.describe_instance_types.return_value = {"InstanceTypes": [{"FreeTierEligible": False}]}
        with self.assertRaises(RuntimeError):
            c.preflight()
        c.instances.return_value = [INSTANCE]
        with self.assertRaises(RuntimeError):
            c.preflight()
        c.ec2.run_instances.assert_not_called()

    @patch("aws_worker.traffic", return_value=IDLE)
    def test_empty_queue_after_preflight(self, _):
        c = self.controller
        c.run(c.preflight(), ORIGIN, CODE, self.proc)
        self.assertEqual(c.ec2.run_instances.call_count, 1)
        self.assertTrue(c.ec2.run_instances.call_args.kwargs["DryRun"])

    @patch("aws_worker.monitor")
    @patch("aws_worker.traffic", return_value=BUSY)
    def test_launch_and_cleanup(self, _, monitor):
        c = self.controller
        c.run(c.preflight(), ORIGIN, CODE, self.proc)
        launch = c.ec2.run_instances.call_args.kwargs
        self.assertEqual(launch["MaxCount"], 1)
        self.assertEqual(launch["InstanceInitiatedShutdownBehavior"], "terminate")
        self.assertEqual(launch["CreditSpecification"]["CpuCredits"], "standard")
        self.assertTrue(launch["BlockDeviceMappings"][0]["Ebs"]["DeleteOnTermination"])
        self.assertNotIn("IamInstanceProfile", launch)
        schedule = c.scheduler.create_schedule.call_args.kwargs
        target = schedule["Target"]
        self.assertEqual(json.loads(target["Input"]), {"InstanceIds": [INSTANCE]})
        self.assertTrue(target["Arn"].endswith("ec2:terminateInstances"))
        session = botocore.session.get_session()
        for service, op, args in [("ec2", "RunInstances", launch),
                                  ("scheduler", "CreateSchedule", schedule)]:
            validate_parameters(args, session.get_service_model(service).operation_model(op).input_shape)
        monitor.assert_called_once()
        c.ec2.terminate_instances.assert_called_once_with(InstanceIds=[INSTANCE])
        c.ec2.get_waiter.return_value.wait.assert_called_once()

    @patch("aws_worker.traffic", return_value=BUSY)
    def test_cleanup_if_scheduler_denied(self, _):
        c = self.controller
        c.scheduler.create_schedule.side_effect = PermissionError()
        with self.assertRaises(PermissionError):
            c.run(c.preflight(), ORIGIN, CODE, self.proc)
        c.ec2.terminate_instances.assert_called_once_with(InstanceIds=[INSTANCE])

    @patch("aws_worker.traffic", return_value=BUSY)
    def test_lost_launch_response(self, _):
        c = self.controller
        options = c.preflight()
        c.instances.side_effect = [[], [INSTANCE]]
        c.ec2.run_instances.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            c.run(options, ORIGIN, CODE, self.proc)
        self.assertEqual(c.instances.call_args.args[0], c.ec2.run_instances.call_args.kwargs["ClientToken"])
        c.ec2.terminate_instances.assert_called_once_with(InstanceIds=[INSTANCE])

    @patch("aws_worker.time.sleep")
    @patch("aws_worker.time.monotonic", side_effect=[0, 1, 50, 51, 54, 55, 115, 116])
    @patch("aws_worker.traffic")
    def test_idle_clock_restarts_after_active_lease(self, traffic, _, sleep):
        idle = aws.Traffic(0, 1, 0)
        traffic.side_effect = [idle, aws.Traffic(0, 1, 1), idle, idle]
        aws.monitor(self.proc, 0)
        self.assertEqual(sleep.call_count, 3)

    @patch("aws_worker.time.monotonic", side_effect=[300, 301])
    @patch("aws_worker.traffic", return_value=BUSY)
    def test_boot_timeout(self, *_):
        with self.assertRaises(RuntimeError):
            aws.monitor(self.proc, 0)

    @patch("aws_worker.time.sleep")
    @patch("aws_worker.time.monotonic", return_value=0)
    @patch("aws_worker.requests.get")
    @patch("aws_worker.requests.post")
    @patch("aws_worker.traffic")
    def test_smoke_terminates_on_result(self, traffic, post, get, clock, sleep):
        traffic.side_effect = [IDLE, BUSY, aws.Traffic(0, 1, 0)]
        post.return_value.status_code = 202
        post.return_value.json.return_value = {"job_id": "a"*32}
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"status": "completed", "result": [6, -14, 1]}
        env = {"API_KEY": "demo-key", "R2_ENABLED": "false"}
        c = self.controller
        c.run(c.preflight(), ORIGIN, CODE, self.proc, env)
        self.assertIn("demo/cpu-double", post.call_args.args[0])
        self.assertNotIn("demo-key", c.ec2.run_instances.call_args.kwargs["UserData"])
        sleep.assert_not_called()
        c.ec2.terminate_instances.assert_called_once_with(InstanceIds=[INSTANCE])

    @patch("aws_worker.requests.get")
    def test_metrics_selects_cpu_queue(self, get):
        get.return_value.text = ('inference_workers{tier="gpu.t4"} 1\n'
                                 'inference_workers{tier="cpu.remote"} 0\n'
                                 'inference_queue_ready{queue="cpu.remote"} 1\n'
                                 'inference_leases 0\n')
        self.assertEqual(aws.traffic(), BUSY)

    @patch("aws_worker.time.sleep")
    @patch("aws_worker.time.monotonic", side_effect=[0, 1, 62])
    @patch("aws_worker.traffic", return_value=IDLE)
    def test_scale_from_zero_only_with_work(self, *_):
        self.assertFalse(aws.wait_for_work())
