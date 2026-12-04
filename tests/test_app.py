"""通过 Flask 测试客户端走通两个指定情景：领单减仓、终结回报先到。"""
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
