# 批量容量预留单业务测试：Q11 整组预留、幂等重送、凭据核验与席位回收。
import concurrent.futures

from app.services import SERVICES
from app.services import capacity
from app.store import store


def reservation_svc():
    return SERVICES["reservation"]


def lease_svc():
    return SERVICES["lease"]


def queue_svc():
    return SERVICES["queue"]


def make_queue(name, capacity_no, baseline):
    entry, missing = queue_svc().create_entry(
        {"队列名称": name, "最大长度": str(capacity_no), "当前积压": str(baseline)}
    )
    assert entry is not None, missing
    return entry


def make_lease(lease_no, queue_name="", seat=""):
    entry, missing = lease_svc().create_entry(
        {
            "租约编号": lease_no,
            "任务类型": "批量预留测试",
            "分配时间": "2026-12-04",
            "队列名称": queue_name,
            "席位编号": seat,
        }
    )
    assert entry is not None, missing
    return entry


def batch_rows(queue_name, batch_no):
    return [
        row
        for row in store.rows("reservation")
        if row.get("队列名称") == queue_name and row.get("批次号") == batch_no
    ]


class TestBatchReservationScenario:
    """需求场景：Q11 共 5 席已占 3 席，B11 整组预留 X、Y 的完整生命周期。"""

    def test_q11_b11_full_lifecycle(self):
        svc = reservation_svc()
        queue = capacity.find_queue("Q11")
        assert queue is not None
        assert capacity.capacity_of(queue) == 5
        assert capacity.baseline_of(queue) == 3
        # Q11 尚余 2 席。
        assert capacity.free_seats(queue) == ["Q11-S4", "Q11-S5"]

        # 调度员为 B11 整组预留 X、Y，取回两张不同的席位凭条。
        rows, error = svc.reserve_batch("Q11", "B11", ["X", "Y"], operator="调度员")
        assert error is None
        assert [row["席位编号"] for row in rows] == ["Q11-S4", "Q11-S5"]
        vouchers = [row["接收凭据"] for row in rows]
        assert all(vouchers) and len(set(vouchers)) == 2
        assert {row["预留单号"] for row in rows} == {"RSV-B11"}
        assert all(row["status"] == "已预留" for row in rows)
        assert capacity.effective_occupancy(capacity.find_queue("Q11")) == 5

        # 重新打开同一批并送回原名单：每一笔仍占原来的席位，凭条不变。
        again, error = svc.reserve_batch("Q11", "B11", ["X", "Y"])
        assert error is None
        assert [row["席位编号"] for row in again] == ["Q11-S4", "Q11-S5"]
        assert [row["接收凭据"] for row in again] == vouchers
        assert len(batch_rows("Q11", "B11")) == 2

        # 另一组申请 Q11 的余量：有效占用已到容量上限，整批拒绝。
        rows, error = svc.reserve_batch("Q11", "B12", ["P"])
        assert rows is None and "容量上限" in error
        assert batch_rows("Q11", "B12") == []

        # 接单工具用 X 的凭条开始工作（确认迟到），随后离线。
        x_row = next(r for r in batch_rows("Q11", "B11") if r["租约条目"] == "X")
        entry, message = svc.run_action(x_row["id"], "开始使用")
        assert entry is not None and entry["status"] == "使用中", message

        # 普通登记请求最后的余量：占 Y 的席位归属不符，无席位/无凭据也都被拒。
        ordinary = make_lease("L-ORD", "Q11", "Q11-S5")
        result, message = lease_svc().run_action(ordinary["id"], "租约确认")
        assert result is None and "不符" in message
        no_seat = make_lease("L-ORD2", "Q11")
        result, message = lease_svc().run_action(no_seat["id"], "租约确认")
        assert result is None and "接收凭据" in message
        fake_seat = make_lease("L-ORD3", "Q11", "Q11-S9")
        result, message = lease_svc().run_action(fake_seat["id"], "租约确认")
        assert result is None and "接收凭据" in message

        # 实际使用的 X 不能被回拨。
        result, message = svc.run_action(x_row["id"], "回收预留")
        assert result is None and "不能回拨" in message

        # Y 的归属仍可独立核对。
        y_row = next(r for r in batch_rows("Q11", "B11") if r["租约条目"] == "Y")
        assert y_row["席位编号"] == "Q11-S5"
        assert y_row["status"] == "已预留"
        assert y_row["接收凭据"]
        assert capacity.held_seats("Q11")["Q11-S5"]["租约条目"] == "Y"

        # 接单工具补交 X 的占用结果：租约确认核验席位凭据，使用结果回写预留台账。
        lease_x = make_lease("X", "Q11", "Q11-S4")
        entry, message = lease_svc().run_action(lease_x["id"], "租约确认")
        assert entry is not None and entry["status"] == "已确认", message
        x_after = store.find("reservation", x_row["id"])
        assert x_after["status"] == "已占用"
        assert "X" in x_after["使用结果"]

        # 回收未被采用的预留（Y），腾出原空闲席位。
        entry, message = svc.run_action(y_row["id"], "回收预留")
        assert entry is not None and entry["status"] == "已回收", message
        assert capacity.free_seats(capacity.find_queue("Q11")) == ["Q11-S5"]

        # 值班员拿到原空闲席位编号并查明未被占用后，签给新租约。
        rows, error = svc.reserve_batch(
            "Q11", "B13", ["Z"], operator="值班员乙", preferred_seat="Q11-S5"
        )
        assert error is None
        assert rows[0]["席位编号"] == "Q11-S5"
        lease_z = make_lease("Z", "Q11", "Q11-S5")
        entry, message = lease_svc().run_action(lease_z["id"], "租约确认")
        assert entry is not None and entry["status"] == "已确认", message
        assert capacity.effective_occupancy(capacity.find_queue("Q11")) == 5

        # 队列确认：有效占用未超过容量上限，可以确认。
        q11 = next(row for row in store.rows("queue") if row.get("队列名称") == "Q11")
        entry, message = queue_svc().run_action(q11["id"], "队列确认")
        assert entry is not None, message

    def test_concurrent_resend_keeps_original_seats(self):
        make_queue("Q-C1", 4, 2)
        svc = reservation_svc()

        def send():
            return svc.reserve_batch("Q-C1", "BC", ["M", "N"])

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: send(), range(2)))
        for rows, error in results:
            assert error is None
            assert [row["席位编号"] for row in rows] == ["Q-C1-S3", "Q-C1-S4"]
        # 并发重送只认原来的席位编号，整批仍是两条台账。
        assert len(batch_rows("Q-C1", "BC")) == 2
        assert capacity.effective_occupancy(capacity.find_queue("Q-C1")) == 4


class TestReservationRules:
    def test_lease_confirm_requires_actual_voucher(self):
        make_queue("Q-V1", 2, 0)
        # 没有任何预留的席位：无实际接收凭据，拒绝确认。
        lease = make_lease("L-V1", "Q-V1", "Q-V1-S1")
        result, message = lease_svc().run_action(lease["id"], "租约确认")
        assert result is None and "接收凭据" in message
        # 先办预留拿到凭条后即可确认。
        rows, error = reservation_svc().reserve_batch("Q-V1", "BV1", ["L-V1"])
        assert error is None and rows[0]["席位编号"] == "Q-V1-S1"
        entry, message = lease_svc().run_action(lease["id"], "租约确认")
        assert entry is not None and entry["status"] == "已确认", message

    def test_lease_confirm_checks_ownership(self):
        make_queue("Q-V2", 2, 0)
        rows, error = reservation_svc().reserve_batch("Q-V2", "BV2", ["A"])
        assert error is None
        # 租约 B 冒用 A 的席位：归属不符，拒绝确认。
        lease = make_lease("B", "Q-V2", rows[0]["席位编号"])
        result, message = lease_svc().run_action(lease["id"], "租约确认")
        assert result is None and "不符" in message

    def test_queue_confirm_rejects_overrun(self):
        queue = make_queue("Q-G1", 1, 0)
        rows, error = reservation_svc().reserve_batch("Q-G1", "BG1", ["G"])
        assert error is None
        # 人为抬高基线占用，使有效占用超过容量上限。
        with store.edit("queue"):
            for row in store.rows("queue"):
                if row.get("队列名称") == "Q-G1":
                    row["当前积压"] = "1"
        result, message = queue_svc().run_action(queue["id"], "队列确认")
        assert result is None and "容量上限" in message

    def test_preferred_seat_must_be_original_free_and_unheld(self):
        make_queue("Q-S1", 3, 1)
        svc = reservation_svc()
        # 基线已占席位不能签出。
        rows, error = svc.reserve_batch("Q-S1", "BS1", ["K"], preferred_seat="Q-S1-S1")
        assert rows is None and "原空闲席位" in error
        # 正常预留占掉 Q-S1-S2。
        rows, error = svc.reserve_batch("Q-S1", "BS2", ["K"])
        assert error is None and rows[0]["席位编号"] == "Q-S1-S2"
        # 仍被有效预留持有的席位不能签给别的租约。
        rows, error = svc.reserve_batch("Q-S1", "BS3", ["J"], preferred_seat="Q-S1-S2")
        assert rows is None and "占用" in error
        # 查明未被占用的原空闲席位可以签出。
        rows, error = svc.reserve_batch("Q-S1", "BS4", ["J"], preferred_seat="Q-S1-S3")
        assert error is None and rows[0]["席位编号"] == "Q-S1-S3"

    def test_reclaim_only_for_unused_reservation(self):
        make_queue("Q-R1", 2, 0)
        svc = reservation_svc()
        rows, error = svc.reserve_batch("Q-R1", "BR1", ["U"])
        assert error is None
        entry, message = svc.run_action(rows[0]["id"], "回收预留")
        assert entry is not None and entry["status"] == "已回收", message
        # 已回收的席位回到可分配池。
        assert capacity.free_seats(capacity.find_queue("Q-R1")) == [
            "Q-R1-S1",
            "Q-R1-S2",
        ]
        # 已回收是终态，不能再补交占用。
        result, message = svc.run_action(rows[0]["id"], "补交占用")
        assert result is None

    def test_create_entry_accepts_comma_separated_group(self):
        make_queue("Q-F1", 3, 0)
        svc = reservation_svc()
        entry, missing = svc.create_entry(
            {"队列名称": "Q-F1", "批次号": "BF1", "租约条目": "E1，E2", "负责人": "调度员"}
        )
        assert entry is not None, missing
        rows = batch_rows("Q-F1", "BF1")
        assert [row["租约条目"] for row in rows] == ["E1", "E2"]
        assert len({row["接收凭据"] for row in rows}) == 2

    def test_create_entry_rejects_over_capacity_group(self):
        make_queue("Q-F2", 1, 0)
        entry, missing = reservation_svc().create_entry(
            {"队列名称": "Q-F2", "批次号": "BF2", "租约条目": "E1,E2"}
        )
        assert entry is None
        assert any("容量上限" in message for message in missing)
        assert batch_rows("Q-F2", "BF2") == []
