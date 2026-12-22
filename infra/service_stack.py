import json
from dataclasses import dataclass
from typing import Any

from aws_cdk import (
    CfnOutput,
    CfnResource,
    CustomResource,
    Duration,
    RemovalPolicy,
    Stack,
    TimeZone,
)
from aws_cdk import aws_apigatewayv2 as apigateway
from aws_cdk import aws_apigatewayv2_integrations as integrations
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as scheduler_targets
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from infra.alarms import Alarms
from infra.functions import python_function
from infra.stage import Stage

# A new AWS account may run ten functions at a time. Four queues with two each leave room for
# the API, and the database never sees more than ten connections.
_CONCURRENCY_PER_QUEUE = 2


@dataclass(frozen=True)
class Consumer:
    """A queue, the function it feeds and where messages go that cannot be handled."""

    queue: sqs.Queue
    dead_letters: sqs.Queue
    function: lambda_.Function


class ServiceStack(Stack):
    def __init__(
        self,
        scope: Construct,
        name: str,
        *,
        stage: Stage,
        table: dynamodb.ITableV2,
        bucket: s3.IBucket,
        **options: Any,
    ) -> None:
        super().__init__(scope, name, env=stage.environment, **options)
        self._stage = stage
        self._bucket = bucket
        self.bus = events.EventBus(self, "Bus", event_bus_name=stage.resource_name("events"))

        # The queues come first, because the functions are told their addresses.
        checks = self._queue("checks", timeout_s=60, receives=5)
        certificates = self._queue("certificates", timeout_s=150, receives=5)
        announcements = self._queue("announcements", timeout_s=30, receives=5)
        # Two more than the seven attempts a webhook gets, so that only a message we cannot
        # handle at all ends up among the dead letters.
        orders = self._queue("orders", timeout_s=90, receives=9)
        self._environment = {
            "CC_TABLE_NAME": table.table_name,
            "CC_BUCKET_NAME": bucket.bucket_name,
            "CC_BUS_NAME": self.bus.event_bus_name,
            "CC_CHECKS_QUEUE_URL": checks[0].queue_url,
            "CC_ORDERS_QUEUE_URL": orders[0].queue_url,
        }

        self.api = self._function(
            "api", "api.handler", 15, 1024, ["database_url", "jwt_key", "sealing_key"]
        )
        self.routine = self._function("routine", "workers.on_schedule", 60, 512, ["database_url"])
        self.checks = self._consumer(
            "check", checks, "workers.on_checks", 60, 512, ["database_url"]
        )
        self.certificates = self._consumer(
            "certificate",
            certificates,
            "workers.on_certificates",
            150,
            1024,
            ["database_url"] if not stage.is_production else ["database_url", "openai_api_key"],
        )
        self.announcements = self._consumer(
            "announce",
            announcements,
            "workers.on_announcements",
            30,
            512,
            ["database_url", "sealing_key"],
        )
        self.orders = self._consumer(
            "deliver", orders, "workers.on_orders", 90, 512, ["database_url", "sealing_key"]
        )

        self._grant(table)
        self._connect_uploads(certificates[0])
        self._connect_events(announcements[0])
        self._schedule()
        self.http_api = self._expose()
        Alarms(
            self,
            "Alarms",
            email=stage.alarm_email,
            http_api=self.http_api,
            api_alias=self.alias,
            routine=self.routine,
            checks=self.checks.queue,
            dead_letters={
                "checks": self.checks.dead_letters,
                "certificates": self.certificates.dead_letters,
                "announcements": self.announcements.dead_letters,
                "orders": self.orders.dead_letters,
            },
        )
        self._check_before_traffic()

    def _queue(self, name: str, *, timeout_s: int, receives: int) -> tuple[sqs.Queue, sqs.Queue]:
        title = name.title()
        dead_letters = sqs.Queue(
            self,
            f"{title}DeadLetters",
            queue_name=self._stage.resource_name(f"{name}-dead-letters"),
            retention_period=Duration.days(14),
            enforce_ssl=True,
        )
        queue = sqs.Queue(
            self,
            f"{title}Queue",
            queue_name=self._stage.resource_name(name),
            # AWS recommends six times the function's timeout.
            visibility_timeout=Duration.seconds(6 * timeout_s),
            retention_period=Duration.days(4),
            enforce_ssl=True,
            dead_letter_queue=sqs.DeadLetterQueue(max_receive_count=receives, queue=dead_letters),
        )
        CfnOutput(self, f"{title}QueueUrl", value=queue.queue_url)
        CfnOutput(self, f"{title}DeadLettersUrl", value=dead_letters.queue_url)
        return queue, dead_letters

    def _function(
        self, name: str, handler: str, timeout_s: int, memory_mb: int, secrets: list[str]
    ) -> lambda_.Function:
        return python_function(
            self,
            name,
            stage=self._stage,
            handler=handler,
            timeout_s=timeout_s,
            memory_mb=memory_mb,
            environment=self._environment,
            secrets=secrets,
        )

    def _consumer(
        self,
        name: str,
        queues: tuple[sqs.Queue, sqs.Queue],
        handler: str,
        timeout_s: int,
        memory_mb: int,
        secrets: list[str],
    ) -> Consumer:
        queue, dead_letters = queues
        function = self._function(name, handler, timeout_s, memory_mb, secrets)
        function.add_environment("CC_OWN_QUEUE_URL", queue.queue_url)
        function.add_event_source(
            sources.SqsEventSource(
                queue,
                batch_size=5,
                max_concurrency=_CONCURRENCY_PER_QUEUE,
                report_batch_item_failures=True,
            )
        )
        return Consumer(queue, dead_letters, function)

    def _grant(self, table: dynamodb.ITableV2) -> None:
        for function in (
            self.api,
            self.checks.function,
            self.certificates.function,
            self.orders.function,
        ):
            table.grant(
                function,
                "dynamodb:GetItem",
                "dynamodb:PutItem",
                "dynamodb:UpdateItem",
                "dynamodb:DeleteItem",
                "dynamodb:Query",
            )
        for function in (self.api, self.routine, self.checks.function):
            self.checks.queue.grant_send_messages(function)
        self.orders.queue.grant_send_messages(self.announcements.function)
        for function in (
            self.api,
            self.routine,
            self.checks.function,
            self.certificates.function,
        ):
            self.bus.grant_put_events_to(function)
        self._bucket.grant_read(self.certificates.function, "certificates/*")
        # The upload form is signed with the API's own rights.
        self._bucket.grant_put(self.api, "certificates/*")

    def _connect_uploads(self, queue: sqs.Queue) -> None:
        events.Rule(
            self,
            "ReadUploads",
            event_pattern=events.EventPattern(
                source=["aws.s3"],
                detail_type=["Object Created"],
                detail={
                    "bucket": {"name": [self._bucket.bucket_name]},
                    "object": {"key": [{"prefix": "certificates/"}]},
                },
            ),
            targets=[targets.SqsQueue(queue)],
        )

    def _connect_events(self, queue: sqs.Queue) -> None:
        events.Rule(
            self,
            "AnnounceToCustomers",
            event_bus=self.bus,
            event_pattern=events.EventPattern(source=["carrier-compliance"]),
            targets=[targets.SqsQueue(queue)],
        )
        # Lets a day's events be sent again after a mistake in what consumes them.
        self.bus.archive(
            "Archive",
            event_pattern=events.EventPattern(source=["carrier-compliance"]),
            retention=Duration.days(30),
        )

    def _schedule(self) -> None:
        for job, expression in {
            # In the brokers' own time, so the hour stays the same when the clocks change.
            "queue_daily_checks": scheduler.ScheduleExpression.cron(
                minute="0", hour="9", time_zone=TimeZone.AMERICA_NEW_YORK
            ),
            # Events are published right after their transaction. This finds the ones whose
            # process died in between. Not more often and both at once, because each run wakes
            # the database, and a serverless one is paid for the hours it is awake.
            "publish_outbox": scheduler.ScheduleExpression.cron(minute="0/30"),
            "tidy_up": scheduler.ScheduleExpression.cron(minute="0"),
        }.items():
            scheduler.Schedule(
                self,
                job.title().replace("_", ""),
                schedule_name=self._stage.resource_name(job.replace("_", "-")),
                schedule=expression,
                target=scheduler_targets.LambdaInvoke(
                    self.routine, input=scheduler.ScheduleTargetInput.from_object({"job": job})
                ),
            )

    def _expose(self) -> apigateway.HttpApi:
        self.alias = lambda_.Alias(
            self, "Live", alias_name="live", version=self.api.current_version
        )
        http_api = apigateway.HttpApi(
            self,
            "HttpApi",
            api_name=self._stage.resource_name("api"),
            default_integration=integrations.HttpLambdaIntegration("Api", self.alias),
            create_default_stage=False,
        )
        access_logs = logs.LogGroup(
            self,
            "AccessLogs",
            log_group_name=f"/aws/apigateway/{self._stage.resource_name('api')}",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )
        http_stage = http_api.add_stage(
            "Stage",
            stage_name="$default",
            auto_deploy=True,
            throttle=apigateway.ThrottleSettings(rate_limit=20, burst_limit=40),
        )
        # The function logs every request it sees. These lines also show the ones it never saw,
        # because the gateway throttled them or could not reach it.
        resource = http_stage.node.default_child
        assert isinstance(resource, apigateway.CfnStage)
        resource.access_log_settings = apigateway.CfnStage.AccessLogSettingsProperty(
            destination_arn=access_logs.log_group_arn,
            format=json.dumps(
                {
                    "request_id": "$context.requestId",
                    "source_ip": "$context.identity.sourceIp",
                    "method": "$context.httpMethod",
                    "path": "$context.path",
                    "status": "$context.status",
                    "latency_ms": "$context.responseLatency",
                    "integration_error": "$context.integrationErrorMessage",
                }
            ),
        )
        CfnOutput(self, "ApiUrl", value=http_api.api_endpoint)
        return http_api

    def _check_before_traffic(self) -> None:
        """A new version of the API gets no traffic until it shows that it reaches its database
        and its table. If it does not, CloudFormation undoes the release."""
        version = self.api.current_version
        check = self._function("release", "release.handler", 60, 256, [])
        self.api.grant_invoke(check)
        passed = CustomResource(
            self,
            "Passed",
            resource_type="Custom::VersionCheck",
            service_token=check.function_arn,
            service_timeout=Duration.seconds(90),
            properties={"Version": version.function_arn},
        )
        # One question per version, and not one that is asked again about each. Undoing a
        # release then deletes its question. Otherwise it would ask the old version, and with
        # the database closed the stack would be stuck halfway.
        question, asked_about = passed.node.default_child, version.node.default_child
        assert isinstance(question, CfnResource)
        assert isinstance(asked_about, CfnResource)
        question.override_logical_id(f"Passed{asked_about.logical_id}")
        self.alias.node.add_dependency(passed)
