"""单股离线跟单核心引擎。

规则汇总（与需求逐条对应）：
- 两户从空仓起步，只做多：领单卖出不得超过其净持仓；跟单仓位由构造保证不为负。
- 跟单目标 = floor(领单净持仓 × 跟单比例)，单位：手。
- 核定仓位：已终结委托按终结累计成交计；未终结委托按已录明细计。
- 发单：仅当前无活动委托（未收到终结回报的委托）时可发；
  方向与手数必须等于「报单时目标 − 核定仓位」之差。
- 前单未终结：可录分笔成交、申请撤余，不能再发一单。
- 余单全成将越过当前目标时，overshoot() 给出撤余提示。
- 分笔成交按（委托号, 成交号）录入；同一成交号重送去重，不重复计仓。
- 终结回报给出最终累计成交手数，可早于明细到达；缺明细 = 终结累计 − 已录明细。
- 回报与委托量或先前回报矛盾时，整笔退回（apply_fills_report / apply_terminal 原子校验）。
- 两类回报的「校验 + 入账」在同一把锁内完成，按入账当刻的账面核对；页面快照也在锁内
  一次性复制，渲染不再读活动状态，刷新看到的是同一时点的完整账面。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from functools import wraps

BUY, SELL = "buy", "sell"
OPEN, CXL_PENDING, DONE = "OPEN", "CXL_PENDING", "DONE"

SIDE_CN = {BUY: "买入", SELL: "卖出"}
STATUS_CN = {OPEN: "已报", CXL_PENDING: "撤余待回", DONE: "已终结"}


class Reject(Exception):
    """操作或回报与现有状态矛盾，整笔退回。"""


def _pos_int(value, name: str) -> int:
    try:
        n = int(str(value).strip(), 10)
    except (TypeError, ValueError):
        raise Reject(f"{name} 必须是正整数，收到：{value!r}")
    if n <= 0:
        raise Reject(f"{name} 必须是正整数，收到：{value!r}")
    return n


def _nonneg_int(value, name: str) -> int:
    try:
        n = int(str(value).strip(), 10)
    except (TypeError, ValueError):
        raise Reject(f"{name} 必须是非负整数，收到：{value!r}")
    if n < 0:
        raise Reject(f"{name} 必须是非负整数，收到：{value!r}")
    return n


def _side(value) -> str:
    v = str(value).strip().lower()
    if v in (BUY, "b", "买", "买入"):
        return BUY
    if v in (SELL, "s", "卖", "卖出"):
        return SELL
    raise Reject(f"方向必须是 buy/sell，收到：{value!r}")


def _sign(side: str) -> int:
    return 1 if side == BUY else -1


def _locked(method):
    """同一引擎状态的所有读改写都在同一把可重入锁内完成。"""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


@dataclass
class LeadFill:
    seq: int
    side: str
    lots: int


@dataclass
class Order:
    order_id: str
    side: str
    qty: int
    seq: int
    status: str = OPEN
    fills: dict = field(default_factory=dict)  # 成交号 -> 手数
    final_cum: int | None = None               # 终结累计成交手数

    @property
    def filled(self) -> int:
        """已录明细合计。"""
        return sum(self.fills.values())

    @property
    def counted(self) -> int:
        """计入核定仓位的手数：终结后按终结累计，否则按已录明细。"""
        return self.final_cum if self.status == DONE else self.filled

    @property
    def missing(self) -> int:
        """终结后明细未齐的手数。"""
        if self.status != DONE:
            return 0
        return self.final_cum - self.filled


class Engine:
    def __init__(self):
        self._lock = threading.RLock()
        self.reset()

    # ---------- 基础 ----------

    @_locked
    def reset(self):
        self.ratio = Decimal("1")
        self.lead_fills: list[LeadFill] = []
        self.orders: dict[str, Order] = {}
        self.log: list[str] = []
        self._seq = 0

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _log(self, msg: str):
        self.log.append(msg)

    @_locked
    def note(self, msg: str):
        """旁白（样例脚本用）。"""
        self._log(f"· {msg}")

    @_locked
    def set_ratio(self, value):
        try:
            r = Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            raise Reject(f"跟单比例必须是数字，收到：{value!r}")
        if r < 0:
            raise Reject("跟单比例不能为负")
        self.ratio = r
        self._log(f"跟单比例设为 {r}，当前目标 {self.target()} 手")

    # ---------- 领单 ----------

    @_locked
    def lead_net(self) -> int:
        return sum(_sign(f.side) * f.lots for f in self.lead_fills)

    @_locked
    def add_lead_fill(self, side, lots) -> LeadFill:
        side, lots = _side(side), _pos_int(lots, "领单成交手数")
        if side == SELL and lots > self.lead_net():
            raise Reject(
                f"领单卖出 {lots} 手超过净持仓 {self.lead_net()} 手（只做多，不能卖空），整笔退回")
        f = LeadFill(self._next_seq(), side, lots)
        self.lead_fills.append(f)
        self._log(f"领单{SIDE_CN[side]} {lots} 手 → 领单净持仓 {self.lead_net()} 手，"
                  f"目标 {self.target()} 手")
        return f

    @_locked
    def del_lead_fill(self, seq) -> None:
        seq = _pos_int(seq, "序号")
        for i, f in enumerate(self.lead_fills):
            if f.seq == seq:
                removed = self.lead_fills.pop(i)
                if self.lead_net() < 0:
                    self.lead_fills.insert(i, removed)
                    raise Reject("删除该笔后领单净持仓为负，整笔退回")
                self._log(f"删除领单记录 #{seq}（{SIDE_CN[removed.side]} {removed.lots} 手）"
                          f"→ 净持仓 {self.lead_net()} 手，目标 {self.target()} 手")
                return
        raise Reject(f"领单记录 #{seq} 不存在")

    # ---------- 目标与仓位 ----------

    @_locked
    def target(self) -> int:
        """跟单目标 = floor(领单净持仓 × 比例)。"""
        return int((Decimal(self.lead_net()) * self.ratio).to_integral_value(
            rounding=ROUND_FLOOR))

    @_locked
    def position(self) -> int:
        """跟单核定仓位。"""
        return sum(_sign(o.side) * o.counted for o in self.orders.values())

    @_locked
    def diff(self) -> int:
        return self.target() - self.position()

    # ---------- 委托 ----------

    @_locked
    def active_order(self) -> Order | None:
        for o in self.orders.values():
            if o.status in (OPEN, CXL_PENDING):
                return o
        return None

    @_locked
    def can_place(self) -> bool:
        return self.active_order() is None

    @_locked
    def suggest_order_id(self) -> str:
        n = 1
        while f"F{n:03d}" in self.orders:
            n += 1
        return f"F{n:03d}"

    def _get_order(self, order_id) -> Order:
        oid = str(order_id).strip()
        if oid not in self.orders:
            raise Reject(f"委托号 {oid!r} 不存在，整笔退回")
        return self.orders[oid]

    @_locked
    def place_order(self, order_id, side, qty) -> Order:
        side, qty = _side(side), _pos_int(qty, "委托手数")
        oid = str(order_id or "").strip() or self.suggest_order_id()
        if oid in self.orders:
            raise Reject(f"委托号 {oid} 已存在，整笔退回")
        act = self.active_order()
        if act is not None:
            raise Reject(f"前单 {act.order_id} 未收到终结回报，不能再发一单，整笔退回")
        d = self.diff()
        if d == 0:
            raise Reject("目标与核定仓位一致，无需下单，整笔退回")
        need_side = BUY if d > 0 else SELL
        if side != need_side or qty != abs(d):
            raise Reject(
                f"应按报单时目标与核定仓位之差下单：{SIDE_CN[need_side]} {abs(d)} 手，"
                f"本次报 {SIDE_CN[side]} {qty} 手，整笔退回")
        o = Order(oid, side, qty, self._next_seq())
        self.orders[oid] = o
        self._log(f"发跟单委托 {oid}：{SIDE_CN[side]} {qty} 手"
                  f"（目标 {self.target()} − 仓位 {self.position()}）")
        return o

    # ---------- 分笔成交回报 ----------

    @_locked
    def apply_fills_report(self, order_id, items) -> tuple[int, int]:
        """录入一笔分笔成交回报。items: [(成交号, 手数), ...]。

        原子校验：任一明细矛盾则整笔退回，一条也不入账。校验与入账在同一把锁内、
        以入账当刻的账面（含可能已先到账的终结累计）为准，返回 (新入账笔数, 重送去重笔数)。
        """
        o = self._get_order(order_id)
        items = list(items)
        if not items:
            raise Reject("回报不含任何成交明细，整笔退回")
        seen: dict[str, int] = {}
        for tid, lots in items:
            tid = str(tid).strip()
            if not tid:
                raise Reject("成交号不能为空，整笔退回")
            lots = _pos_int(lots, "成交手数")
            if tid in seen:
                raise Reject(f"同一回报内成交号 {tid} 重复，整笔退回")
            seen[tid] = lots
        for tid, lots in seen.items():
            if tid in o.fills and o.fills[tid] != lots:
                raise Reject(
                    f"成交号 {tid} 已录 {o.fills[tid]} 手，本次报 {lots} 手，"
                    f"与先前回报矛盾，整笔退回")
        new = {t: l for t, l in seen.items() if t not in o.fills}
        dups = len(seen) - len(new)
        total_after = o.filled + sum(new.values())
        if total_after > o.qty:
            raise Reject(
                f"入账后累计明细 {total_after} 手将超过委托量 {o.qty} 手，整笔退回")
        if o.status == DONE and total_after > o.final_cum:
            raise Reject(
                f"入账后累计明细 {total_after} 手将超过终结累计 {o.final_cum} 手，整笔退回")
        o.fills.update(new)
        parts = []
        if new:
            parts.append(f"新录 {len(new)} 笔 {sum(new.values())} 手")
        if dups:
            parts.append(f"重送去重 {dups} 笔（不重复计仓）")
        self._log(f"委托 {o.order_id} 成交回报：{'，'.join(parts)}；"
                  f"已录明细 {o.filled}/{o.qty} 手")
        return len(new), dups

    # ---------- 撤余 ----------

    @_locked
    def request_cancel(self, order_id) -> Order:
        o = self._get_order(order_id)
        if o.status == DONE:
            raise Reject(f"委托 {o.order_id} 已终结，不能撤余")
        if o.status == CXL_PENDING:
            raise Reject(f"委托 {o.order_id} 已申请过撤余，等待终结回报")
        o.status = CXL_PENDING
        self._log(f"委托 {o.order_id} 申请撤余（剩余 {o.qty - o.filled} 手），等待终结回报")
        return o

    # ---------- 终结回报 ----------

    @_locked
    def apply_terminal(self, order_id, final_cum) -> Order:
        """终结回报：给出最终累计成交手数，可早于明细到达。

        校验与状态切换在同一把锁内，按受理当刻的已录明细核对；一旦受理，
        仓位改按终结累计计，该委托随即退出活动委托、不再阻塞发单。
        """
        o = self._get_order(order_id)
        final_cum = _nonneg_int(final_cum, "终结累计成交手数")
        if o.status == DONE:
            if o.final_cum == final_cum:
                self._log(f"委托 {o.order_id} 终结回报重送（累计 {final_cum} 手），忽略")
                return o
            raise Reject(
                f"委托 {o.order_id} 已终结累计 {o.final_cum} 手，本次报 {final_cum} 手，"
                f"与先前回报矛盾，整笔退回")
        if final_cum > o.qty:
            raise Reject(
                f"终结累计 {final_cum} 手超过委托量 {o.qty} 手，整笔退回")
        if final_cum < o.filled:
            raise Reject(
                f"终结累计 {final_cum} 手少于已录明细 {o.filled} 手，"
                f"与先前回报矛盾，整笔退回")
        o.status = DONE
        o.final_cum = final_cum
        miss = o.missing
        tail = f"，明细未齐缺 {miss} 手（仓位已按终结累计计入）" if miss else "，明细已齐"
        self._log(f"委托 {o.order_id} 终结：最终累计成交 {final_cum} 手{tail}")
        return o

    # ---------- 提示 ----------

    @_locked
    def overshoot(self) -> dict | None:
        """活动委托余单全成将越过当前目标时返回提示信息。"""
        o = self.active_order()
        if o is None:
            return None
        remaining = o.qty - o.filled
        if remaining <= 0:
            return None
        projected = self.position() + _sign(o.side) * remaining
        t = self.target()
        if (o.side == BUY and projected > t) or (o.side == SELL and projected < t):
            return {"order_id": o.order_id, "remaining": remaining,
                    "projected": projected, "target": t, "side": o.side}
        return None

    @_locked
    def missing_details(self) -> dict[str, int]:
        return {o.order_id: o.missing for o in self.orders.values() if o.missing > 0}

    @_locked
    def next_step(self) -> str:
        o = self.active_order()
        if o is not None:
            s = f"等待委托 {o.order_id} 的终结回报；期间可录成交、申请撤余，不能再发一单"
            if self.overshoot():
                s = f"建议先对 {o.order_id} 申请撤余；" + s
            return s
        d = self.diff()
        if d > 0:
            return f"可发下一单：买入 {d} 手"
        if d < 0:
            return f"可发下一单：卖出 {-d} 手"
        return "已对齐目标，无需操作"

    # ---------- 快照 ----------

    @_locked
    def snapshot(self) -> dict:
        """同一时点的完整账面；返回的委托/领单/日志均为脱离活动状态的副本，
        渲染期间即使有并发入账，页面也不会混入新值。"""
        act = self.active_order()
        d = self.diff()
        suggest = None
        if act is None and d != 0:
            suggest = {"side": BUY if d > 0 else SELL, "qty": abs(d),
                       "order_id": self.suggest_order_id()}
        orders = [replace(o, fills=dict(o.fills))
                  for o in sorted(self.orders.values(), key=lambda o: o.seq)]
        active = replace(act, fills=dict(act.fills)) if act is not None else None
        return {
            "ratio": str(self.ratio),
            "lead_net": self.lead_net(),
            "target": self.target(),
            "position": self.position(),
            "diff": d,
            "can_place": act is None,
            "blocked_by": act.order_id if act else None,
            "next_step": self.next_step(),
            "overshoot": self.overshoot(),
            "missing": self.missing_details(),
            "suggest": suggest,
            "active": active,
            "orders": orders,
            "lead_fills": [replace(f) for f in self.lead_fills],
            "log": list(reversed(self.log[-80:])),
            "SIDE_CN": SIDE_CN,
            "STATUS_CN": STATUS_CN,
        }
