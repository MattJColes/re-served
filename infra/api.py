"""ReServed-Api: Cognito-guarded HTTP API in front of the FastAPI Fargate service."""

import jsii
from aws_cdk import CfnOutput, Duration, Stack, Token
from aws_cdk import aws_apigateway as apigw
from aws_cdk import aws_apigatewayv2 as apigwv2
from aws_cdk import aws_apigatewayv2_authorizers as authorizers
from aws_cdk import aws_apigatewayv2_integrations as integrations
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk import aws_logs as logs
from aws_cdk import aws_rds as rds
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from infra.tasks import container_options, db_environment, db_secrets, service_image, writable_tmp

API_PORT = 8000
ALB_PORT = 80


@jsii.implements(apigwv2.IAccessLogSettings)
class _AccessLogs:
    def __init__(self, log_group: logs.ILogGroup) -> None:
        self._destination = apigwv2.LogGroupLogDestination(log_group)

    @property
    def destination(self) -> apigwv2.IAccessLogDestination:
        return self._destination

    @property
    def format(self) -> apigw.AccessLogFormat:
        return apigw.AccessLogFormat.custom(
            '{"requestId":"$context.requestId","ip":"$context.identity.sourceIp",'
            '"requestTime":"$context.requestTime","routeKey":"$context.routeKey",'
            '"status":"$context.status","responseLength":"$context.responseLength",'
            '"latencyMs":"$context.responseLatency",'
            '"integrationStatus":"$context.integration.status",'
            '"authorizerError":"$context.authorizer.error",'
            '"integrationError":"$context.integrationErrorMessage"}'
        )


class ApiStack(Stack):
    """API Gateway HTTP API -> VPC Link -> internal ALB -> Fargate ``api`` service.

    Every route has a Cognito JWT authorizer. The user pool (from DataStack) has groups
    ``diners`` and ``restaurants`` and a ``custom:restaurant_id`` attribute, which a
    pre-token-generation trigger copies into access tokens (``services.shared.auth`` reads
    it from there).

    Args:
        vpc, alarm_topic: from NetworkStack.
        db_instance, db_secret, redis_endpoint, redis_port, redis_security_group,
            user_pool: from DataStack.
        queue: from WorkerStack; the api sends ``KitchenOrder`` and ``BookingReminder``.

    Public attributes (the cross-stack contract):
        user_pool: the Cognito user pool.
        user_pool_client: app client whose id the JWT authorizer accepts.
        http_api: the API Gateway HTTP API (the only public entry point).
    """

    user_pool: cognito.IUserPool
    user_pool_client: cognito.IUserPoolClient
    http_api: apigwv2.IHttpApi

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        vpc: ec2.IVpc,
        db_instance: rds.IDatabaseInstance,
        db_secret: secretsmanager.ISecret,
        redis_endpoint: str,
        redis_port: str,
        redis_auth_secret: secretsmanager.ISecret,
        redis_security_group: ec2.ISecurityGroup,
        queue: sqs.IQueue,
        user_pool: cognito.IUserPool,
        alarm_topic: sns.ITopic,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)
        private = ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS)
        alarm_action = cw_actions.SnsAction(alarm_topic)

        self.user_pool = user_pool
        client_options = dict(
            user_pool=user_pool,
            generate_secret=False,
            # Native sign-in only (InitiateAuth): no hosted UI, so no OAuth flows or callbacks.
            disable_o_auth=True,
            prevent_user_existence_errors=True,
            enable_token_revocation=True,
            access_token_validity=Duration.minutes(15),
            id_token_validity=Duration.minutes(15),
            refresh_token_validity=Duration.days(30),
            read_attributes=cognito.ClientAttributes()
            .with_standard_attributes(email=True, email_verified=True)
            .with_custom_attributes("restaurant_id"),
            # custom:restaurant_id is the tenant key: only admins may set it.
            write_attributes=cognito.ClientAttributes().with_standard_attributes(email=True),
        )
        self.user_pool_client = cognito.UserPoolClient(
            self, "AppClient", auth_flows=cognito.AuthFlow(user_srp=True), **client_options
        )

        task = ecs.FargateTaskDefinition(
            self,
            "Task",
            cpu=512,
            memory_limit_mib=1024,
            runtime_platform=ecs.RuntimePlatform(
                cpu_architecture=ecs.CpuArchitecture.ARM64,
                operating_system_family=ecs.OperatingSystemFamily.LINUX,
            ),
        )
        # No command override: the image's CMD runs uvicorn services.api.main:app on 8000.
        container = task.add_container(
            "api",
            image=service_image("services/api/Dockerfile"),
            **container_options(self, "api"),
            port_mappings=[ecs.PortMapping(container_port=API_PORT)],
            environment={
                "AWS_REGION": self.region,
                "QUEUE_URL": queue.queue_url,
                "REDIS_URL": f"rediss://{redis_endpoint}:{redis_port}",
                "COGNITO_USER_POOL_ID": user_pool.user_pool_id,
                "COGNITO_CLIENT_ID": self.user_pool_client.user_pool_client_id,
                **db_environment(db_instance),
                "DB_POOL_SIZE": "5",
                "DB_MAX_OVERFLOW": "5",
            },
            secrets={
                **db_secrets(db_secret),
                "REDIS_AUTH_TOKEN": ecs.Secret.from_secrets_manager(redis_auth_secret),
            },
        )
        queue.grant_send_messages(task.task_role)

        cluster = ecs.Cluster(
            self, "Cluster", vpc=vpc, container_insights_v2=ecs.ContainerInsights.ENABLED
        )
        service = ecs.FargateService(
            self,
            "Service",
            service_name="api",
            cluster=cluster,
            task_definition=task,
            desired_count=2,
            min_healthy_percent=100,
            max_healthy_percent=200,
            assign_public_ip=False,
            vpc_subnets=private,
            circuit_breaker=ecs.DeploymentCircuitBreaker(enable=True, rollback=True),
            health_check_grace_period=Duration.seconds(30),
        )
        # allow_to keeps each ingress rule in this stack, so DataStack never depends on it.
        service.connections.allow_to_default_port(db_instance, "api to Postgres")
        service.connections.allow_to(
            redis_security_group, ec2.Port.tcp(Token.as_number(redis_port)), "api to Redis"
        )
        scaling = service.auto_scale_task_count(min_capacity=2, max_capacity=20)
        scaling.scale_on_cpu_utilization("Cpu", target_utilization_percent=60)

        smoke_client = self._smoke_test_client(client_options)
        app_clients = [self.user_pool_client, *([smoke_client] if smoke_client else [])]
        container.add_environment(
            "COGNITO_CLIENT_IDS", ",".join(c.user_pool_client_id for c in app_clients)
        )
        writable_tmp(container)

        alb_sg = ec2.SecurityGroup(
            self, "AlbSecurityGroup", vpc=vpc, description="api ALB", allow_all_outbound=False
        )
        alb = elbv2.ApplicationLoadBalancer(
            self,
            "Alb",
            vpc=vpc,
            internet_facing=False,
            vpc_subnets=private,
            security_group=alb_sg,
            drop_invalid_header_fields=True,
        )
        # open=False: the only ingress is the VPC Link's security group, added below.
        listener = alb.add_listener("Http", port=ALB_PORT, open=False)
        target_group = listener.add_targets(
            "Api",
            port=API_PORT,
            protocol=elbv2.ApplicationProtocol.HTTP,
            targets=[service],
            deregistration_delay=Duration.seconds(30),
            health_check=elbv2.HealthCheck(
                path="/health",
                healthy_http_codes="200",
                interval=Duration.seconds(15),
                timeout=Duration.seconds(5),
                healthy_threshold_count=2,
                unhealthy_threshold_count=3,
            ),
        )

        link_sg = ec2.SecurityGroup(
            self,
            "VpcLinkSecurityGroup",
            vpc=vpc,
            description="api VPC Link",
            allow_all_outbound=False,
        )
        alb.connections.allow_from(link_sg, ec2.Port.tcp(ALB_PORT), "VPC Link to ALB")
        vpc_link = apigwv2.VpcLink(
            self, "VpcLink", vpc=vpc, subnets=private, security_groups=[link_sg]
        )

        http_api = apigwv2.HttpApi(
            self,
            "HttpApi",
            description="re-served public API",
            create_default_stage=False,
            default_integration=integrations.HttpAlbIntegration("Alb", listener, vpc_link=vpc_link),
            # Applies to the $default route and every route added later: no anonymous route.
            default_authorizer=authorizers.HttpUserPoolAuthorizer(
                "Cognito", user_pool, user_pool_clients=app_clients
            ),
        )
        apigwv2.HttpStage(
            self,
            "DefaultStage",
            http_api=http_api,
            stage_name="$default",
            auto_deploy=True,
            throttle=apigwv2.ThrottleSettings(rate_limit=200, burst_limit=400),
            access_log_settings=_AccessLogs(
                logs.LogGroup(self, "AccessLogs", retention=logs.RetentionDays.ONE_MONTH)
            ),
        )
        self.http_api = http_api
        # Read by scripts/smoke-test.sh.
        CfnOutput(self, "ApiUrl", value=http_api.api_endpoint)
        CfnOutput(self, "UserPoolId", value=user_pool.user_pool_id)
        CfnOutput(self, "UserPoolClientId", value=self.user_pool_client.user_pool_client_id)
        if smoke_client:
            CfnOutput(self, "SmokeTestClientId", value=smoke_client.user_pool_client_id)

        five_min = Duration.minutes(5)
        for alarm in (
            alb.metrics.http_code_elb(
                elbv2.HttpCodeElb.ELB_5XX_COUNT, period=five_min
            ).create_alarm(
                self,
                "Alb5xx",
                alarm_description="ALB returned 10 or more 5xx in 5 minutes",
                threshold=10,
                evaluation_periods=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            ),
            target_group.metrics.unhealthy_host_count(period=Duration.minutes(1)).create_alarm(
                self,
                "UnhealthyTargets",
                alarm_description="An api target has been unhealthy for 3 minutes",
                threshold=1,
                evaluation_periods=3,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            ),
            http_api.metric_server_error(period=five_min).create_alarm(
                self,
                "ApiGateway5xx",
                alarm_description="API Gateway returned 10 or more 5xx in 5 minutes",
                threshold=10,
                evaluation_periods=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            ),
        ):
            alarm.add_alarm_action(alarm_action)

    def _smoke_test_client(self, client_options: dict) -> cognito.UserPoolClient | None:
        """The app client scripts/smoke-test.sh signs in with: the only one that accepts
        USER_PASSWORD_AUTH, so any caller with the client id and a user's password can use it.
        People sign in through AppClient with SRP. Same ``client_options`` (token lifetimes,
        attribute permissions) as AppClient. Off unless deployed with ``-c smokeTestClient=true``,
        so a production deployment never has it."""
        setting = self.node.try_get_context("smokeTestClient")  # "true" from -c, True from JSON
        enabled = "false" if setting is None else str(setting).lower()
        if enabled not in ("true", "false"):
            raise ValueError(f"smokeTestClient must be true or false, not {enabled!r}")
        if enabled == "false":
            return None
        return cognito.UserPoolClient(
            self,
            "SmokeTestClient",
            auth_flows=cognito.AuthFlow(user_password=True),
            **client_options,
        )
