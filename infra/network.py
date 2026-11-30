"""ReServed-Network: the VPC every other stack runs in, and the shared alarm topic."""

from aws_cdk import Stack
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_logs as logs
from aws_cdk import aws_sns as sns
from constructs import Construct


class NetworkStack(Stack):
    """VPC across two AZs with one NAT gateway.

    Public attributes (the cross-stack contract):
        vpc: public subnets hold only the NAT gateway; private-with-egress subnets hold
            the internal ALB, the VPC Link and the Fargate tasks; isolated subnets hold
            RDS and Redis, which have no route to the internet.
        alarm_topic: SNS topic every stack's CloudWatch alarms notify.
    """

    vpc: ec2.IVpc
    alarm_topic: sns.ITopic

    @property
    def availability_zones(self) -> list[str]:
        # Fixed AZs: synth needs no AWS lookup and the subnets never move between runs.
        return [f"{self.region}a", f"{self.region}b"]

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        vpc = ec2.Vpc(
            self,
            "Vpc",
            ip_addresses=ec2.IpAddresses.cidr("10.40.0.0/16"),
            max_azs=2,
            nat_gateways=1,
            restrict_default_security_group=True,
            subnet_configuration=[
                # Only the NAT gateway lives here, and it has an Elastic IP.
                ec2.SubnetConfiguration(
                    name="public",
                    subnet_type=ec2.SubnetType.PUBLIC,
                    cidr_mask=24,
                    map_public_ip_on_launch=False,
                ),
                ec2.SubnetConfiguration(
                    name="app", subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS, cidr_mask=20
                ),
                ec2.SubnetConfiguration(
                    name="data", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED, cidr_mask=24
                ),
            ],
            gateway_endpoints={
                # ECR image layers come from S3; keep that traffic off the NAT.
                "S3": ec2.GatewayVpcEndpointOptions(service=ec2.GatewayVpcEndpointAwsService.S3),
            },
        )
        vpc.add_flow_log(
            "FlowLog",
            destination=ec2.FlowLogDestination.to_cloud_watch_logs(
                logs.LogGroup(self, "FlowLogs", retention=logs.RetentionDays.ONE_MONTH)
            ),
            traffic_type=ec2.FlowLogTrafficType.ALL,
        )
        self.vpc = vpc

        self.alarm_topic = sns.Topic(
            self, "Alarms", display_name="re-served alarms", enforce_ssl=True
        )
