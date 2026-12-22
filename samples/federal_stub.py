"""Stands in for data.transportation.gov on the local stack. It answers the queries the client
sends, in the portal's own formats, and can be told to misbehave."""

import asyncio
import re
from datetime import UTC, datetime
from enum import StrEnum

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from carrier_compliance.federal.client import AUTHORITIES, FILINGS, NOTICES, PREVIOUS
from samples.world import Row, build_world

_NUMBERS = re.compile(r"^(usdot_number|dot_number) in \(('\d+'(?:,'\d+')*)\)$")


class Fault(StrEnum):
    NONE = "none"
    DOWN = "down"
    SLOW = "slow"
    COLUMN_RENAMED = "column_renamed"


class FaultIn(BaseModel):
    fault: Fault
    seconds: float = 20


def create_app() -> FastAPI:
    app = FastAPI()
    app.state.fault = FaultIn(fault=Fault.NONE)
    app.state.requests = 0

    @app.put("/_fault")
    async def set_fault(body: FaultIn) -> FaultIn:
        app.state.fault = body
        return body

    @app.get("/_requests")
    async def count_requests() -> dict[str, int]:
        return {"requests": app.state.requests}

    @app.get("/{dataset}.json")
    async def query(dataset: str, request: Request) -> list[Row]:
        app.state.requests += 1
        fault: FaultIn = app.state.fault
        if fault.fault is Fault.DOWN:
            raise HTTPException(503)
        if fault.fault is Fault.SLOW:
            await asyncio.sleep(fault.seconds)
        rows = _answer(dataset, request.query_params["$where"], request.query_params["$select"])
        if fault.fault is Fault.COLUMN_RENAMED:
            return [{name.replace("usdot_", "dot_"): row[name] for name in row} for row in rows]
        return rows

    return app


def _answer(dataset: str, where: str, select: str) -> list[Row]:
    data = build_world(datetime.now(tz=UTC).date())
    rows = {
        AUTHORITIES.id: data.authorities,
        FILINGS.id: data.filings,
        NOTICES.id: data.notices,
        PREVIOUS.id: data.previous,
    }.get(dataset)
    match = _NUMBERS.match(where)
    if rows is None or match is None:
        raise HTTPException(400 if rows else 404)
    key, wanted = match[1], set(match[2].replace("'", "").split(","))
    if any(key not in row for row in rows):
        raise HTTPException(400)
    columns = select.split(",")
    return [
        {name: row[name] for name in columns if name in row} for row in rows if row[key] in wanted
    ]
