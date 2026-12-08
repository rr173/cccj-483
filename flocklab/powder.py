"""Powder (flock) lot ledger, mixing and idempotency domain logic.

All weights are positive integer milligrams.  A powder *composition* is a
mapping ``{raw_batch_id: milligrams}`` describing how much of every original
raw-powder batch is present in a physical pile.  A raw lot's composition only
contains itself; a mixed tank (or a returned mixed lot) inherits every raw
batch currently in the mixing tank, with weights kept proportional after
uniform mixing.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from .coords import canonical_json
from .web import ApiError


# --------------------------------------------------------------------------- #
# validation and pure composition math
# --------------------------------------------------------------------------- #

def positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(400, "BAD_WEIGHT", f"{name} 必须是正整数毫克")
    if value <= 0:
        raise ApiError(400, "BAD_WEIGHT", f"{name} 必须是正整数毫克，收到 {value}")
    return value


def normalize_sources(sources: Any) -> dict[str, int]:
    """Validate and normalize a composition mapping to sorted positive ints."""
    if sources is None:
        return {}
    if not isinstance(sources, dict):
        raise ApiError(400, "BAD_COMPOSITION", "成分必须是 {批号: 毫克} 的映射")
    result: dict[str, int] = {}
    for batch_id, weight in sources.items():
        if not isinstance(batch_id, str) or not batch_id:
            raise ApiError(400, "BAD_COMPOSITION", f"非法批号 {batch_id!r}")
        if isinstance(weight, bool) or not isinstance(weight, int) or weight <= 0:
            raise ApiError(400, "BAD_COMPOSITION",
                           f"批号 {batch_id} 的成分重量必须是正整数毫克")
        result[batch_id] = weight
    return dict(sorted(result.items()))


def total_weight(sources: dict[str, int]) -> int:
    return sum(int(v) for v in sources.values())


def contains_batch(sources: dict[str, int], batch_id: str) -> bool:
    return int(sources.get(batch_id, 0)) > 0


def contains_any(sources: dict[str, int], batch_ids: set[str]) -> list[str]:
    return sorted(b for b in batch_ids if contains_batch(sources, b))


def split_sources(sources: dict[str, int], amount: int) -> tuple[dict[str, int], dict[str, int]]:
    """Split a composition into two piles totalling ``amount`` and the rest.

    The pile is assumed uniformly mixed, so each component is reduced in
    proportion.  Integer milligrams are allocated with the largest-remainder
    rule so that no milligram is created or lost and every component keeps a
    non-negative remainder.
    """
    amount = positive_int(amount, "split amount")
    total = total_weight(sources)
    if amount > total:
        raise ApiError(409, "INSUFFICIENT_POWDER",
                       f"需要分出 {amount}mg，但实物只有 {total}mg")
    if amount == total:
        return dict(sorted(sources.items())), {}
    taken: dict[str, int] = {}
    remainders: list[tuple[float, str]] = []
    allocated = 0
    for batch_id, weight in sorted(sources.items()):
        exact = weight * amount / total
        base = int(exact)
        taken[batch_id] = base
        allocated += base
        remainders.append((exact - base, batch_id))
    # Distribute the leftover integer milligrams to the largest fractional parts.
    leftover = amount - allocated
    for _, batch_id in sorted(remainders, key=lambda item: (-item[0], item[1])):
        if leftover <= 0:
            break
        taken[batch_id] += 1
        leftover -= 1
    remaining = {b: sources[b] - taken[b] for b in sources}
    taken = dict(sorted((b, w) for b, w in taken.items() if w > 0))
    remaining = dict(sorted((b, w) for b, w in remaining.items() if w > 0))
    assert total_weight(taken) == amount
    assert total_weight(remaining) == total - amount
    return taken, remaining


def merge_sources(*compositions: dict[str, int]) -> dict[str, int]:
    merged: dict[str, int] = {}
    for comp in compositions:
        for batch_id, weight in comp.items():
            merged[batch_id] = merged.get(batch_id, 0) + int(weight)
    return dict(sorted(merged.items()))


def content_hash(endpoint: str, body: Any) -> str:
    import hashlib

    return hashlib.sha256(canonical_json({"endpoint": endpoint, "body": body})).hexdigest()


def dumps(sources: dict[str, int]) -> str:
    return json.dumps(sources, ensure_ascii=False, sort_keys=True)


def loads(value: Any) -> dict[str, int]:
    if not value:
        return {}
    if isinstance(value, dict):
        return normalize_sources(value)
    try:
        return normalize_sources(json.loads(value))
    except (TypeError, json.JSONDecodeError) as exc:
        raise ApiError(500, "BAD_STORED_COMPOSITION", f"库存成分损坏: {exc}") from exc


# --------------------------------------------------------------------------- #
# idempotent request ledger (shared shape on both work-order and device DBs)
# --------------------------------------------------------------------------- #

def replay_or_none(
    conn: sqlite3.Connection,
    scope: str,
    request_id: str,
    hash_value: str,
) -> dict[str, Any] | None:
    """Return the stored response for a repeated request id.

    Same id + same content  -> stored response (safe retry, no double booking).
    Same id + different content -> 409 REQUEST_CONFLICT.
    """
    row = conn.execute(
        "SELECT * FROM powder_request_log WHERE scope=? AND request_id=?",
        (scope, request_id),
    ).fetchone()
    if row is None:
        return None
    if row["content_hash"] != hash_value:
        raise ApiError(
            409, "REQUEST_CONFLICT",
            f"请求号 {request_id} 已用于不同内容的操作；同号改内容被拒绝，原操作不重复记账",
            {"request_id": request_id, "scope": scope,
             "original_hash": row["content_hash"], "new_hash": hash_value},
        )
    return {"idempotent": True, **json.loads(row["response_json"])}


def record_request(
    conn: sqlite3.Connection,
    scope: str,
    request_id: str,
    endpoint: str,
    hash_value: str,
    response: dict[str, Any],
    now: str,
) -> None:
    conn.execute(
        """INSERT INTO powder_request_log(request_id,scope,endpoint,content_hash,
           response_json,created_at) VALUES(?,?,?,?,?,?)""",
        (request_id, scope, endpoint, hash_value,
         json.dumps(response, ensure_ascii=False, sort_keys=True), now),
    )


def request_id_of(body: dict[str, Any], natural_keys: list[str]) -> str:
    rid = body.get("request_id")
    if rid:
        if not isinstance(rid, str) or not rid.strip():
            raise ApiError(400, "BAD_REQUEST_ID", "request_id 必须是非空字符串")
        return rid
    for key in natural_keys:
        # 简单键直接取请求体字段；带冒号的合成业务编号（如 load:<lot>:<w>）
        # 本身就是可重放的稳定编号，直接作为请求号使用。
        if ":" in key:
            return key
        value = body.get(key)
        if value:
            return f"{key}:{value}"
    raise ApiError(400, "MISSING_REQUEST_ID",
                   f"需要 request_id 或以下业务编号之一: {natural_keys}")
