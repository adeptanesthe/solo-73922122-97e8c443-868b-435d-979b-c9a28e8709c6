"""合成样例：领单减仓 + 终结回报先到 + 迟到/重送明细 + 矛盾回报退回。

用法：
    python3 sample.py          # 无界面跑一遍并打印最终状态
    网页上点「载入合成样例」    # 在浏览器里查看同一过程
"""
from __future__ import annotations

from core import BUY, Engine, Reject


def load_sample(eng: Engine) -> None:
    """把一段合成行情/回报序列灌入引擎（幂等前提：先 reset）。"""
    eng.note("—— 合成样例开始：两户空仓起步，只做多 ——")

    eng.note("1) 设跟单比例 0.5；领单买入 10 手")
    eng.set_ratio("0.5")
    eng.add_lead_fill(BUY, 10)          # 领单净 10 → 目标 5

    eng.note("2) 按目标差发跟单买单 5 手（F001），录两笔成交后收到终结回报")
    eng.place_order("", BUY, 5)
    eng.apply_fills_report("F001", [("T001", 2), ("T002", 3)])
    eng.apply_terminal("F001", 5)

    eng.note("3) 领单再买 4 手（净 14 → 目标 7），发买单 2 手（F002），尚未成交")
    eng.add_lead_fill(BUY, 4)
    eng.place_order("", BUY, 2)

    eng.note("4) 领单减仓卖出 6 手（净 8 → 目标 4）：F002 余 2 手若全成将到 7 手，"
             "越过新目标 → 提示撤余")
    eng.add_lead_fill("sell", 6)
    assert eng.overshoot() is not None, "样例：此时应出现撤余提示"
    eng.request_cancel("F002")

    eng.note("5) 终结回报先于明细到达：F002 撤前实际成交 1 手，累计 1 手；"
             "仓位按终结累计计 6，明细缺 1 手")
    eng.apply_terminal("F002", 1)
    assert eng.missing_details() == {"F002": 1}

    eng.note("6) 明细未齐也可发下一单：目标 4 − 仓位 6 → 卖 2 手（F003），成交并终结")
    eng.place_order("", "sell", 2)
    eng.apply_fills_report("F003", [("T101", 2)])
    eng.apply_terminal("F003", 2)

    eng.note("7) F002 迟到明细到达：补 1 手，仓位不变（已按终结累计计入）")
    eng.apply_fills_report("F002", [("T088", 1)])

    eng.note("8) 同一笔明细重送：按成交号去重，不重复计仓")
    eng.apply_fills_report("F002", [("T088", 1)])

    eng.note("9) 演示矛盾回报被整笔退回（不影响状态）")
    for label, fn in [
        ("终结累计与先前终结矛盾", lambda: eng.apply_terminal("F003", 1)),
        ("成交号与已录手数矛盾", lambda: eng.apply_fills_report("F003", [("T101", 1)])),
        ("明细超过终结累计", lambda: eng.apply_fills_report("F002", [("T099", 1)])),
    ]:
        try:
            fn()
        except Reject as e:
            eng.note(f"  退回[{label}]：{e}")
        else:  # pragma: no cover
            raise AssertionError(f"样例：{label} 应被退回")

    assert eng.position() == 4 and eng.target() == 4, "样例：终态应对齐"
    assert eng.missing_details() == {}, "样例：明细应已补齐"
    eng.note("—— 样例结束：仓位 4 手 = 目标 4 手，明细齐全 ——")


def main() -> None:
    eng = Engine()
    load_sample(eng)
    s = eng.snapshot()
    print("== 合成样例最终状态 ==")
    print(f"跟单比例   : {s['ratio']}")
    print(f"领单净持仓 : {s['lead_net']} 手")
    print(f"跟单目标   : {s['target']} 手")
    print(f"核定仓位   : {s['position']} 手")
    print(f"下一步     : {s['next_step']}")
    print("\n== 事件日志 ==")
    for line in eng.log:
        print(" ", line)


if __name__ == "__main__":
    main()
