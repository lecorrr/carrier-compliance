import logging

import openai
from openai import AsyncOpenAI
from pydantic import ValidationError

from carrier_compliance.core.errors import ReaderUnavailableError, ReadingFailedError
from carrier_compliance.reader.contract import ReadDocument, Reading, to_certificate
from carrier_compliance.reader.prompt import INSTRUCTIONS, VERSION, build_input

_MAX_INPUT_CHARS = 40_000
_MAX_OUTPUT_TOKENS = 4_000
_ATTEMPTS = 2

# USD per million tokens (input, output), checked on 2026-12-22 against
# https://developers.openai.com/api/docs/pricing. A model that is not listed counts as free
# in the metric, never in the bill.
_PRICES = {"gpt-6-luna": (0.10, 0.50), "gpt-6.1-terra": (1.00, 5.00)}

_TRY_LATER = (
    openai.APIConnectionError,  # includes timeouts
    openai.RateLimitError,
    openai.InternalServerError,
)

logger = logging.getLogger(__name__)


class OpenAIReader:
    def __init__(self, client: AsyncOpenAI, model: str) -> None:
        self._client = client
        self._model = model

    async def read(self, text: str) -> Reading:
        if len(text) > _MAX_INPUT_CHARS:
            raise ReadingFailedError("the document is too long for a certificate")
        cost_micro_usd = 0.0
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                response = await self._client.responses.parse(
                    model=self._model,
                    instructions=INSTRUCTIONS,
                    input=build_input(text),
                    text_format=ReadDocument,
                    reasoning={"effort": "low"},
                    max_output_tokens=_MAX_OUTPUT_TOKENS,
                    store=False,
                )
            except _TRY_LATER as error:
                raise ReaderUnavailableError(f"OpenAI: {type(error).__name__}") from error
            except ValidationError:
                logger.warning("the model's answer broke the schema", extra={"attempt": attempt})
                continue
            if response.usage is not None:
                price_in, price_out = _PRICES.get(self._model, (0.0, 0.0))
                cost_micro_usd += response.usage.input_tokens * price_in
                cost_micro_usd += response.usage.output_tokens * price_out
            if response.output_parsed is not None:
                return Reading(
                    certificate=to_certificate(response.output_parsed),
                    read_by=f"{self._model}/{VERSION}",
                    cost_micro_usd=round(cost_micro_usd),
                )
            logger.warning(
                "the model gave no answer",
                extra={"attempt": attempt, "response_status": response.status},
            )
        raise ReadingFailedError("the model could not fill in the form")
