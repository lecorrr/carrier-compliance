from collections.abc import Mapping

from aws_cdk import Duration
from aws_cdk import aws_apigatewayv2 as apigateway
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as actions
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subscriptions
from aws_cdk import aws_sqs as sqs
from constructs import Construct

_RUNBOOK = "https://github.com/lecorrr/carrier-compliance/blob/main/docs/runbook.md"
_AT_LEAST = cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
_QUIET = cloudwatch.TreatMissingData.NOT_BREACHING


class Alarms(Construct):
    """Each alarm is something a broker would notice, and names its page in the runbook. All of
    them fit in CloudWatch's free ten."""

    def __init__(
        self,
        scope: Construct,
        name: str,
        *,
        email: str | None,
        http_api: apigateway.HttpApi,
        api_alias: lambda_.Alias,
        routine: lambda_.Function,
        checks: sqs.Queue,
        dead_letters: Mapping[str, sqs.Queue],
    ) -> None:
        super().__init__(scope, name)
        self._topic = sns.Topic(self, "Topic", enforce_ssl=True)
        if email:
            self._topic.add_subscription(subscriptions.EmailSubscription(email))

        self._alarm(
            "ApiFailing",
            http_api.metric_server_error(period=Duration.minutes(5), statistic="Sum"),
            threshold=5,
            meaning="At least five requests in five minutes were answered with an error of ours.",
            page="the-api-answers-with-errors",
        )
        self._alarm(
            "ApiSlow",
            http_api.metric_latency(period=Duration.minutes(5), statistic="p95"),
            threshold=3000,
            periods=3,
            meaning="One request in twenty took over three seconds, for fifteen minutes.",
            page="the-api-is-slow",
        )
        for queue_name, queue in dead_letters.items():
            self._alarm(
                f"DeadLetters{queue_name.title()}",
                queue.metric_approximate_number_of_messages_visible(
                    period=Duration.minutes(1), statistic="Maximum"
                ),
                threshold=1,
                meaning=f"A message from {queue_name} failed every attempt and is waiting.",
                page="messages-in-a-dead-letter-queue",
            )
        self._alarm(
            "ChecksWaiting",
            checks.metric_approximate_age_of_oldest_message(
                period=Duration.minutes(5), statistic="Maximum"
            ),
            threshold=3600,
            meaning="A carrier check has been waiting for an hour.",
            page="checks-are-late",
        )
        self._alarm(
            "CarriersStale",
            cloudwatch.Metric(
                namespace="CarrierCompliance",
                metric_name="StaleCarriers",
                dimensions_map={"service": "carrier-compliance"},
                period=Duration.hours(1),
                statistic="Maximum",
            ),
            threshold=1,
            meaning="A carrier was not checked in the last 26 hours, so its status may be wrong.",
            page="checks-are-late",
        )
        self._alarm(
            "ScheduleFailing",
            # Lambda runs a failed job twice more by itself, so three errors are one job given up.
            routine.metric_errors(period=Duration.minutes(15), statistic="Sum"),
            threshold=3,
            meaning="A scheduled job failed at every attempt.",
            page="scheduled-jobs-fail",
        )
        self.new_version_fails = self._alarm(
            "NewVersionFails",
            api_alias.metric_errors(period=Duration.minutes(1), statistic="Sum"),
            threshold=1,
            meaning="The API function crashed. During a release this sends traffic back.",
            page="a-release-was-rolled-back",
        )

    def _alarm(
        self,
        name: str,
        metric: cloudwatch.IMetric,
        *,
        threshold: float,
        meaning: str,
        page: str,
        periods: int = 1,
    ) -> cloudwatch.Alarm:
        alarm = cloudwatch.Alarm(
            self,
            name,
            metric=metric,
            threshold=threshold,
            evaluation_periods=periods,
            comparison_operator=_AT_LEAST,
            treat_missing_data=_QUIET,
            alarm_description=f"{meaning} First steps: {_RUNBOOK}#{page}",
        )
        alarm.add_alarm_action(actions.SnsAction(self._topic))
        return alarm
