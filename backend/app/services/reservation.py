"""批量容量预留单领域服务：面向多条待分配租约的成组容量预留入口。

一个批次号对应一张批量容量预留单，单内每条租约各占一行台账，值班员可
逐条核对分到的队列席位。核心规则：

- 整组预留：按队列余量一次性为整批租约分配席位并签发接收凭据，余量
  不足时整批拒绝，保证队列确认的有效占用不超过容量上限。
- 幂等重送：同一（队列、批次、租约条目）重复送达时只认原来的席位编号，
  不重新分配、不重复占座，并发重送由写入事务串行化兜底。
- 指定席位：值班员拿到原空闲席位编号并查明未被占用后，才可把它签给
  其他租约；基线已占或仍被有效预留持有的席位一律拒绝。
- 状态流转：已预留 -> 使用中 -> 已占用；未被采用的预留可回收到已回收，
  已实际使用的席位不能被回拨。
"""
from __future__ import annotations

from typing import Any

from app.services import capacity
from app.services.base import BaseModuleService
from app.store import store


class ReservationService(BaseModuleService):
    MODULE = capacity.RESERVATION_MODULE
    ENTITY = "批量容量预留单"
    OPERATION_TERM = "预留确认"
    LIST_FIELDS = [
        "队列名称", "批次号", "租约条目", "预留单号", "席位编号",
        "接收凭据", "使用结果", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["队列名称", "批次号", "租约条目"]
    STATUS_ORDER = ["已预留", "使用中", "已占用", "已回收"]
    ACTION_RULES = {"开始使用": "使用中", "补交占用": "已占用", "回收预留": "已回收"}
    NEGATIVE_ACTIONS: list[str] = []
    TERMINAL_STATUSES = ("已占用", "已回收")
    # 动作 -> (允许的源状态, 目标状态)
    TRANSITIONS = {
        "开始使用": (("已预留",), "使用中"),
        "补交占用": (("已预留", "使用中"), "已占用"),
        "回收预留": (("已预留",), "已回收"),
    }

    # ---- 批量预留 ----

    def reserve_batch(
        self,
        queue_name: str,
        batch_no: str,
        items: list[str],
        operator: str = "",
        note: str = "",
        preferred_seat: str = "",
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        """为整组待分配租约预留席位；成功返回每条目的台账行。"""
        with store.edit(self.MODULE):
            return self._reserve_batch(
                queue_name, batch_no, items, operator, note, preferred_seat
            )

    def _reserve_batch(
        self,
        queue_name: str,
        batch_no: str,
        items: list[str],
        operator: str,
        note: str,
        preferred_seat: str,
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        queue_name, batch_no = queue_name.strip(), batch_no.strip()
        wanted = [item.strip() for item in items if item.strip()]
        if not queue_name or not batch_no or not wanted:
            return None, "队列名称、批次号、租约条目均为必填"
        queue = capacity.find_queue(queue_name)
        if queue is None:
            return None, f"队列{queue_name}不存在或已撤回，无法整组预留"
        seats = capacity.free_seats(queue)
        if seats is None:
            return None, f"队列{queue_name}容量数据无效，无法整组预留"

        ledger = store.rows(self.MODULE)
        existing = {
            row.get("租约条目"): row
            for row in ledger
            if row.get("队列名称") == queue_name and row.get("批次号") == batch_no
        }
        # 幂等：原批次重送只认各项原来的席位编号，不重新分配。
        new_items = [item for item in dict.fromkeys(wanted) if item not in existing]

        preferred_seat = preferred_seat.strip()
        if preferred_seat:
            if len(new_items) != 1:
                return None, "指定席位只适用于单条新条目"
            problem = self._seat_problem(queue, preferred_seat, seats)
            if problem:
                return None, problem
            allocation = [preferred_seat]
        else:
            allocation = seats[: len(new_items)]
        if len(allocation) < len(new_items):
            limit = capacity.capacity_of(queue)
            return None, (
                f"队列{queue_name}尚余{len(seats)}席，本批需{len(new_items)}席，"
                f"有效占用不能超过容量上限{limit}席，整批预留被拒绝"
            )

        next_id = max((int(row.get("id", 0)) for row in ledger), default=0)
        created: dict[str, dict[str, Any]] = {}
        for offset, (item, seat) in enumerate(zip(new_items, allocation), start=1):
            row = {
                "id": next_id + offset,
                "队列名称": queue_name,
                "批次号": batch_no,
                "租约条目": item,
                "预留单号": f"RSV-{batch_no}",
                "席位编号": seat,
                "接收凭据": f"VOU-{batch_no}-{item}-{seat}",
                "使用结果": "待使用",
                "负责人": operator,
                "附注": note,
                "status": "已预留",
                "pending": True,
                "abnormal": False,
            }
            ledger.append(row)
            created[item] = row
        ordered = [
            existing.get(item) or created.get(item)
            for item in dict.fromkeys(wanted)
        ]
        return [row for row in ordered if row is not None], None

    @staticmethod
    def _seat_problem(queue, seat: str, seats: list[str]) -> str | None:
        """指定席位校验：必须是原空闲席位且当前未被占用。"""
        name = queue.get("队列名称", "")
        if seat in capacity.held_seats(name):
            return f"席位{seat}仍被有效预留占用，不能签给其他租约"
        originals = capacity.original_free_seats(queue) or []
        if seat not in originals:
            return f"席位{seat}不是队列{name}的原空闲席位，不能签给其他租约"
        if seat not in seats:
            return f"席位{seat}当前不可用"
        return None

    # ---- 登记入口：租约条目支持逗号分隔的整组名单 ----

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, [f"缺少必填字段：{'、'.join(missing)}"]
        items = [
            part.strip()
            for part in str(values.get("租约条目", "")).replace("，", ",").split(",")
            if part.strip()
        ]
        rows, error = self._reserve_batch(
            str(values.get("队列名称", "")),
            str(values.get("批次号", "")),
            items,
            operator=str(values.get("负责人", "") or ""),
            note=str(values.get("附注", "") or ""),
            preferred_seat=str(values.get("席位编号", "") or ""),
        )
        if error:
            return None, [error]
        return rows[0], []

    # ---- 状态流转 ----

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        rule = self.TRANSITIONS.get(action)
        if rule is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        sources, target = rule
        status = entry.get("status")
        if status not in sources:
            if action == "回收预留" and status in ("使用中", "已占用"):
                return None, f"席位{entry.get('席位编号')}已被实际使用，不能回拨"
            return None, f"预留条目当前为{status}，不能执行{action}"
        entry["status"] = target
        entry["pending"] = target not in self.TERMINAL_STATUSES
        entry["abnormal"] = False
        if action == "补交占用":
            entry["使用结果"] = "占用结果已补交"
        elif action == "回收预留":
            entry["使用结果"] = "未采用，已回收"
        return entry, f"预留条目已{action}"
