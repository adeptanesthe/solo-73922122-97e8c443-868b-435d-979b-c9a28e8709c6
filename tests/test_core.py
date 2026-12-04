"""核心引擎规则测试。"""
import threading

import pytest

from core import BUY, CXL_PENDING, DONE, OPEN, SELL, Engine, Reject


@pytest.fixture
def eng():
    return Engine()


def buy(eng, lots):
    return eng.add_lead_fill(BUY, lots)


def sell(eng, lots):
    return eng.add_lead_fill(SELL, lots)


# ---------- 目标与比例 ----------

def test_target_floor(eng):
    eng.set_ratio("0.5")
    buy(eng, 7)
    assert eng.target() == 3  # 7*0.5=3.5 向下取整


def test_target_floor_decimal_exact(eng):
    eng.set_ratio("0.33")
    buy(eng, 10)
    assert eng.target() == 3  # 3.3 → 3


def test_ratio_negative_rejected(eng):
    with pytest.raises(Reject):
        eng.set_ratio("-0.5")


def test_lead_short_sell_rejected(eng):
    buy(eng, 5)
    with pytest.raises(Reject):
        sell(eng, 6)  # 只做多，不能卖空
    assert eng.lead_net() == 5


def test_lead_delete_recompute(eng):
    buy(eng, 10)
    f = sell(eng, 4)
    assert eng.lead_net() == 6
    eng.del_lead_fill(f.seq)
    assert eng.lead_net() == 10


# ---------- 发单规则 ----------

def test_place_order_must_match_diff(eng):
    eng.set_ratio("1")
    buy(eng, 5)
    with pytest.raises(Reject):
        eng.place_order("", BUY, 3)  # 差额是 5，不是 3
    o = eng.place_order("", BUY, 5)
    assert o.order_id == "F001"
    assert eng.position() == 0  # 未成交前不计仓


def test_place_order_wrong_side_rejected(eng):
    eng.set_ratio("1")
    buy(eng, 5)
    with pytest.raises(Reject):
        eng.place_order("", SELL, 5)


def test_no_second_order_before_terminal(eng):
    eng.set_ratio("1")
    buy(eng, 5)
    eng.place_order("", BUY, 5)
    with pytest.raises(Reject, match="不能再发一单"):
        eng.place_order("", BUY, 1)
    eng.apply_terminal("F001", 0)  # 全部撤单无成交
    eng.place_order("", BUY, 5)    # 终结后可发
    assert eng.active_order().order_id == "F002"


def test_no_order_when_aligned(eng):
    eng.set_ratio("1")
    buy(eng, 3)
    eng.place_order("", BUY, 3)
    eng.apply_fills_report("F001", [("T1", 3)])
    eng.apply_terminal("F001", 3)
    with pytest.raises(Reject):
        eng.place_order("", BUY, 1)


# ---------- 分笔成交回报 ----------

def test_fills_dedupe_resend(eng):
    eng.set_ratio("1")
    buy(eng, 5)
    eng.place_order("", BUY, 5)
    new, dup = eng.apply_fills_report("F001", [("T1", 2), ("T2", 3)])
    assert (new, dup) == (2, 0)
    assert eng.position() == 5
    new, dup = eng.apply_fills_report("F001", [("T1", 2), ("T2", 3)])  # 整笔重送
    assert (new, dup) == (0, 2)
    assert eng.position() == 5  # 不重复计仓


def test_fills_report_atomic_reject(eng):
    eng.set_ratio("1")
    buy(eng, 5)
    eng.place_order("", BUY, 5)
    eng.apply_fills_report("F001", [("T1", 2)])
    # T1 手数矛盾 + T9 本是新明细：整笔退回，T9 不得入账
    with pytest.raises(Reject):
        eng.apply_fills_report("F001", [("T1", 3), ("T9", 1)])
    assert eng.orders["F001"].fills == {"T1": 2}


def test_fills_exceed_qty_rejected(eng):
    eng.set_ratio("1")
    buy(eng, 2)
    eng.place_order("", BUY, 2)
    with pytest.raises(Reject):
        eng.apply_fills_report("F001", [("T1", 3)])
    assert eng.orders["F001"].filled == 0


def test_fills_unknown_order_rejected(eng):
    with pytest.raises(Reject):
        eng.apply_fills_report("NOPE", [("T1", 1)])


# ---------- 终结回报 ----------

def test_terminal_before_details(eng):
    """终结回报先到：仓位按终结累计计，缺明细可见，可发下一单。"""
    eng.set_ratio("1")
    buy(eng, 5)
    eng.place_order("", BUY, 5)
    eng.apply_terminal("F001", 4)          # 终结先到，明细未达
    assert eng.position() == 4             # 按终结累计计仓
    assert eng.missing_details() == {"F001": 4}
    assert eng.can_place()
    # 迟到明细分批补齐，仓位不变
    eng.apply_fills_report("F001", [("T1", 1), ("T2", 2)])
    assert eng.position() == 4
    assert eng.missing_details() == {"F001": 1}
    eng.apply_fills_report("F001", [("T3", 1)])
    assert eng.missing_details() == {}
    # 超过终结累计的明细整笔退回
    with pytest.raises(Reject):
        eng.apply_fills_report("F001", [("T4", 1)])


def test_terminal_contradictions(eng):
    eng.set_ratio("1")
    buy(eng, 5)
    eng.place_order("", BUY, 5)
    with pytest.raises(Reject):
        eng.apply_terminal("F001", 6)      # 超过委托量
    eng.apply_fills_report("F001", [("T1", 2)])
    with pytest.raises(Reject):
        eng.apply_terminal("F001", 1)      # 少于已录明细
    eng.apply_terminal("F001", 3)
    eng.apply_terminal("F001", 3)          # 重送同值：幂等
    with pytest.raises(Reject):
        eng.apply_terminal("F001", 2)      # 与先前终结矛盾
    assert eng.orders["F001"].final_cum == 3


def test_terminal_zero_fill_cancel(eng):
    eng.set_ratio("1")
    buy(eng, 5)
    eng.place_order("", BUY, 5)
    eng.request_cancel("F001")
    eng.apply_terminal("F001", 0)          # 全部撤单，无成交
    assert eng.position() == 0
    assert eng.can_place()


# ---------- 撤余与减仓情景 ----------

def test_cancel_flow(eng):
    eng.set_ratio("1")
    buy(eng, 5)
    eng.place_order("", BUY, 5)
    eng.request_cancel("F001")
    assert eng.orders["F001"].status == CXL_PENDING
    with pytest.raises(Reject):
        eng.request_cancel("F001")         # 重复撤余
    eng.apply_terminal("F001", 2)
    with pytest.raises(Reject):
        eng.request_cancel("F001")         # 已终结


def test_lead_reduction_triggers_overshoot(eng):
    """领单减仓：余单全成将越过新目标 → 提示撤余 → 终结后按新差额卖。"""
    eng.set_ratio("0.5")
    buy(eng, 10)                           # 目标 5
    eng.place_order("", BUY, 5)
    eng.apply_fills_report("F001", [("T1", 5)])
    eng.apply_terminal("F001", 5)
    buy(eng, 4)                            # 净 14 → 目标 7
    eng.place_order("", BUY, 2)            # F002
    assert eng.overshoot() is None         # 未减仓前无提示
    sell(eng, 6)                           # 净 8 → 目标 4
    ov = eng.overshoot()
    assert ov is not None and ov["order_id"] == "F002"
    assert ov["projected"] == 7 and ov["target"] == 4
    assert "撤余" in eng.next_step()
    eng.request_cancel("F002")
    eng.apply_terminal("F002", 1)          # 撤前成交 1 手，终结先到
    assert eng.position() == 6
    assert eng.missing_details() == {"F002": 1}
    # 下一单：目标 4 − 仓位 6 → 卖 2
    o = eng.place_order("", SELL, 2)
    assert o.side == SELL and o.qty == 2
    eng.apply_fills_report(o.order_id, [("T9", 2)])
    eng.apply_terminal(o.order_id, 2)
    assert eng.position() == 4 == eng.target()
    # 迟到明细补齐，不重复计仓
    eng.apply_fills_report("F002", [("T8", 1)])
    assert eng.position() == 4
    assert eng.missing_details() == {}


def test_sell_order_cannot_exceed_position(eng):
    eng.set_ratio("0.5")
    buy(eng, 4)                            # 目标 2
    eng.place_order("", BUY, 2)
    eng.apply_terminal("F001", 2)          # 仓位 2
    sell(eng, 4)                           # 目标 0
    with pytest.raises(Reject):
        eng.place_order("", SELL, 3)       # 差额只有 2
    eng.place_order("", SELL, 2)
    eng.apply_terminal("F002", 2)
    assert eng.position() == 0


# ---------- 回报交错与时点账面 ----------

def test_fills_after_terminal_cannot_exceed_final_cum(eng):
    """终结先入账、明细后到：迟到明细不得超过终结累计，且仓位始终按终结累计。"""
    eng.set_ratio("1")
    buy(eng, 10)
    eng.place_order("", BUY, 10)
    eng.apply_terminal("F001", 6)
    assert eng.position() == 6
    with pytest.raises(Reject, match="终结累计"):
        eng.apply_fills_report("F001", [("T1", 7)])   # 超过终结累计，整笔退回
    assert eng.orders["F001"].fills == {}
    assert eng.position() == 6
    eng.apply_fills_report("F001", [("T1", 4)])       # 未超，可补录
    assert eng.orders["F001"].missing == 2
    with pytest.raises(Reject):
        eng.apply_fills_report("F001", [("T2", 3)])   # 4+3=7 > 6，整笔退回
    assert eng.position() == 6


def test_fills_cannot_exceed_qty_even_when_terminal_pending(eng):
    """未终结委托：明细合计不得超过委托量。"""
    eng.set_ratio("1")
    buy(eng, 6)
    eng.place_order("", BUY, 6)
    with pytest.raises(Reject, match="委托量"):
        eng.apply_fills_report("F001", [("T1", 4), ("T2", 3)])
    assert eng.orders["F001"].fills == {}


def test_terminal_below_recorded_details_rejected_whole(eng):
    """终结累计少于已录明细合计：整笔退回，状态与仓位不变。"""
    eng.set_ratio("1")
    buy(eng, 6)
    eng.place_order("", BUY, 6)
    eng.apply_fills_report("F001", [("T1", 3), ("T2", 2)])
    with pytest.raises(Reject, match="少于已录明细"):
        eng.apply_terminal("F001", 4)
    assert eng.orders["F001"].status == OPEN
    assert eng.orders["F001"].final_cum is None
    assert eng.position() == 5
    eng.apply_terminal("F001", 5)                     # 等于已录明细，可受理
    assert eng.orders["F001"].status == DONE


def test_terminal_releases_place_block(eng):
    """终结一经受理：仓位按终结累计计，并立即解除该委托对发单的限制。"""
    eng.set_ratio("1")
    buy(eng, 6)
    eng.place_order("", BUY, 6)
    eng.apply_fills_report("F001", [("T1", 2)])
    assert not eng.can_place()
    eng.apply_terminal("F001", 2)
    assert eng.can_place()
    assert eng.position() == 2
    o = eng.place_order("", BUY, 4)                   # 明细未齐也能按新仓位报下一单
    assert o.order_id == "F002" and o.side == BUY and o.qty == 4


def test_terminal_resend_after_late_details_still_idempotent(eng):
    """原样重送终结回报：不重复计仓，也不因迟到明细而改判。"""
    eng.set_ratio("1")
    buy(eng, 5)
    eng.place_order("", BUY, 5)
    eng.apply_terminal("F001", 3)
    eng.apply_fills_report("F001", [("T1", 3)])
    assert eng.position() == 3
    eng.apply_terminal("F001", 3)
    assert eng.position() == 3
    assert eng.orders["F001"].final_cum == 3


def test_snapshot_is_point_in_time_copy(eng):
    """快照取出后，后续入账不得改变快照内容。"""
    eng.set_ratio("1")
    buy(eng, 5)
    eng.place_order("", BUY, 5)
    eng.apply_fills_report("F001", [("T1", 1)])
    snap = eng.snapshot()
    assert snap["active"].filled == 1 and snap["position"] == 1
    eng.apply_fills_report("F001", [("T2", 2)])
    eng.apply_terminal("F001", 4)
    assert snap["active"].filled == 1
    assert snap["position"] == 1
    assert snap["orders"][0].fills == {"T1": 1}
    assert eng.snapshot()["position"] == 4


def test_concurrent_fills_and_terminal_settle_at_one_ledger(eng):
    """多线程交错录入明细与终结：无论谁先入账，后者都按入账当刻的账面核对。
    明细合计 4 与终结累计 6 在任一顺序下都相容，因此两项都应受理，仓位恰为 6。"""
    eng.set_ratio("1")
    buy(eng, 10)
    eng.place_order("", BUY, 10)
    barrier = threading.Barrier(2)
    results = []

    def fill_worker():
        barrier.wait()
        results.append(eng.apply_fills_report("F001", [("T1", 2), ("T2", 2)]))

    def terminal_worker():
        barrier.wait()
        results.append(eng.apply_terminal("F001", 6))

    threads = [threading.Thread(target=fill_worker),
               threading.Thread(target=terminal_worker)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    o = eng.orders["F001"]
    assert o.status == DONE
    assert o.final_cum == 6
    assert o.filled == 4
    assert eng.position() == 6              # 按终结累计计，不重复计仓
    assert eng.missing_details() == {"F001": 2}
    with pytest.raises(Reject):             # 补明细不得超过终结累计
        eng.apply_fills_report("F001", [("T3", 3)])
    assert eng.position() == 6


def test_concurrent_incompatible_reports_are_whole_rejected(eng):
    """明细合计 8 与终结累计 6 不相容：后到的一方必须整笔退回，不得半入账。"""
    eng.set_ratio("1")
    buy(eng, 10)
    eng.place_order("", BUY, 10)
    barrier = threading.Barrier(2)

    def fill_worker():
        barrier.wait()
        try:
            eng.apply_fills_report("F001", [("T1", 4), ("T2", 4)])
        except Reject:
            pass

    def terminal_worker():
        barrier.wait()
        try:
            eng.apply_terminal("F001", 6)
        except Reject:
            pass

    threads = [threading.Thread(target=fill_worker),
               threading.Thread(target=terminal_worker)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    o = eng.orders["F001"]
    # 两种合法结局：明细(8)先到 → 终结 6 被整笔退回；或终结 6 先到 → 明细 8 被整笔退回。
    if o.status == DONE:
        assert o.final_cum == 6 and o.filled == 0
        assert eng.position() == 6
    else:
        assert o.status == OPEN and o.filled == 8
        assert eng.position() == 8
    # 任何结局都不出现「终结已受理、明细却超过终结累计」的错账。
    assert (o.final_cum or 0) >= o.filled or o.status == OPEN


def test_terminal_exactly_covering_pending_fills_is_accepted(eng):
    """终结累计等于本批明细合计时，两者无论先后都应全部入账。"""
    eng.set_ratio("1")
    buy(eng, 6)
    eng.place_order("", BUY, 6)
    eng.apply_fills_report("F001", [("T1", 3), ("T2", 3)])
    eng.apply_terminal("F001", 6)
    assert eng.orders["F001"].missing == 0
    assert eng.position() == 6


def test_concurrent_snapshots_are_self_consistent(eng):
    """并发入账期间反复取快照：每份快照内部自洽（仓位、差额、发单限制同源），
    且快照不会被后续入账改写。"""
    eng.set_ratio("1")
    buy(eng, 20)
    eng.place_order("", BUY, 20)
    stop = threading.Event()
    seen = []

    def writer():
        for i in range(1, 16):
            eng.apply_fills_report("F001", [(f"W{i}", 1)])
        eng.apply_terminal("F001", 15)

    def reader():
        while not stop.is_set():
            snap = eng.snapshot()
            counted = sum((1 if o.side == BUY else -1) * o.counted for o in snap["orders"])
            assert snap["position"] == counted
            assert snap["diff"] == snap["target"] - snap["position"]
            assert snap["can_place"] == (snap["active"] is None)
            seen.append(snap)
            if len(seen) > 200:
                break

    tw = threading.Thread(target=writer)
    readers = [threading.Thread(target=reader) for _ in range(3)]
    tw.start()
    for t in readers:
        t.start()
    tw.join()
    stop.set()
    for t in readers:
        t.join()
    assert seen
    for snap in seen[:3]:                       # 旧快照保持取数时点的值
        assert len(snap["orders"][0].fills) <= 15


# ---------- 样例脚本 ----------

def test_sample_script_consistent():
    from sample import load_sample
    eng = Engine()
    load_sample(eng)
    assert eng.position() == eng.target() == 4
    assert eng.missing_details() == {}
    assert eng.can_place()
