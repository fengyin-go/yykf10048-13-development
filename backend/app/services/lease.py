"""租约分配领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from typing import Any

from app.services import capacity
from app.services.base import BaseModuleService
from app.store import store


class LeaseService(BaseModuleService):
    MODULE = "lease"
    ENTITY = "租约"
    OPERATION_TERM = "租约确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["租约编号", "任务类型", "分配时间", "过期时间", "队列名称", "席位编号", "负责人", "附注"]
    REQUIRED_FIELDS = ["租约编号", "任务类型", "分配时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"租约确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def after_create(self, entry):
        ttype = entry.get("任务类型", "")
        for row in store.rows("quota"):
            if row.get("配额名称", "") == ttype:
                rem = int(row.get("剩余额度", 0))
                if rem <= 0:
                    entry["abnormal"] = True
                    entry["附注"] = "配额已用完"
                else:
                    row["剩余额度"] = str(rem - 1)
                break

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "租约确认":
            entry = store.find(self.MODULE, entry_id)
            if entry is not None and str(entry.get("队列名称") or "").strip():
                problem = self._seat_problem(entry)
                if problem:
                    return None, problem
        return super()._run_action(entry_id, action)

    @staticmethod
    def _seat_problem(entry: dict[str, Any]) -> str | None:
        """租约确认前置核验：队列租约只能使用预留台账里有实际接收凭据的席位。"""
        queue_name = str(entry.get("队列名称", "")).strip()
        seat = str(entry.get("席位编号") or "").strip()
        if not seat:
            return "队列租约缺少席位编号，租约确认只能使用有实际接收凭据的席位"
        if capacity.find_queue(queue_name) is None:
            return f"队列{queue_name}不存在或已撤回，无法租约确认"
        item = capacity.held_seats(queue_name).get(seat)
        if item is None or not str(item.get("接收凭据") or "").strip():
            return f"席位{seat}没有实际接收凭据，租约确认只能使用有实际接收凭据的席位"
        if item.get("租约条目") != entry.get("租约编号"):
            return (
                f"席位{seat}归属批次{item.get('批次号')}的{item.get('租约条目')}，"
                f"与租约{entry.get('租约编号')}不符"
            )
        overrun = capacity.capacity_overrun(capacity.find_queue(queue_name))
        if overrun:
            return overrun
        return None

    def after_action(self, entry, action):
        if action == "租约确认" and str(entry.get("队列名称") or "").strip():
            # 使用结果回写预留台账：席位转已占用，凭据保持可查。
            seat = str(entry.get("席位编号") or "").strip()
            item = capacity.held_seats(str(entry.get("队列名称", "")).strip()).get(seat)
            if item is not None and item.get("租约条目") == entry.get("租约编号"):
                item["status"] = "已占用"
                item["pending"] = False
                item["使用结果"] = f"租约{entry.get('租约编号')}已确认占用"
        if action == "回收确认" or entry.get("status") == "已撤回":
            dr = store.rows("deadletter")
            did = max((int(r.get("id", 0)) for r in dr), default=0) + 1
            dr.append({"id": did, "死信编号": f"DL-{entry['id']}",
                "原始队列": entry.get("任务类型", ""), "失败原因": "租约超时未确认",
                "重投次数": 0, "负责人": entry.get("负责人", ""), "附注": "",
                "status": "草稿", "pending": True, "abnormal": True})
