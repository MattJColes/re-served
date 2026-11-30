"""Functional wiring: the queue, the nightly schedule and the pre-token trigger."""

import json

from aws_cdk.assertions import Match


def test_queue_is_encrypted_and_tls_only(templates):
    worker = templates["ReServed-Worker"]

    worker.has_resource_properties("AWS::SQS::Queue", {"SqsManagedSseEnabled": True})
    worker.has_resource_properties(
        "AWS::SQS::QueuePolicy",
        {
            "PolicyDocument": {
                "Statement": Match.array_with(
                    [
                        Match.object_like(
                            {
                                "Effect": "Deny",
                                "Condition": {"Bool": {"aws:SecureTransport": "false"}},
                            }
                        )
                    ]
                )
            }
        },
    )


def test_nightly_schedule_sends_a_covers_report_to_the_queue(templates):
    worker = templates["ReServed-Worker"]
    (queue_id,) = worker.find_resources("AWS::SQS::Queue")
    (schedule,) = worker.find_resources("AWS::Scheduler::Schedule").values()
    props = schedule["Properties"]

    assert props["ScheduleExpression"] == "cron(0 2 * * ? *)"
    assert props["ScheduleExpressionTimezone"] == "Etc/UTC"
    assert props["Target"]["Arn"] == {"Fn::GetAtt": [queue_id, "Arn"]}
    assert json.loads(props["Target"]["Input"]) == {
        "kind": "covers_report",
        "scheduled_at": "<aws.scheduler.scheduled-time>",
    }


def test_pre_token_trigger_is_wired_as_v2(templates):
    data = templates["ReServed-Data"]
    (function_id,) = data.find_resources(
        "AWS::Lambda::Function", {"Properties": {"Handler": "handler.handler"}}
    )

    data.has_resource_properties(
        "AWS::Cognito::UserPool",
        {
            "LambdaConfig": {
                "PreTokenGenerationConfig": {
                    "LambdaArn": {"Fn::GetAtt": [function_id, "Arn"]},
                    "LambdaVersion": "V2_0",
                }
            }
        },
    )


def test_api_stack_outputs_what_the_smoke_test_reads(templates):
    outputs = templates["ReServed-Api"].find_outputs("*")

    assert {"ApiUrl", "UserPoolId", "UserPoolClientId", "SmokeTestClientId"} <= outputs.keys()
