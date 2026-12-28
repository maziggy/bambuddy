"""Segment-exact matching of public media routes (#612).

``PUBLIC_API_PATTERNS`` used to be matched against the raw request path with
substring semantics in the auth middleware, which silently exempted any future
route whose path merely *contained* a pattern. The helpers here instead derive
the exempted routes from the application's real route table: a pattern only
exempts a route whose path template contains the pattern's segments verbatim
(a trailing slash in a pattern requires at least one further segment). A
request whose *parameter value* merely contains e.g. "thumbnail" does NOT
match.
"""

import logging
import re
from collections.abc import Iterator, Sequence

from starlette.routing import BaseRoute

try:  # fastapi >= 0.163 wraps included routers lazily; this flattens them
    from fastapi.routing import iter_route_contexts
except ImportError:  # fastapi < 0.163: routes are already flat APIRoute objects
    iter_route_contexts = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# Route patterns that are public (read-only display data). Needed because
# browsers load images/videos via <img src> and <video src>, which don't
# include Authorization headers.
PUBLIC_API_PATTERNS = [
    # Thumbnails
    "/thumbnail",  # /archives/{id}/thumbnail, /library/files/{id}/thumbnail
    "/plate-thumbnail/",  # /archives/{id}/plate-thumbnail/{plate_id}
    # Images and media
    "/photos/",  # /archives/{id}/photos/{filename}
    "/project-image/",  # /archives/{id}/project-image/{path}
    "/qrcode",  # /archives/{id}/qrcode
    "/timelapse",  # /archives/{id}/timelapse (video)
    "/cover",  # /printers/{id}/cover
    "/cover-image",  # /projects/{id}/cover-image — loaded via <img> with a ?token= media credential (previously matched by the "/cover" substring)
    "/icon",  # /external-links/{id}/icon
    # Camera (streams loaded via <img> tag)
    "/camera/stream",  # /printers/{id}/camera/stream
    "/camera/snapshot",  # /printers/{id}/camera/snapshot
    "/overlay-status",  # /printers/{id}/overlay-status
    "/overlay-stream-grant",  # Exchanges a scoped overlay share for a single camera connection
    # Slicer token-authenticated downloads — protocol handlers (bambustudioopen://,
    # orcaslicer://) cannot send auth headers. These endpoints validate a short-lived
    # download token in the URL path instead.
    "/dl/",  # /archives/{id}/dl/{token}/{filename}, /library/files/{id}/dl/{token}/{filename}
    # Obico ML API fetches JPEG frames by one-shot nonce (issue #172 follow-up).
    # The nonce itself is the credential: 32-byte random, single-use, ~30s TTL.
    "/obico/cached-frame/",  # /obico/cached-frame/{nonce}
]


def compile_route_template_regex(template: str) -> re.Pattern[str]:
    """Compile a route template into an anchored request-path regex.

    Mirrors Starlette's path conversion: ``{param}`` matches a single
    segment (``[^/]+``), ``{param:path}`` matches the rest of the path
    (``.+``), literal segments are escaped.
    """
    parts: list[str] = []
    for segment in template.strip("/").split("/"):
        if re.fullmatch(r"\{[A-Za-z_][A-Za-z0-9_]*(?::[^}]+)?\}", segment) is None:
            parts.append(re.escape(segment))
        elif segment.endswith(":path}"):
            parts.append(".+")
        else:
            parts.append("[^/]+")
    return re.compile("^/" + "/".join(parts) + "$")


def template_contains_pattern_segments(template: str, pattern: str) -> bool:
    """True when the pattern's segments appear contiguously in the template.

    A trailing slash in the pattern (e.g. ``/dl/``) additionally requires at
    least one further template segment after the matched window, mirroring
    the old substring semantics where ``/dl/`` only matched paths with
    something after it. Segments are compared verbatim, so a *parameter
    value* containing e.g. "thumbnail" can never satisfy a pattern.
    """
    template_segments = [segment for segment in template.split("/") if segment]
    pattern_segments = [segment for segment in pattern.split("/") if segment]
    if not pattern_segments:
        return False
    requires_tail = pattern.endswith("/")
    for index in range(len(template_segments) - len(pattern_segments) + 1):
        window = template_segments[index : index + len(pattern_segments)]
        if window != pattern_segments:
            continue
        if requires_tail and index + len(pattern_segments) >= len(template_segments):
            continue
        return True
    return False


def iter_route_paths(routes: Sequence[BaseRoute]) -> Iterator[str]:
    """Yield the full request paths of a FastAPI route table.

    fastapi 0.163+ wraps included routers in ``_IncludedRouter`` objects that
    carry no ``path`` attribute — ``iter_route_contexts`` flattens them and its
    ``RouteContext.path`` carries the mounted (prefixed) path. Older fastapi
    exposes flat ``APIRoute`` objects with a ``path`` attribute directly.
    """
    if iter_route_contexts is not None:
        for context in iter_route_contexts(routes):
            path = context.path
            if isinstance(path, str):
                yield path
        return
    for route in routes:
        path = getattr(route, "path", None)
        if isinstance(path, str):
            yield path


def public_media_route_regexes(routes: Sequence[BaseRoute]) -> tuple[re.Pattern[str], ...]:
    """Derive the public media route matchers from a route table (#612).

    Walk the given routes and select every ``/api/`` route whose path template
    contains a :data:`PUBLIC_API_PATTERNS` entry as whole path segments. Each
    selected template is compiled to an anchored regex; the auth middleware
    matches request paths against those — the public surface is an explicit,
    auditable list derived from real routes instead of substring luck.
    """
    compiled: list[re.Pattern[str]] = []
    seen: set[str] = set()
    for template in iter_route_paths(routes):
        if not template.startswith("/api/"):
            continue
        if template in seen:
            continue
        if not any(template_contains_pattern_segments(template, pattern) for pattern in PUBLIC_API_PATTERNS):
            continue
        seen.add(template)
        compiled.append(compile_route_template_regex(template))
    logger.info(
        "auth_middleware: %d public media route templates exempt from the JWT check",
        len(compiled),
    )
    return tuple(compiled)
