"""Hand-written MCP tools that sum up what the generated ones return in full.

A model answers "what are my printers doing?" better from one compact list
than from a printer list plus one large status document per printer. These
tools read through the same REST routes as the generated tools, with the
caller's credentials, so they see exactly the printers and queue items the
caller's key may see.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import mcp_types as types
from jsonschema import Draft202012Validator

from backend.app.core.config import settings as app_settings
from backend.app.core.permissions import Permission
from backend.app.mcp_server.tools import InvalidArguments

if TYPE_CHECKING:
    from backend.app.mcp_server.endpoint import RestCaller

_API = app_settings.api_prefix
_STATUS_CONCURRENCY = 8


@dataclass(frozen=True)
class SummaryTool:
    name: str
    title: str
    description: str
    input_schema: dict[str, Any]
    permissions: frozenset[str]
    handler: Callable[[RestCaller, dict[str, Any]], Awaitable[Any]]

    @property
    def annotations(self) -> types.ToolAnnotations:
        return types.ToolAnnotations(
            title=self.title, read_only_hint=True, destructive_hint=False, open_world_hint=False
        )

    def visible_to(self, permissions: frozenset[str] | None) -> bool:
        return permissions is None or bool(self.permissions & permissions)

    async def run(self, caller: RestCaller, arguments: dict[str, Any]) -> types.CallToolResult:
        # The SDK does not check arguments against the input schema, and these
        # values reach the handlers directly (no route validates them first).
        errors = sorted(Draft202012Validator(self.input_schema).iter_errors(arguments), key=lambda e: list(e.path))
        if errors:
            where = ".".join(str(part) for part in errors[0].path)
            raise InvalidArguments(f"{where}: {errors[0].message}" if where else errors[0].message)
        result = await self.handler(caller, arguments)
        text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        return types.CallToolResult(content=[types.TextContent(text=text)], structured_content=result)


def _temperatures(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not raw:
        return {}
    keep = ("nozzle", "nozzle_target", "nozzle_2", "nozzle_2_target", "bed", "bed_target", "chamber", "chamber_target")
    return {key: raw[key] for key in keep if raw.get(key) is not None}


def _filament(status: dict[str, Any]) -> list[dict[str, Any]]:
    slots = []
    for unit in status.get("ams") or []:
        for tray in unit.get("tray") or []:
            if not tray.get("tray_type"):
                continue
            slots.append(
                {
                    "ams": unit.get("id"),
                    "slot": tray.get("id"),
                    "type": tray.get("tray_sub_brands") or tray.get("tray_type"),
                    "color": tray.get("tray_color"),
                    "remain_percent": tray.get("remain"),
                }
            )
    for tray in status.get("vt_tray") or []:
        if tray.get("tray_type"):
            slots.append(
                {
                    "external": True,
                    "type": tray.get("tray_sub_brands") or tray.get("tray_type"),
                    "color": tray.get("tray_color"),
                }
            )
    return slots


def _printer_summary(printer: dict[str, Any], status: dict[str, Any] | None, error: str | None) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "id": printer.get("id"),
        "name": printer.get("name"),
        "model": printer.get("model"),
        "location": printer.get("location"),
        "active": printer.get("is_active"),
    }
    if status is None:
        summary["status_error"] = error
        return summary
    remaining = status.get("remaining_time")
    summary.update(
        {
            "connected": status.get("connected"),
            "state": status.get("state"),
            "job": status.get("subtask_name") or status.get("current_print"),
            "progress_percent": status.get("progress"),
            "remaining_minutes": remaining,
            "layer": (
                f"{status.get('layer_num')}/{status.get('total_layers')}" if status.get("total_layers") else None
            ),
            "temperatures": _temperatures(status.get("temperatures")),
            "errors": [{"code": e.get("code"), "severity": e.get("severity")} for e in status.get("hms_errors") or []],
            "door_open": status.get("door_open"),
            "filament": _filament(status),
        }
    )
    return {key: value for key, value in summary.items() if value not in (None, [], {})}


async def _printer_overview(caller: RestCaller, arguments: dict[str, Any]) -> dict[str, Any]:
    printers = await caller.get_json(f"{_API}/printers/")
    wanted = arguments.get("printer_id")
    if wanted is not None:
        printers = [p for p in printers if p.get("id") == wanted]
    limit = asyncio.Semaphore(_STATUS_CONCURRENCY)

    async def one(printer: dict[str, Any]) -> dict[str, Any]:
        async with limit:
            response = await caller.request("GET", f"{_API}/printers/{printer['id']}/status")
        if response.status_code >= 400:
            return _printer_summary(printer, None, f"HTTP {response.status_code}")
        return _printer_summary(printer, response.json(), None)

    summaries = await asyncio.gather(*(one(p) for p in printers))
    states = Counter(s.get("state") or ("offline" if s.get("connected") is False else "unknown") for s in summaries)
    return {"printer_count": len(summaries), "states": dict(states), "printers": list(summaries)}


_QUEUE_STATUSES = ("pending", "printing", "completed", "failed", "skipped", "cancelled")


def _queue_item(item: dict[str, Any]) -> dict[str, Any]:
    summary = {
        "id": item.get("id"),
        "name": item.get("archive_name") or item.get("library_file_name"),
        "status": item.get("status"),
        "printer_id": item.get("printer_id"),
        "printer_name": item.get("printer_name"),
        "target_model": item.get("target_model"),
        "position": item.get("position"),
        "scheduled_time": item.get("scheduled_time"),
        "manual_start": item.get("manual_start") or None,
        "waiting_reason": item.get("waiting_reason"),
        "started_at": item.get("started_at"),
        "completed_at": item.get("completed_at"),
        "error": item.get("error_message"),
    }
    return {key: value for key, value in summary.items() if value is not None}


async def _queue_overview(caller: RestCaller, arguments: dict[str, Any]) -> dict[str, Any]:
    statuses = arguments.get("status") or ["pending", "printing"]
    params: dict[str, Any] = {"status": ",".join(statuses)}
    if arguments.get("printer_id") is not None:
        params["printer_id"] = int(arguments["printer_id"])
    items = await caller.get_json(f"{_API}/queue/", params=params)
    limit = int(arguments.get("limit") or 50)  # the schema allows 3.0 as an integer
    return {
        "total": len(items),
        "by_status": dict(Counter(item.get("status") for item in items)),
        "items": [_queue_item(item) for item in items[:limit]],
        "truncated": len(items) > limit,
    }


SUMMARY_TOOLS: tuple[SummaryTool, ...] = (
    SummaryTool(
        name="printer_overview",
        title="Printer overview",
        description=(
            "Every printer you may see, in one list: connection, state, current job, progress, minutes left, "
            "layer, temperatures, HMS errors and loaded filament. Start here for any question about the printers."
        ),
        input_schema={
            "type": "object",
            "properties": {"printer_id": {"type": "integer", "minimum": 1, "description": "Only this printer"}},
            "additionalProperties": False,
        },
        permissions=frozenset({Permission.PRINTERS_READ.value}),
        handler=_printer_overview,
    ),
    SummaryTool(
        name="queue_overview",
        title="Print queue overview",
        description=(
            "The print queue in short: counts by status and the items in dispatch order, with the printer or "
            "model each waits for, when it is scheduled and why it has not started. Defaults to pending and "
            "printing items."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "status": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(_QUEUE_STATUSES)},
                    "description": "Statuses to include (default: pending, printing)",
                },
                "printer_id": {"type": "integer", "description": "Only items for this printer (-1: unassigned)"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Most items to list"},
            },
            "additionalProperties": False,
        },
        permissions=frozenset({Permission.QUEUE_READ_OWN.value, Permission.QUEUE_READ_ALL.value}),
        handler=_queue_overview,
    ),
)
