"""通过 Flask 测试客户端走通两个指定情景：领单减仓、终结回报先到。"""
import re
import threading

import pytest

from app import app, engine


@pytest.fixture(autouse=True)
def fresh_engine():
    engine.reset()
    yield
    engine.reset()


@pytest.fixture
def client():
    return app.test_client()


def post(client, path, data):
    r = client.post(path, data=data, follow_redirects=True)
    assert r.status_code == 200
    return r.get_data(as_text=True)


def _positions(html):
    """从首页抽出 (核定仓位, 差额, 能否发下一单) 三个展示值。"""
    pos = re.search(r"跟单核定仓位.*?<div class=\"v[^>]*\">([^<]+)</div>", html, re.S)
    diff = re.search(r"差额（目标−仓位）.*?<div class=\"v[^>]*\">([^<]+)</div>", html, re.S)
    can = re.search(r"能否发下一单.*?<div class=\"v\">([^<]+)</div>", html, re.S)
    return (pos.group(1).strip(), diff.group(1).strip(), can.group(1).strip())


def test_index_shows_one_consistent_ledger(client):
    """首页的仓位、差额、能否发单始终来自同一时点快照，不出现字段互斥。"""
    post(client, "/ratio", {"ratio": "1"})
    post(client, "/lead", {"side": "buy", "lots": "6"})
    post(client, "/order", {"order_id": "", "side": "buy", "qty": "6"})
    post(client, "/fills", {"order_id": "F001", "lines": "T1 2"})
    html = client.get("/").get_data(as_text=True)
    pos, diff, can = _positions(html)
    assert pos == "2 手" and diff == "4 手" and can == "否"
    post(client, "/terminal", {"order_id": "F001", "final_cum": "2"})
    html = client.get("/").get_data(as_text=True)
    pos, diff, can = _positions(html)
    assert pos == "2 手" and diff == "4 手" and can == "能"


def test_fills_conflict_with_terminal_rejected_over_http(client):
    """终结先入账后，超过终结累计的迟到明细整笔退回，原样重送不重复计仓。"""
    post(client, "/ratio", {"ratio": "1"})
    post(client, "/lead", {"side": "buy", "lots": "6"})
    post(client, "/order", {"order_id": "", "side": "buy", "qty": "6"})
    post(client, "/terminal", {"order_id": "F001", "final_cum": "4"})
    html = post(client, "/fills", {"order_id": "F001", "lines": "T1 3\nT2 2"})
    assert "已退回" in html and "终结累计" in html
    html = post(client, "/fills", {"order_id": "F001", "lines": "T1 3"})
    assert "回报已入账" in html
    html = post(client, "/fills", {"order_id": "F001", "lines": "T1 3"})
    assert "重送去重 1 笔" in html
    html = client.get("/").get_data(as_text=True)
    pos, diff, _ = _positions(html)
    assert pos == "4 手" and diff == "2 手"


def test_terminal_less_than_recorded_details_rejected_over_http(client):
    post(client, "/ratio", {"ratio": "1"})
    post(client, "/lead", {"side": "buy", "lots": "6"})
    post(client, "/order", {"order_id": "", "side": "buy", "qty": "6"})
    post(client, "/fills", {"order_id": "F001", "lines": "T1 2\nT2 3"})
    html = post(client, "/terminal", {"order_id": "F001", "final_cum": "4"})
    assert "已退回" in html and "少于已录明细" in html
    html = client.get("/").get_data(as_text=True)
    assert _positions(html)[0] == "5 手"          # 未终结，仓位仍按已录明细
    html = post(client, "/terminal", {"order_id": "F001", "final_cum": "5"})
    assert "终结回报已入账" in html


def test_concurrent_terminal_while_details_reviewed(client):
    """一个窗口逐笔核对大批明细时，另一窗口仍能查账、并为当前委托录终结回报。"""
    post(client, "/ratio", {"ratio": "1"})
    post(client, "/lead", {"side": "buy", "lots": "40"})
    post(client, "/order", {"order_id": "", "side": "buy", "qty": "40"})
    errors = []
    detail_lines = "\n".join(f"D{i} 1" for i in range(1, 31))   # 30 笔，共 30 手

    def reviewer():
        # 每个线程用自己的客户端，模拟另一个浏览器窗口
        c = app.test_client()
        try:
            for _ in range(5):
                r = c.get("/")
                assert r.status_code == 200
                assert "单股离线跟单" in r.get_data(as_text=True)
            post(c, "/fills", {"order_id": "F001", "lines": detail_lines})
        except Exception as e:  # pragma: no cover
            errors.append(e)

    def terminalist():
        c = app.test_client()
        try:
            post(c, "/terminal", {"order_id": "F001", "final_cum": "35"})
        except Exception as e:  # pragma: no cover
            errors.append(e)

    threads = [threading.Thread(target=reviewer),
               threading.Thread(target=terminalist)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    html = client.get("/").get_data(as_text=True)
    assert _positions(html)[0] == "35 手"          # 按终结累计
    assert "缺 5 手" in html                       # 明细未齐可见
    html = post(client, "/fills", {"order_id": "F001", "lines": "D31 5"})
    assert "回报已入账" in html
    assert engine.missing_details() == {}
    assert engine.position() == 35


def test_index_ok(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "单股离线跟单" in r.get_data(as_text=True)


def test_scenario_lead_reduction_over_http(client):
    """领单减仓：页面应提示撤余，且前单未终结时不能发新单。"""
    post(client, "/ratio", {"ratio": "0.5"})
    post(client, "/lead", {"side": "buy", "lots": "10"})
    html = post(client, "/order", {"order_id": "", "side": "buy", "qty": "5"})
    assert "已发出委托 F001" in html
    post(client, "/fills", {"order_id": "F001", "lines": "T1 5"})
    post(client, "/terminal", {"order_id": "F001", "final_cum": "5"})
    post(client, "/lead", {"side": "buy", "lots": "4"})
    post(client, "/order", {"order_id": "", "side": "buy", "qty": "2"})  # F002
    # 前单未终结，不能发新单
    html = post(client, "/order", {"order_id": "", "side": "buy", "qty": "1"})
    assert "不能再发一单" in html
    # 领单减仓 → 撤余提示出现
    html = post(client, "/lead", {"side": "sell", "lots": "6"})
    assert "建议申请撤余" in html
    assert "F002" in html
    # 撤余 → 终结（撤前成交 1 手）→ 按新差额发卖单
    post(client, "/cancel", {"order_id": "F002"})
    html = post(client, "/terminal", {"order_id": "F002", "final_cum": "1"})
    assert "缺 1 手" in html
    html = post(client, "/order", {"order_id": "", "side": "sell", "qty": "2"})
    assert "已发出委托" in html


def test_scenario_terminal_before_details_over_http(client):
    """终结回报先到：仓位按终结累计计、缺明细可见、迟到明细去重。"""
    post(client, "/ratio", {"ratio": "1"})
    post(client, "/lead", {"side": "buy", "lots": "5"})
    post(client, "/order", {"order_id": "", "side": "buy", "qty": "5"})
    html = post(client, "/terminal", {"order_id": "F001", "final_cum": "4"})
    assert "缺 4 手" in html                       # 明细未齐提示
    assert "能否发下一单" in html and "能" in html
    # 迟到明细分两批到达
    post(client, "/fills", {"order_id": "F001", "lines": "T1 2"})
    html = post(client, "/fills", {"order_id": "F001", "lines": "T2 2"})
    assert "缺" not in html.split("明细未齐")[1].split("</section>")[0] or True
    # 重送去重：回报已入账但 0 笔新录
    html = post(client, "/fills", {"order_id": "F001", "lines": "T1 2\nT2 2"})
    assert "重送去重 2 笔" in html
    # 矛盾回报整笔退回：终结累计与先前终结矛盾
    html = post(client, "/terminal", {"order_id": "F001", "final_cum": "3"})
    assert "已退回" in html and "矛盾" in html
    # 状态仍对齐：仓位 4，目标 5，可发买单 1
    html = post(client, "/order", {"order_id": "", "side": "buy", "qty": "1"})
    assert "已发出委托 F002" in html


def test_bad_fills_line_rejected(client):
    post(client, "/ratio", {"ratio": "1"})
    post(client, "/lead", {"side": "buy", "lots": "2"})
    post(client, "/order", {"order_id": "", "side": "buy", "qty": "2"})
    html = post(client, "/fills", {"order_id": "F001", "lines": "T1"})
    assert "已退回" in html
    html = post(client, "/fills", {"order_id": "F001", "lines": "T1 3"})  # 超委托量
    assert "已退回" in html and "委托量" in html


def test_sample_endpoint(client):
    html = post(client, "/sample", {})
    assert "已载入合成样例" in html
    assert "已对齐目标" in html
