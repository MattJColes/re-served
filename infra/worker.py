"""ReServed-Worker: SQS-driven Fargate worker for reminders, tickets and reports."""

from aws_cdk import Duration, RemovalPolicy, Stack, TimeZone
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_iam as iam
from aws_cdk import aws_rds as rds
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as targets
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_ses as ses
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from infra.tasks import container_options, db_environment, db_secrets, service_image, writable_tmp


class WorkerStack(Stack):
    """SQS queue (with DLQ) consumed by a Fargate worker.

    The worker sends SES booking reminders, turns kitchen orders into tickets and, on an
    EventBridge schedule, writes the nightly covers report CSV to a private S3 bucket.
    Message bodies are the models in ``services.shared.messages``.

    Args:
        vpc, alarm_topic: from NetworkStack.
        db_instance, db_secret, user_pool: from DataStack.
        sender_email: SES-verified From address for reminders.

    Public attributes (the cross-stack contract):
        queue: work queue; the API stack grants itself ``grant_send_messages``.
        report_bucket: private, encrypted bucket for covers report CSVs.
    """

    queue: sqs.IQueue
    report_bucket: s3.IBucket

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        vpc: ec2.IVpc,
        db_instance: rds.IDatabaseInstance,
        db_secret: secretsmanager.ISecret,
        user_pool: cognito.IUserPool,
        sender_email: str,
        alarm_topic: sns.ITopic,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.queue = sqs.Queue(
            self,
            "Queue",
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
            visibility_timeout=Duration.seconds(30),
            retention_period=Duration.days(4),
        )

        self.report_bucket = s3.Bucket(
            self,
            "Reports",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            versioned=False,
            object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
            lifecycle_rules=[
                s3.LifecycleRule(
                    expiration=Duration.days(365),
                    abort_incomplete_multipart_upload_after=Duration.days(7),
                )
            ],
            removal_policy=RemovalPolicy.RETAIN,
        )

        sender = ses.EmailIdentity(self, "Sender", identity=ses.Identity.email(sender_email))

        task = ecs.FargateTaskDefinition(
            self,
            "Task",
            cpu=256,
            memory_limit_mib=512,
            runtime_platform=ecs.RuntimePlatform(
                cpu_architecture=ecs.CpuArchitecture.ARM64,
                operating_system_family=ecs.OperatingSystemFamily.LINUX,
            ),
        )
        # No command override: the image's CMD runs ``python -m services.worker.main``.
        container = task.add_container(
            "worker",
            image=service_image("services/worker/Dockerfile"),
            **container_options(self, "worker"),
            environment={
                "AWS_REGION": self.region,
                "QUEUE_URL": self.queue.queue_url,
                "REPORT_BUCKET": self.report_bucket.bucket_name,
                "SENDER_EMAIL": sender_email,
                "COGNITO_USER_POOL_ID": user_pool.user_pool_id,
                **db_environment(db_instance),
            },
            secrets=db_secrets(db_secret),
        )
        writable_tmp(container)
        self.queue.grant_consume_messages(task.task_role)
        self.report_bucket.grant_put(task.task_role)
        task.add_to_task_role_policy(
            iam.PolicyStatement(
                actions=["ses:SendEmail"],
                resources=[sender.email_identity_arn],
                conditions={"StringEquals": {"ses:FromAddress": sender_email}},
            )
        )
        user_pool.grant(task.task_role, "cognito-idp:AdminGetUser")

        cluster = ecs.Cluster(
            self, "Cluster", vpc=vpc, container_insights_v2=ecs.ContainerInsights.ENABLED
        )
        service = ecs.FargateService(
            self,
            "Service",
            service_name="worker",
            cluster=cluster,
            task_definition=task,
            desired_count=1,
            min_healthy_percent=100,
            max_healthy_percent=200,
            assign_public_ip=False,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            circuit_breaker=ecs.DeploymentCircuitBreaker(enable=True, rollback=True),
        )
        # allow_to (not the db's allow_from) keeps the ingress rule in this stack: no cycle.
        service.connections.allow_to_default_port(db_instance, "worker to Postgres")

        scheduler.Schedule(
            self,
            "NightlyCoversReport",
            description="Queue the covers report for the previous UTC day",
            schedule=scheduler.ScheduleExpression.cron(
                minute="0", hour="2", time_zone=TimeZone.ETC_UTC
            ),
            target=targets.SqsSendMessage(
                self.queue,
                input=scheduler.ScheduleTargetInput.from_object(
                    {
                        "kind": "covers_report",
                        "scheduled_at": scheduler.ContextAttribute.scheduled_time,
                    }
                ),
            ),
        )

        self.queue.metric_approximate_age_of_oldest_message(
            period=Duration.minutes(5)
        ).create_alarm(
            self,
            "QueueBacklogOld",
            alarm_description="Oldest queued message has waited more than 10 minutes",
            threshold=600,
            evaluation_periods=2,
        ).add_alarm_action(cw_actions.SnsAction(alarm_topic))
