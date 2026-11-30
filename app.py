"""CDK composition root: wires the four stacks, creates no resources."""

import os

import aws_cdk as cdk

from infra.api import ApiStack
from infra.data import DataStack
from infra.network import NetworkStack
from infra.worker import WorkerStack

app = cdk.App()
env = cdk.Environment(
    account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
    region=os.environ.get("CDK_DEFAULT_REGION", "us-west-2"),
)
# SES-verified From address: -c senderEmail=you@example.com
sender_email = app.node.try_get_context("senderEmail") or "reminders@example.com"

network = NetworkStack(app, "ReServed-Network", env=env)
data = DataStack(app, "ReServed-Data", env=env, vpc=network.vpc, alarm_topic=network.alarm_topic)
worker = WorkerStack(
    app,
    "ReServed-Worker",
    env=env,
    vpc=network.vpc,
    db_instance=data.db_instance,
    db_secret=data.db_secret,
    user_pool=data.user_pool,
    sender_email=sender_email,
    alarm_topic=network.alarm_topic,
)
ApiStack(
    app,
    "ReServed-Api",
    env=env,
    vpc=network.vpc,
    db_instance=data.db_instance,
    db_secret=data.db_secret,
    redis_endpoint=data.redis_endpoint,
    redis_port=data.redis_port,
    redis_auth_secret=data.redis_auth_secret,
    redis_security_group=data.redis_security_group,
    queue=worker.queue,
    user_pool=data.user_pool,
    alarm_topic=network.alarm_topic,
)

app.synth()
