"""Structured logs and metrics. CloudWatch turns the metric lines into metrics by itself, so
sending one costs no network call."""

import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum

from aws_lambda_powertools.logging.formatter import LambdaPowertoolsFormatter
from aws_lambda_powertools.metrics import MetricUnit, single_metric

SERVICE = "carrier-compliance"
NAMESPACE = "CarrierCompliance"

correlation_id: ContextVar[str] = ContextVar("correlation_id", default="")


class Metric(StrEnum):
    CARRIERS_CHECKED = "CarriersChecked"
    STALE_CARRIERS = "StaleCarriers"
    CERTIFICATES_ACCEPTED = "CertificatesAccepted"
    CERTIFICATES_FOR_REVIEW = "CertificatesForReview"
    WEBHOOKS_DELIVERED = "WebhooksDelivered"
    WEBHOOKS_GAVE_UP = "WebhooksGaveUp"
    MODEL_COST_MICRO_USD = "ModelCostMicroUsd"


class _AddCorrelationId(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.correlation_id = correlation_id.get() or None
        return True


def configure_logging(*, component: str, version: str, stage: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        LambdaPowertoolsFormatter(
            service=f"{SERVICE}.{component}", version=version, stage=stage, utc=True
        )
    )
    handler.addFilter(_AddCorrelationId())
    root = logging.getLogger()
    root.handlers[:] = [handler]  # Lambda installs one of its own, which prints plain text
    root.setLevel(logging.WARNING)
    logging.getLogger("carrier_compliance").setLevel(logging.INFO)


@contextmanager
def correlated(value: str) -> Iterator[None]:
    token = correlation_id.set(value)
    try:
        yield
    finally:
        correlation_id.reset(token)


def count(metric: Metric, value: float = 1) -> None:
    with single_metric(name=metric, unit=MetricUnit.Count, value=value, namespace=NAMESPACE) as emf:
        emf.add_dimension(name="service", value=SERVICE)
