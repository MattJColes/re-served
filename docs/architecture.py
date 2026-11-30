"""Renders docs/architecture.png.

Run from the repo root (needs Graphviz):
    uv run --with diagrams python docs/architecture.py
"""

from diagrams import Cluster, Diagram, Edge
from diagrams.aws.compute import Fargate, Lambda
from diagrams.aws.database import ElastiCache, RDSPostgresqlInstance
from diagrams.aws.engagement import SimpleEmailServiceSes
from diagrams.aws.integration import (
    Eventbridge,
    SimpleNotificationServiceSns,
    SimpleQueueServiceSqs,
)
from diagrams.aws.management import Cloudwatch
from diagrams.aws.mobile import APIGateway
from diagrams.aws.network import ElbApplicationLoadBalancer, NATGateway
from diagrams.aws.security import Cognito, SecretsManager
from diagrams.aws.storage import SimpleStorageServiceS3
from diagrams.onprem.client import Users

graph_attr = {
    "fontsize": "20",
    "pad": "0.5",
    "nodesep": "0.6",
    "ranksep": "1.2",
    "splines": "spline",
}

with Diagram(
    "re-served",
    filename="docs/architecture",
    show=False,
    direction="LR",
    graph_attr=graph_attr,
):
    diners = Users("Diners")
    staff = Users("Restaurant staff")

    with Cluster("Data: identity"):
        cognito = Cognito("User pool\ndiners / restaurants")
        pre_token = Lambda("PreTokenGeneration")
        cognito >> Edge(style="dotted") >> pre_token

    http_api = APIGateway("HTTP API\nJWT on every route")

    with Cluster("VPC (2 AZs)"):
        with Cluster("Public subnets"):
            nat = NATGateway("NAT gateway")

        with Cluster("Private subnets"):
            alb = ElbApplicationLoadBalancer("Internal ALB")
            api = Fargate("api\nFastAPI")
            worker = Fargate("worker\nSQS consumer")

        with Cluster("Isolated subnets"):
            db = RDSPostgresqlInstance("Postgres\nbookings, orders")
            cache = ElastiCache("Valkey\navailability cache")

    with Cluster("Worker"):
        queue = SimpleQueueServiceSqs("Work queue")
        schedule = Eventbridge("Nightly schedule\n02:00 UTC")
        reports = SimpleStorageServiceS3("Covers reports\n(private)")
        ses = SimpleEmailServiceSes("SES reminders")

    secrets = SecretsManager("DB credentials\nValkey AUTH token")
    alarms = Cloudwatch("Alarms")
    topic = SimpleNotificationServiceSns("Alarm topic")

    [diners, staff] >> http_api
    cognito >> Edge(style="dotted", label="JWT") >> http_api
    http_api >> Edge(label="VPC Link") >> alb >> api
    api >> Edge(label="TLS") >> db
    api >> Edge(label="TLS + AUTH") >> cache
    api >> Edge(label="KitchenOrder,\nBookingReminder", color="darkorange") >> queue
    schedule >> Edge(label="CoversReport", color="darkorange") >> queue
    queue >> worker
    worker >> Edge(label="TLS") >> db
    worker >> [reports, ses]
    worker >> Edge(style="dashed", label="diner email") >> cognito
    secrets >> Edge(style="dotted", label="ECS secrets") >> [api, worker]
    api >> Edge(style="dashed") >> nat
    worker >> Edge(style="dashed", label="AWS APIs") >> nat
    ses >> Edge(style="dashed") >> diners
    alarms >> topic
