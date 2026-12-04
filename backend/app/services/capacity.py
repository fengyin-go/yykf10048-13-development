"""队列席位台账与容量核算：队列、批量预留、租约三个模块共用的席位规则。

席位编号形如 ``Q11-S4``；``当前积压`` 视为基线已占（S1..S积压数），
``(积压数, 最大长度]`` 区间才是原空闲席位。有效占用 = 基线已占 + 处于
``ACTIVE_RESERVATION_STATUSES`` 的预留条目数，任何确认动作都不得让它
超过队列容量上限。
"""
from __future__ import annotations

from typing import Any

from app.store import store

QUEUE_MODULE = "queue"
RESERVATION_MODULE = "reservation"
ACTIVE_RESERVATION_STATUSES = ("已预留", "使用中", "已占用")


def parse_int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def find_queue(queue_name: str) -> dict[str, Any] | None:
    """按名称找到在册队列；已撤回的队列不再接受预留与确认。"""
    name = (queue_name or "").strip()
    for row in store.rows(QUEUE_MODULE):
        if row.get("队列名称") == name and row.get("status") != "已撤回":
            return row
    return None


def seat_no(queue_name: str, number: int) -> str:
    return f"{queue_name}-S{number}"


def capacity_of(queue: dict[str, Any]) -> int | None:
    return parse_int(queue.get("最大长度"))


def baseline_of(queue: dict[str, Any]) -> int | None:
    return parse_int(queue.get("当前积压"))


def original_free_seats(queue: dict[str, Any]) -> list[str] | None:
    """原空闲席位编号：基线已占之外、容量上限之内的席位。"""
    capacity, baseline = capacity_of(queue), baseline_of(queue)
    if capacity is None or baseline is None:
        return None
    name = queue.get("队列名称", "")
    return [seat_no(name, n) for n in range(baseline + 1, capacity + 1)]


def held_seats(queue_name: str) -> dict[str, dict[str, Any]]:
    """当前仍被有效预留条目占用的席位：席位编号 -> 预留台账行。"""
    held: dict[str, dict[str, Any]] = {}
    for row in store.rows(RESERVATION_MODULE):
        if (
            row.get("队列名称") == queue_name
            and row.get("status") in ACTIVE_RESERVATION_STATUSES
            and row.get("席位编号")
        ):
            held[row["席位编号"]] = row
    return held


def free_seats(queue: dict[str, Any]) -> list[str] | None:
    """可分配席位：原空闲且当前未被任何有效预留占用。"""
    seats = original_free_seats(queue)
    if seats is None:
        return None
    held = held_seats(queue.get("队列名称", ""))
    return [seat for seat in seats if seat not in held]


def effective_occupancy(queue: dict[str, Any]) -> int | None:
    """有效占用数 = 基线已占 + 有效预留条目数；容量数据缺失时返回 None。"""
    baseline = baseline_of(queue)
    if baseline is None:
        return None
    return baseline + len(held_seats(queue.get("队列名称", "")))


def capacity_overrun(queue: dict[str, Any]) -> str | None:
    """队列确认守卫：有效占用超过容量上限时返回提示，否则 None。"""
    capacity, effective = capacity_of(queue), effective_occupancy(queue)
    if capacity is None or effective is None:
        return None
    if effective > capacity:
        name = queue.get("队列名称", "")
        return f"队列{name}有效占用{effective}席，超过容量上限{capacity}席，无法队列确认"
    return None
