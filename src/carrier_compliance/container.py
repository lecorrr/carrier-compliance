"""Wires the parts together. Everything is built on first use, so a function that only sends
webhooks never needs an OpenAI key and never loads its library."""

from collections.abc import Callable
from datetime import UTC, datetime
from functools import cached_property

import httpx

from carrier_compliance.aws.bus import EventBus
from carrier_compliance.aws.clients import AwsClients
from carrier_compliance.aws.documents import DocumentStore
from carrier_compliance.aws.queues import Queue
from carrier_compliance.aws.secrets import read_secrets
from carrier_compliance.aws.table import (
    CheckHistory,
    DeliveryLog,
    FederalRecordCache,
    OnceStore,
    RateLimiter,
)
from carrier_compliance.config import Settings, build_settings, secrets_to_read
from carrier_compliance.db.session import Database
from carrier_compliance.federal.client import FederalRegister
from carrier_compliance.outbound.sender import WebhookSender
from carrier_compliance.reader.contract import CertificateReader
from carrier_compliance.reader.template_reader import TemplateReader
from carrier_compliance.security.access_tokens import AccessTokens
from carrier_compliance.security.seal import SecretBox
from carrier_compliance.services.accounts import AccountService, SessionService
from carrier_compliance.services.carriers import CarrierService
from carrier_compliance.services.certificates import CertificateDesk, CertificateService
from carrier_compliance.services.checks import CheckService
from carrier_compliance.services.outbox import OutboxPublisher
from carrier_compliance.services.routine import RoutineService
from carrier_compliance.services.webhooks import WebhookDelivery, WebhookEndpoints


def utc_now() -> datetime:
    return datetime.now(tz=UTC)


def load_settings() -> Settings:
    source = secrets_to_read()
    if source is None:
        return build_settings({})
    prefix, names = source
    return build_settings(read_secrets(AwsClients().ssm, prefix, names))


class Container:
    def __init__(
        self, settings: Settings, *, clock: Callable[[], datetime] = utc_now, pool_size: int = 5
    ) -> None:
        self.settings = settings
        self.clock = clock
        self._pool_size = pool_size
        self._aws = AwsClients()

    @cached_property
    def database(self) -> Database:
        return Database(self.settings.secret("database_url"), pool_size=self._pool_size)

    @cached_property
    def http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=httpx.Timeout(15, connect=5), headers={"user-agent": "carrier-compliance"}
        )

    @cached_property
    def records(self) -> FederalRecordCache:
        return FederalRecordCache(self._aws.dynamodb, self.settings.table_name, self.clock)

    @cached_property
    def history(self) -> CheckHistory:
        return CheckHistory(self._aws.dynamodb, self.settings.table_name, self.clock)

    @cached_property
    def delivery_log(self) -> DeliveryLog:
        return DeliveryLog(self._aws.dynamodb, self.settings.table_name, self.clock)

    @cached_property
    def once(self) -> OnceStore:
        return OnceStore(self._aws.dynamodb, self.settings.table_name, self.clock)

    @cached_property
    def limiter(self) -> RateLimiter:
        return RateLimiter(self._aws.dynamodb, self.settings.table_name, self.clock)

    @cached_property
    def documents(self) -> DocumentStore:
        return DocumentStore(self._aws.s3, self.settings.bucket_name)

    @cached_property
    def checks_queue(self) -> Queue:
        return Queue(self._aws.sqs, self.settings.checks_queue_url)

    @cached_property
    def orders_queue(self) -> Queue:
        return Queue(self._aws.sqs, self.settings.orders_queue_url)

    @cached_property
    def own_queue(self) -> Queue:
        return Queue(self._aws.sqs, self.settings.own_queue_url)

    @cached_property
    def box(self) -> SecretBox:
        return SecretBox(self.settings.secret("sealing_key"))

    @cached_property
    def tokens(self) -> AccessTokens:
        return AccessTokens(self.settings.secret("jwt_key"), self.clock)

    @cached_property
    def register(self) -> FederalRegister:
        return FederalRegister(self.http, clock=self.clock, base_url=self.settings.federal_base_url)

    @cached_property
    def reader(self) -> CertificateReader:
        if self.settings.reader == "template":
            return TemplateReader()
        from openai import AsyncOpenAI

        from carrier_compliance.reader.openai_reader import OpenAIReader

        # At worst four calls of 30 s: two attempts at an answer that fits the form, each with
        # one retry. That has to stay under the function's 150 s.
        client = AsyncOpenAI(
            api_key=self.settings.secret("openai_api_key"), timeout=30, max_retries=1
        )
        return OpenAIReader(client, self.settings.openai_model)

    @cached_property
    def outbox(self) -> OutboxPublisher:
        return OutboxPublisher(self.database, EventBus(self._aws.events, self.settings.bus_name))

    @cached_property
    def checks(self) -> CheckService:
        return CheckService(
            database=self.database,
            register=self.register,
            records=self.records,
            history=self.history,
            outbox=self.outbox,
            clock=self.clock,
        )

    @cached_property
    def carriers(self) -> CarrierService:
        return CarrierService(
            database=self.database,
            checks=self.checks_queue,
            history=self.history,
            clock=self.clock,
        )

    @cached_property
    def certificates(self) -> CertificateService:
        return CertificateService(
            database=self.database,
            documents=self.documents,
            once=self.once,
            reader=self.reader,
            checks=self.checks,
            outbox=self.outbox,
            clock=self.clock,
        )

    @cached_property
    def certificate_desk(self) -> CertificateDesk:
        return CertificateDesk(
            database=self.database,
            documents=self.documents,
            checks=self.checks,
            clock=self.clock,
        )

    @cached_property
    def sessions(self) -> SessionService:
        return SessionService(
            database=self.database, tokens=self.tokens, limiter=self.limiter, clock=self.clock
        )

    @cached_property
    def accounts(self) -> AccountService:
        return AccountService(database=self.database, tokens=self.tokens, clock=self.clock)

    @cached_property
    def webhook_endpoints(self) -> WebhookEndpoints:
        return WebhookEndpoints(
            database=self.database,
            log=self.delivery_log,
            box=self.box,
            clock=self.clock,
            allow_http=self.settings.allow_private_webhooks,
        )

    @cached_property
    def webhook_delivery(self) -> WebhookDelivery:
        return WebhookDelivery(
            database=self.database,
            orders=self.orders_queue,
            log=self.delivery_log,
            box=self.box,
            sender=WebhookSender(
                self.http, allow_private_addresses=self.settings.allow_private_webhooks
            ),
            clock=self.clock,
        )

    @cached_property
    def routine(self) -> RoutineService:
        return RoutineService(database=self.database, checks=self.checks_queue, clock=self.clock)

    async def close(self) -> None:
        if "database" in self.__dict__:
            await self.database.close()
        if "http" in self.__dict__:
            await self.http.aclose()
