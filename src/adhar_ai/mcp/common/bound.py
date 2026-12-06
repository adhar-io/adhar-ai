"""Keep every tool reply small enough to cross the wire.

The streamable-HTTP transport answers a call with ONE server-sent event, and the
MCP SDK puts the reply in it twice: as `structuredContent` and again as the
JSON text block. The client's SSE parser (httpx2) refuses an event over 1 MiB
(`DEFAULT_MAX_EVENT_SIZE_BYTES`). A reply past that is not truncated, it is
LOST: the client reports "SSE stream ended without a response" and the caller
cannot tell a too-large answer from a dead server.

That is what happened on GCP (2026-12-06): `list_pods` for `adhar-system`
returned 482 pod summaries, the call failed, the runtime marked the cluster
domain unhealthy, and the reconnect that followed took the runtime's lifespan
down with it (see `runtime/toolbox.py`). So no reply may exceed
`MAX_REPLY_BYTES` of JSON; past it, the largest list in the reply is cut and the
reply SAYS so — `truncated: true`, `reply_truncated` names each list with what was returned and the
total, and `hint` tells the model how to ask a narrower question.
"""

from __future__ import annotations

import json
from typing import Any

#: The bound on one reply's JSON. Sent twice per event and escaped once more in
#: the text block, so 256 KiB of JSON stays well inside the 1 MiB event limit.
MAX_REPLY_BYTES = 256 * 1024

_HINT = (
    "This reply was cut to fit the transport. Narrow the question (a namespace, a "
    "label selector, a smaller `limit`) to see the rest."
)


def _size(value: Any) -> int:
    return len(json.dumps(value, default=str, separators=(",", ":")).encode())


def _lists(value: Any, path: tuple[Any, ...] = (), depth: int = 0) -> list[tuple[Any, ...]]:
    """Paths to every list inside dicts, up to a few levels down."""
    found: list[tuple[Any, ...]] = []
    if depth > 4 or not isinstance(value, dict):
        return found
    for key, item in value.items():
        if isinstance(item, list):
            found.append((*path, key))
        elif isinstance(item, dict):
            found.extend(_lists(item, (*path, key), depth + 1))
    return found


def _get(value: Any, path: tuple[Any, ...]) -> Any:
    for key in path:
        value = value[key]
    return value


def _set(value: Any, path: tuple[Any, ...], item: Any) -> None:
    for key in path[:-1]:
        value = value[key]
    value[path[-1]] = item


def _copy_path(value: dict[str, Any], path: tuple[Any, ...]) -> None:
    """Shallow-copy the dicts along `path` so the caller's object is not mutated."""
    node = value
    for key in path[:-1]:
        node[key] = dict(node[key])
        node = node[key]


def bound_reply(result: Any, limit: int = MAX_REPLY_BYTES) -> Any:
    """`result`, or a copy cut to fit `limit` bytes of JSON that says it was cut."""
    if not isinstance(result, dict) or _size(result) <= limit:
        return result
    out: dict[str, Any] = dict(result)
    truncated: dict[str, dict[str, int]] = {}
    for _ in range(64):
        size = _size(out)
        if size <= limit:
            break
        paths = [p for p in _lists(out) if len(_get(out, p)) > 0]
        if not paths:
            break
        path = max(paths, key=lambda p: _size(_get(out, p)))
        items = _get(out, path)
        # Proportional cut, repeated until it fits: converges in a few rounds.
        keep = min(len(items) - 1, max(0, int(len(items) * limit * 0.9 / size)))
        _copy_path(out, path)
        _set(out, path, items[:keep])
        parent = _get(out, path[:-1])
        if parent.get("count") == len(items):
            parent["count"] = keep  # a count that described the uncut list
        name = ".".join(str(k) for k in path)
        total = truncated.get(name, {}).get("total", len(items))
        truncated[name] = {"returned": keep, "total": total}
    out["truncated"] = True
    out["reply_truncated"] = truncated
    out["hint"] = _HINT
    if _size(out) > limit:
        # Nothing list-shaped left to cut (one enormous string, say): say so
        # rather than send something the client cannot read.
        return {
            "error": f"the reply was {_size(result)} bytes, over the {limit}-byte limit",
            "reply_truncated": truncated,
            "hint": _HINT,
        }
    return out
