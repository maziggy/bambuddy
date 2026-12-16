"""The hand-written ``camera_snapshot`` MCP tool: one camera frame as an image.

The generated tools leave the camera snapshot route out on purpose: it answers
with a file, and a model would get only "N bytes of image/jpeg" back. This
tool calls the same route with the caller's own API key (the route takes one
in a header since #3707, so no stream token is minted), and returns the frame
as an MCP image. The route's own checks apply: ``camera:view`` and the key's
printer scope.

The frame is scaled down before it is returned: a model needs to see whether a
print has failed, not every pixel, and a smaller image costs far less of its
context.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import mcp_types as types
from PIL import Image

from backend.app.core.config import settings as app_settings
from backend.app.core.permissions import Permission
from backend.app.mcp_server.summaries import SummaryTool, without_nulls
from backend.app.mcp_server.tools import check_arguments

if TYPE_CHECKING:
    from backend.app.mcp_server.endpoint import RestCaller

logger = logging.getLogger(__name__)

_API = app_settings.api_prefix
DEFAULT_MAX_SIZE = 1024
_MIN_SIZE = 256
_MAX_SIZE = 1920
_JPEG_QUALITY = 80


@dataclass(frozen=True)
class ImageTool(SummaryTool):
    """A hand-written tool whose handler builds the whole result, image content included.

    Listed and permission-checked like a summary tool; only ``run`` differs, since the
    summary tools answer with JSON text and this one does not.
    """

    handler: Callable[[RestCaller, dict[str, Any]], Awaitable[types.CallToolResult]]

    async def run(self, caller: RestCaller, arguments: dict[str, Any]) -> types.CallToolResult:
        arguments = without_nulls(arguments)
        check_arguments(self.input_schema, arguments)
        return await self.handler(caller, arguments)


def _error(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(text=message)], is_error=True)


def scale_jpeg(data: bytes, max_size: int) -> tuple[bytes, int, int]:
    """``data`` as a JPEG whose longer side is at most ``max_size`` pixels."""
    with Image.open(io.BytesIO(data)) as image:
        image = image.convert("RGB")
        image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        image.save(out, format="JPEG", quality=_JPEG_QUALITY, optimize=True)
        return out.getvalue(), image.width, image.height


async def _camera_snapshot(caller: RestCaller, arguments: dict[str, Any]) -> types.CallToolResult:
    printer_id = int(arguments["printer_id"])
    max_size = int(arguments.get("max_size") or DEFAULT_MAX_SIZE)

    response = await caller.request("GET", f"{_API}/printers/{printer_id}/camera/snapshot")
    retry_after = response.headers.get("retry-after")
    if response.status_code == 503 and retry_after:
        # The live view holds the camera and has no frame yet; it will in a moment.
        seconds = retry_after if retry_after.isdigit() else "a few"
        return _error(f"The camera is not ready yet: its live view is still starting. Try again in {seconds} seconds.")
    if response.status_code >= 400:
        # The route's own message (printer not found, camera unreachable).
        try:
            payload = response.json()
        except ValueError:
            payload = None
        detail = payload.get("detail") if isinstance(payload, dict) else None
        return _error(f"HTTP {response.status_code}: {detail or 'the camera did not return a frame'}")
    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if not content_type.startswith("image/") or not response.content:
        return _error(f"The camera returned {len(response.content)} bytes of {content_type or 'unknown data'}")

    try:
        data, width, height = await asyncio.to_thread(scale_jpeg, response.content, max_size)
    except Exception:  # noqa: BLE001 - a frame Pillow cannot read is reported, not raised
        logger.warning("MCP camera_snapshot: frame from printer %s could not be decoded", printer_id, exc_info=True)
        return _error("The camera returned a frame that could not be decoded")

    captured = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return types.CallToolResult(
        content=[
            types.ImageContent(data=base64.b64encode(data).decode("ascii"), mime_type="image/jpeg"),
            types.TextContent(text=f"Camera frame of printer {printer_id}, {width}x{height}, captured {captured}."),
        ]
    )


CAMERA_SNAPSHOT_TOOL = ImageTool(
    name="camera_snapshot",
    title="Camera snapshot",
    description=(
        "One current frame from a printer's camera, as an image, to check a print by eye: whether the "
        "part is still on the plate, spaghetti, a blob on the nozzle, an empty or cluttered plate. "
        "Taking it may switch the chamber light on for the picture. The image is sent to the model "
        "provider of the assistant that calls this tool, like any other tool result."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "printer_id": {"type": "integer", "minimum": 1, "description": "The printer whose camera to read"},
            "max_size": {
                "type": "integer",
                "minimum": _MIN_SIZE,
                "maximum": _MAX_SIZE,
                "description": f"Longer side of the returned image in pixels (default {DEFAULT_MAX_SIZE})",
            },
        },
        "required": ["printer_id"],
        "additionalProperties": False,
    },
    permissions=frozenset({Permission.CAMERA_VIEW.value}),
    handler=_camera_snapshot,
)
