"""单股离线跟单页（Flask）。

运行：python app.py  →  http://localhost:5000
全部状态在内存中，重启即清空；点「重置」可手动清空。
"""
from __future__ import annotations

from flask import Flask, flash, redirect, render_template, request, url_for

from core import Engine, Reject
from sample import load_sample

app = Flask(__name__)
app.secret_key = "offline-copytrade-demo"  # 仅用于 flash 消息，离线单机使用

engine = Engine()


def _do(fn, ok_msg):
    """执行一步操作；矛盾/非法输入整笔退回并提示。"""
    try:
        result = fn()
    except Reject as e:
        flash(f"已退回：{e}", "error")
        return
    flash(ok_msg(result) if callable(ok_msg) else ok_msg, "ok")


@app.get("/")
def index():
    return render_template("index.html", s=engine.snapshot())


@app.post("/ratio")
def set_ratio():
    _do(lambda: engine.set_ratio(request.form.get("ratio", "")),
        "已更新跟单比例")
    return redirect(url_for("index"))


@app.post("/lead")
def add_lead():
    _do(lambda: engine.add_lead_fill(request.form.get("side", ""),
                                     request.form.get("lots", "")),
        "已录入领单成交")
    return redirect(url_for("index"))


@app.post("/lead/delete")
def del_lead():
    _do(lambda: engine.del_lead_fill(request.form.get("seq", "")),
        "已删除领单记录")
    return redirect(url_for("index"))


@app.post("/order")
def place_order():
    _do(lambda: engine.place_order(request.form.get("order_id", ""),
                                   request.form.get("side", ""),
                                   request.form.get("qty", "")),
        lambda o: f"已发出委托 {o.order_id}")
    return redirect(url_for("index"))


@app.post("/fills")
def apply_fills():
    """分笔成交回报：每行「成交号 手数」，整笔校验、整笔退回。"""
    order_id = request.form.get("order_id", "")
    raw = request.form.get("lines", "")
    items = []
    for ln, line in enumerate(raw.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        parts = line.replace("，", ",").replace(",", " ").split()
        if len(parts) != 2:
            flash(f"已退回：第 {ln} 行格式应为「成交号 手数」：{line!r}", "error")
            return redirect(url_for("index"))
        items.append((parts[0], parts[1]))
    _do(lambda: engine.apply_fills_report(order_id, items),
        lambda r: f"回报已入账：新录 {r[0]} 笔，重送去重 {r[1]} 笔")
    return redirect(url_for("index"))


@app.post("/cancel")
def request_cancel():
    _do(lambda: engine.request_cancel(request.form.get("order_id", "")),
        "已申请撤余，等待终结回报")
    return redirect(url_for("index"))


@app.post("/terminal")
def apply_terminal():
    _do(lambda: engine.apply_terminal(request.form.get("order_id", ""),
                                      request.form.get("final_cum", "")),
        "终结回报已入账")
    return redirect(url_for("index"))


@app.post("/reset")
def reset():
    engine.reset()
    flash("已重置：两户回到空仓", "ok")
    return redirect(url_for("index"))


@app.post("/sample")
def sample():
    engine.reset()
    try:
        load_sample(engine)
    except Exception as e:  # 样例自身断言失败不应带垮页面
        engine.reset()
        flash(f"样例加载失败：{e}", "error")
        return redirect(url_for("index"))
    flash("已载入合成样例（领单减仓 + 终结回报先到）", "ok")
    return redirect(url_for("index"))


if __name__ == "__main__":
    # 多线程处理请求：一个窗口逐笔核对明细时，另一个窗口仍可查账、录终结回报。
    # 引擎内部对每次「校验 + 入账」和每次快照都加锁，保证账面按入账时点核对。
    app.run(host="0.0.0.0", port=5000, threaded=True)
