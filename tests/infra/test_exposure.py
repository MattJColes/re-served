"""Security invariants: nothing but the Cognito-guarded HTTP API is reachable from outside."""

import json
import subprocess

import pytest
from aws_cdk.assertions import Match, Template

from tests.infra.conftest import synth

OPEN_CIDRS = {"0.0.0.0/0", "::/0"}


def _resources(template: Template, resource_type: str) -> dict:
    return template.find_resources(resource_type)


def test_alb_is_internal(templates):
    albs = _resources(templates["ReServed-Api"], "AWS::ElasticLoadBalancingV2::LoadBalancer")

    assert albs
    assert {a["Properties"]["Scheme"] for a in albs.values()} == {"internal"}


def test_no_security_group_ingress_from_anywhere(templates):
    sources = []
    for template in templates.values():
        for sg in _resources(template, "AWS::EC2::SecurityGroup").values():
            for rule in sg["Properties"].get("SecurityGroupIngress", []):
                sources += [rule.get("CidrIp"), rule.get("CidrIpv6")]
        for rule in _resources(template, "AWS::EC2::SecurityGroupIngress").values():
            sources += [rule["Properties"].get("CidrIp"), rule["Properties"].get("CidrIpv6")]

    assert not OPEN_CIDRS & set(sources)


def test_every_route_requires_a_jwt(templates):
    routes = _resources(templates["ReServed-Api"], "AWS::ApiGatewayV2::Route")

    assert routes
    assert {r["Properties"].get("AuthorizationType") for r in routes.values()} == {"JWT"}


def test_report_bucket_blocks_all_public_access(templates):
    templates["ReServed-Worker"].has_resource_properties(
        "AWS::S3::Bucket",
        {
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            }
        },
    )


def test_database_storage_is_encrypted(templates):
    templates["ReServed-Data"].has_resource_properties(
        "AWS::RDS::DBInstance", {"StorageEncrypted": True, "PubliclyAccessible": False}
    )


def test_database_requires_tls(templates):
    templates["ReServed-Data"].has_resource_properties(
        "AWS::RDS::DBParameterGroup", {"Parameters": {"rds.force_ssl": "1"}}
    )


def test_cache_is_valkey_encrypted_in_transit_and_at_rest(templates):
    templates["ReServed-Data"].has_resource_properties(
        "AWS::ElastiCache::ReplicationGroup",
        {"Engine": "valkey", "TransitEncryptionEnabled": True, "AtRestEncryptionEnabled": True},
    )


def test_cache_auth_token_is_a_secrets_manager_reference(templates):
    groups = _resources(templates["ReServed-Data"], "AWS::ElastiCache::ReplicationGroup")

    tokens = [g["Properties"]["AuthToken"] for g in groups.values()]
    assert tokens
    assert all("{{resolve:secretsmanager:" in json.dumps(t) for t in tokens)


def test_cache_auth_token_is_an_ecs_secret_not_an_env_var(templates):
    templates["ReServed-Api"].has_resource_properties(
        "AWS::ECS::TaskDefinition",
        {
            "ContainerDefinitions": [
                Match.object_like(
                    {
                        "Environment": Match.not_(
                            Match.array_with([Match.object_like({"Name": "REDIS_AUTH_TOKEN"})])
                        ),
                        "Secrets": Match.array_with(
                            [Match.object_like({"Name": "REDIS_AUTH_TOKEN"})]
                        ),
                    }
                )
            ]
        },
    )


def test_tasks_get_no_public_ip(templates):
    services = [
        s
        for name in ("ReServed-Api", "ReServed-Worker")
        for s in _resources(templates[name], "AWS::ECS::Service").values()
    ]

    assert len(services) == 2
    assert {
        s["Properties"]["NetworkConfiguration"]["AwsvpcConfiguration"]["AssignPublicIp"]
        for s in services
    } == {"DISABLED"}


def test_db_password_is_an_ecs_secret_not_an_env_var(templates):
    for name in ("ReServed-Api", "ReServed-Worker"):
        templates[name].has_resource_properties(
            "AWS::ECS::TaskDefinition",
            {
                "ContainerDefinitions": [
                    Match.object_like(
                        {
                            "Environment": Match.not_(
                                Match.array_with([Match.object_like({"Name": "DB_PASSWORD"})])
                            ),
                            "Secrets": Match.array_with(
                                [Match.object_like({"Name": "DB_PASSWORD"})]
                            ),
                        }
                    )
                ]
            },
        )


def test_email_changes_need_verification_before_they_apply(templates):
    templates["ReServed-Data"].has_resource_properties(
        "AWS::Cognito::UserPool",
        {"UserAttributeUpdateSettings": {"AttributesRequireVerificationBeforeUpdate": ["email"]}},
    )


def test_both_app_clients_expire_access_and_id_tokens_after_15_minutes(templates):
    lifetimes = [
        (
            c["Properties"]["AccessTokenValidity"],
            c["Properties"]["IdTokenValidity"],
            c["Properties"]["TokenValidityUnits"]["AccessToken"],
            c["Properties"]["TokenValidityUnits"]["IdToken"],
        )
        for _, c in _clients(templates).values()
    ]

    assert lifetimes == [(15, 15, "minutes", "minutes")] * 2


def _clients(templates) -> dict[str, tuple[str, dict]]:
    """Each app client by construct name: (logical id, resource)."""
    clients = _resources(templates["ReServed-Api"], "AWS::Cognito::UserPoolClient")
    return {
        name: (logical_id, client)
        for logical_id, client in clients.items()
        for name in ("AppClient", "SmokeTestClient")
        if logical_id.startswith(name)
    }


def test_only_the_smoke_test_client_allows_password_sign_in(templates):
    flows = {
        name: set(c["Properties"]["ExplicitAuthFlows"])
        for name, (_, c) in _clients(templates).items()
    }

    assert flows == {
        "AppClient": {"ALLOW_USER_SRP_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"},
        "SmokeTestClient": {"ALLOW_USER_PASSWORD_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"},
    }


def test_no_app_client_can_write_the_restaurant_id(templates):
    writable = [c["Properties"]["WriteAttributes"] for _, c in _clients(templates).values()]

    assert writable == [["email"], ["email"]]


def test_jwt_authorizer_accepts_both_app_clients(templates):
    (authorizer,) = _resources(templates["ReServed-Api"], "AWS::ApiGatewayV2::Authorizer").values()

    audience = authorizer["Properties"]["JwtConfiguration"]["Audience"]
    assert sorted(a["Ref"] for a in audience) == sorted(i for i, _ in _clients(templates).values())


def test_api_container_accepts_both_app_clients(templates):
    (task,) = _resources(templates["ReServed-Api"], "AWS::ECS::TaskDefinition").values()
    (container,) = task["Properties"]["ContainerDefinitions"]
    (value,) = [e["Value"] for e in container["Environment"] if e["Name"] == "COGNITO_CLIENT_IDS"]

    separator, parts = value["Fn::Join"]
    rendered = separator.join(p if isinstance(p, str) else p["Ref"] for p in parts)
    assert set(rendered.split(",")) == {i for i, _ in _clients(templates).values()}


def test_smoke_test_client_is_left_out_by_default(templates_without_smoke_client):
    api = templates_without_smoke_client["ReServed-Api"]
    (client_id,) = _resources(api, "AWS::Cognito::UserPoolClient")
    (authorizer,) = _resources(api, "AWS::ApiGatewayV2::Authorizer").values()

    (task,) = _resources(api, "AWS::ECS::TaskDefinition").values()
    (container,) = task["Properties"]["ContainerDefinitions"]
    env = {e["Name"]: e["Value"] for e in container["Environment"]}

    audience = authorizer["Properties"]["JwtConfiguration"]["Audience"]
    assert (
        client_id.startswith("AppClient"),
        audience,
        env["COGNITO_CLIENT_IDS"],
        "SmokeTestClientId" in api.find_outputs("*"),
    ) == (True, [{"Ref": client_id}], {"Ref": client_id}, False)


def test_an_invalid_smoke_test_client_setting_fails_synthesis(tmp_path):
    with pytest.raises(subprocess.CalledProcessError) as failure:
        synth(tmp_path, {"smokeTestClient": "maybe"}, capture_output=True)

    assert "smokeTestClient must be true or false" in failure.value.stderr


def test_containers_have_a_read_only_root_and_a_writable_tmp_volume(templates):
    shapes = []
    for name in ("ReServed-Api", "ReServed-Worker"):
        (task,) = _resources(templates[name], "AWS::ECS::TaskDefinition").values()
        (container,) = task["Properties"]["ContainerDefinitions"]
        shapes.append(
            (
                container["ReadonlyRootFilesystem"],
                container["MountPoints"],
                task["Properties"]["Volumes"],
            )
        )

    assert (
        shapes
        == [
            (
                True,
                [{"ContainerPath": "/tmp", "ReadOnly": False, "SourceVolume": "tmp"}],
                [{"Name": "tmp"}],
            )
        ]
        * 2
    )


def test_no_subnet_hands_out_public_ips(templates):
    subnets = _resources(templates["ReServed-Network"], "AWS::EC2::Subnet").values()

    assert {s["Properties"].get("MapPublicIpOnLaunch", False) for s in subnets} == {False}


def test_the_nat_gateway_keeps_its_elastic_ip(templates):
    (nat,) = _resources(templates["ReServed-Network"], "AWS::EC2::NatGateway").values()

    assert "AllocationId" in nat["Properties"]
