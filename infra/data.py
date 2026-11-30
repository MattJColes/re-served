"""ReServed-Data: Postgres for bookings and orders, Valkey for availability, Cognito for users."""

from pathlib import Path

from aws_cdk import Duration, RemovalPolicy, Stack
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_elasticache as elasticache
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_rds as rds
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from constructs import Construct

DB_NAME = "reserved"
DB_USER = "reserved"
REDIS_PORT = 6379
GROUPS = ("diners", "restaurants")


class DataStack(Stack):
    """RDS Postgres (t4g.micro) and ElastiCache Valkey (t4g.micro) in isolated subnets.

    The Cognito user pool lives here, not in the Api stack, because the worker also reads
    it (diner emails) and the Api stack depends on the Worker stack's queue.

    Both security groups start with no ingress; consumer stacks open them to their own
    task security groups, so the rules live in the consumer stack and no cycle forms.

    Args:
        vpc: from NetworkStack.
        alarm_topic: from NetworkStack.

    Public attributes (the cross-stack contract):
        db_instance: consumers open it with
            ``service.connections.allow_to_default_port(db_instance)``.
        db_secret: Secrets Manager secret with ``host``, ``port``, ``username`` and
            ``password`` keys, rotated every 30 days; inject into tasks with
            ``ecs.Secret.from_secrets_manager``.
        redis_endpoint: primary endpoint address (TLS in transit).
        redis_auth_secret: Secrets Manager secret holding the Valkey AUTH token (plain
            string); inject into tasks with ``ecs.Secret.from_secrets_manager``.
        redis_port: primary endpoint port, as a string token.
        redis_security_group: consumers open it with
            ``service.connections.allow_to(redis_security_group, <redis_port>)``.
        user_pool: Cognito user pool (groups ``diners`` and ``restaurants``); a
            pre-token-generation trigger copies ``custom:restaurant_id`` into access tokens.
    """

    db_instance: rds.IDatabaseInstance
    db_secret: secretsmanager.ISecret
    redis_endpoint: str
    redis_auth_secret: secretsmanager.ISecret
    redis_port: str
    redis_security_group: ec2.ISecurityGroup
    user_pool: cognito.IUserPool

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        vpc: ec2.IVpc,
        alarm_topic: sns.ITopic,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        isolated = ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED)
        alarm_action = cw_actions.SnsAction(alarm_topic)

        engine = rds.DatabaseInstanceEngine.postgres(version=rds.PostgresEngineVersion.VER_17)
        db_sg = ec2.SecurityGroup(
            self,
            "DbSecurityGroup",
            vpc=vpc,
            description="re-served Postgres",
            allow_all_outbound=False,
        )
        db = rds.DatabaseInstance(
            self,
            "Postgres",
            engine=engine,
            instance_type=ec2.InstanceType.of(ec2.InstanceClass.T4G, ec2.InstanceSize.MICRO),
            vpc=vpc,
            vpc_subnets=isolated,
            security_groups=[db_sg],
            publicly_accessible=False,
            database_name=DB_NAME,
            credentials=rds.Credentials.from_generated_secret(DB_USER),
            parameter_group=rds.ParameterGroup(
                self, "Params", engine=engine, parameters={"rds.force_ssl": "1"}
            ),
            storage_encrypted=True,
            allocated_storage=20,
            max_allocated_storage=100,
            multi_az=False,
            backup_retention=Duration.days(1),
            deletion_protection=False,
            removal_policy=RemovalPolicy.SNAPSHOT,
            cloudwatch_logs_exports=["postgresql"],
        )
        # The rotation Lambda needs Secrets Manager, which isolated subnets cannot reach.
        db.add_rotation_single_user(
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS)
        )
        if db.secret is None:
            raise ValueError("generated credentials must create a secret")
        self.db_instance = db
        self.db_secret = db.secret

        self.redis_security_group = ec2.SecurityGroup(
            self,
            "RedisSecurityGroup",
            vpc=vpc,
            description="re-served Redis",
            allow_all_outbound=False,
        )
        subnet_group = elasticache.CfnSubnetGroup(
            self,
            "RedisSubnets",
            description="re-served Redis isolated subnets",
            subnet_ids=vpc.select_subnets(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED).subnet_ids,
        )
        # Alphanumeric only: ElastiCache AUTH tokens disallow spaces, '/', '"' and '@'.
        self.redis_auth_secret = secretsmanager.Secret(
            self,
            "RedisAuthToken",
            description="re-served Valkey AUTH token",
            generate_secret_string=secretsmanager.SecretStringGenerator(
                password_length=64, exclude_punctuation=True
            ),
        )
        redis = elasticache.CfnReplicationGroup(
            self,
            "Redis",
            replication_group_description="re-served availability cache",
            engine="valkey",
            engine_version="8.0",
            cache_node_type="cache.t4g.micro",
            num_cache_clusters=2,
            automatic_failover_enabled=True,
            multi_az_enabled=True,
            port=REDIS_PORT,
            cache_subnet_group_name=subnet_group.ref,
            security_group_ids=[self.redis_security_group.security_group_id],
            transit_encryption_enabled=True,
            transit_encryption_mode="required",
            at_rest_encryption_enabled=True,
            # A CloudFormation dynamic reference: the token never appears in the template.
            auth_token=self.redis_auth_secret.secret_value.unsafe_unwrap(),
            auto_minor_version_upgrade=True,
        )
        self.redis_endpoint = redis.attr_primary_end_point_address
        self.redis_port = redis.attr_primary_end_point_port

        self.user_pool = self._user_pool()

        for alarm in (
            db.metric_cpu_utilization(period=Duration.minutes(5)).create_alarm(
                self,
                "DbCpuHigh",
                alarm_description="Postgres CPU above 80% for 15 minutes",
                threshold=80,
                evaluation_periods=3,
            ),
            db.metric_free_storage_space(period=Duration.minutes(5)).create_alarm(
                self,
                "DbFreeStorageLow",
                alarm_description="Postgres free storage below 2 GiB",
                threshold=2 * 1024**3,
                comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
                evaluation_periods=1,
            ),
        ):
            alarm.add_alarm_action(alarm_action)

    def _user_pool(self) -> cognito.UserPool:
        pool = cognito.UserPool(
            self,
            "Users",
            feature_plan=cognito.FeaturePlan.ESSENTIALS,
            # Accounts are created by the restaurant onboarding flow, never by strangers.
            self_sign_up_enabled=False,
            sign_in_aliases=cognito.SignInAliases(email=True),
            auto_verify=cognito.AutoVerifiedAttrs(email=True),
            # A changed email takes effect only once the user verifies it.
            keep_original=cognito.KeepOriginalAttrs(email=True),
            standard_attributes=cognito.StandardAttributes(
                email=cognito.StandardAttribute(required=True, mutable=True)
            ),
            # Writable only with admin credentials: app clients get no write access to it.
            custom_attributes={"restaurant_id": cognito.StringAttribute(mutable=True)},
            password_policy=cognito.PasswordPolicy(
                min_length=12,
                require_lowercase=True,
                require_uppercase=True,
                require_digits=True,
                require_symbols=True,
            ),
            mfa=cognito.Mfa.OPTIONAL,
            mfa_second_factor=cognito.MfaSecondFactor(sms=False, otp=True),
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY,
            deletion_protection=True,
            removal_policy=RemovalPolicy.RETAIN,
        )
        for group in GROUPS:
            pool.add_group(group.capitalize(), group_name=group)

        pre_token = lambda_.Function(
            self,
            "PreTokenGeneration",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.handler",
            code=lambda_.Code.from_asset(str(Path(__file__).parent / "lambdas" / "pre_token")),
            timeout=Duration.seconds(5),
            memory_size=128,
            log_group=logs.LogGroup(
                self, "PreTokenGenerationLogs", retention=logs.RetentionDays.ONE_MONTH
            ),
        )
        pool.add_trigger(
            cognito.UserPoolOperation.PRE_TOKEN_GENERATION_CONFIG,
            pre_token,
            cognito.LambdaVersion.V2_0,
        )
        return pool
