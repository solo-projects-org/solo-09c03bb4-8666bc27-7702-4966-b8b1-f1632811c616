"""许可期逐日台账测试:建账、查询分析、随日报发布更新、失败回滚。"""

import json
import sqlite3
import time
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from tripcheck import ledger as ledger_mod
from tripcheck.app import create_app


@pytest.fixture()
def env(tmp_path):
    db_path = str(tmp_path / "test.db")
    app = create_app(db_path=db_path)
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield SimpleNamespace(client=c, db_path=db_path, app=app)


def days_ago(n):
    return (date.today() - timedelta(days=n)).isoformat()


def body(resp):
    return resp.get_data(as_text=True)


def publish(env, biz_date, site="东郊", count=10, dep_text=None, rec_text=None):
    """走完整流程发布一天日报, 返回页面文本。"""
    dep_text = dep_text or f"标段,车次,许可去向\n一标段,{count},{site}\n"
    rec_text = rec_text or f"消纳场,收车数\n{site},{count}\n"
    env.client.post("/upload",
                    data={"kind": "departures", "biz_date": biz_date, "text": dep_text})
    env.client.post("/upload",
                    data={"kind": "receipts", "biz_date": biz_date, "text": rec_text})
    env.client.post("/reconcile", data={"biz_date": biz_date})
    resp = env.client.post("/publish", data={"biz_date": biz_date},
                           follow_redirects=True)
    return body(resp)


def build(env, site="东郊", start=None, end=None, limit=100, cap=10):
    resp = env.client.post(
        "/ledger/build",
        data={
            "site": site,
            "period_start": start or days_ago(6),
            "period_end": end or days_ago(2),
            "trip_limit": str(limit),
            "missing_cap": str(cap),
        },
        follow_redirects=True,
    )
    return body(resp)


def query(sql, args, db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def wait_ledger(env, status="active", timeout=5.0):
    """等建账线程把台账置为指定状态, 返回台账行; 超时返回 None。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        rows = query("SELECT * FROM ledgers ORDER BY id DESC LIMIT 1", (), env.db_path)
        if rows and rows[0]["status"] == status:
            return rows[0]
        time.sleep(0.05)
    return None


def entries(env, ledger_id):
    return {
        r["biz_date"]: r["trips"]
        for r in query("SELECT biz_date, trips FROM ledger_entries WHERE ledger_id=?",
                       (ledger_id,), env.db_path)
    }


# ---------- 建账与查询 ----------

def test_build_ledger_and_query(env):
    """建账: 缺报日、日报未列该场记 0、同场多行相加; 查询给出三类结果。"""
    publish(env, days_ago(6), count=10)                       # 实报 10
    # 日报未列该场 -> 记 0
    publish(env, days_ago(5), count=8, site="西郊")
    # 同场多行相加: 10 + 5 = 15
    publish(env, days_ago(4),
            dep_text="标段,车次,许可去向\n一标段,15,东郊\n",
            rec_text="消纳场,收车数\n东郊,10\n东郊,5\n")
    # days_ago(3) 缺报
    publish(env, days_ago(2), count=20)                       # 实报 20

    page = build(env, site="东郊", limit=40, cap=10)
    assert "建账中" in page
    led = wait_ledger(env)
    assert led is not None and led["status"] == "active"
    assert led["report_count"] == 4

    ent = entries(env, led["id"])
    assert ent[days_ago(6)] == 10
    assert ent[days_ago(5)] == 0      # 有日报但未列该场
    assert ent[days_ago(4)] == 15     # 同场多行相加
    assert ent[days_ago(3)] is None   # 缺报
    assert ent[days_ago(2)] == 20

    page = body(env.client.get("/ledger"))
    assert days_ago(3) in page                       # 缺报日期列出
    assert "缺报日期(共 1 天)" in page
    # 累计实报: 10,10,25,25,45 -> 期末 45 > 40, 第5天确认超限
    assert f"<b>{days_ago(2)}</b>" in page
    assert "实报确认超限" in page
    # 含上界: 10,10,25,35,55 -> 第4天首超 40 -> 最早可能超限
    assert "最早可能超限" in page


def test_rule_out_exceedance(env):
    """缺报日按上界计期末仍不超上限 -> 可排除超限。"""
    publish(env, days_ago(6), count=10)
    publish(env, days_ago(2), count=20)
    build(env, limit=1000, cap=10)
    led = wait_ledger(env)
    assert led is not None
    page = body(env.client.get("/ledger"))
    assert "可排除超限" in page
    assert "实报尚无法确认" in page


def test_confirmed_only_by_reports(env):
    """实报累计已超上限 -> 仅凭实报可确认, 且日期不晚于最早可能超限日。"""
    for n, c in ((6, 30), (5, 30), (4, 30)):
        publish(env, days_ago(n), count=c)
    build(env, limit=50, cap=10)
    led = wait_ledger(env)
    assert led is not None
    page = body(env.client.get("/ledger"))
    # 实报累计 30,60 -> 第2天确认超限; 缺报日全在后, 最早可能超限也是第2天
    assert f"<b>{days_ago(5)}</b>" in page
    assert "实报确认超限" in page


def test_unconfirmed_by_reports(env):
    """实报累计不超、含上界才超 -> 有最早可能超限日, 实报尚无法确认。"""
    publish(env, days_ago(6), count=10)
    publish(env, days_ago(5), count=10)
    # 后三天缺报, cap=20 -> 含上界第4天(缺报)累计 20+20=40 > 30
    build(env, limit=30, cap=20)
    led = wait_ledger(env)
    assert led is not None
    page = body(env.client.get("/ledger"))
    assert "最早可能超限" in page
    assert "实报尚无法确认" in page
    assert "可排除超限: 缺报日即便都按上界" not in page


def test_build_validation(env):
    """非法建账参数被挡: 期未结束/起晚于止/负数/空场名。"""
    assert "须已结束" in build(env, end=days_ago(0))
    assert "须已结束" in build(env, start=days_ago(1), end=days_ago(0))
    assert "起日不能晚于止日" in build(env, start=days_ago(2), end=days_ago(6))
    assert "非负整数" in build(env, limit=-1)
    assert "非负整数" in build(env, cap=-5)
    assert "场名不能为空" in build(env, site="  ")
    # 全部失败, 不应有台账
    rows = query("SELECT * FROM ledgers", (), env.db_path)
    assert rows == []


def test_only_one_active_ledger(env):
    """连续建账: 只有最新一份是现行台账, 旧的被替换。"""
    publish(env, days_ago(4), count=10)
    build(env, limit=100)
    first = wait_ledger(env)
    assert first is not None
    build(env, limit=200)
    deadline = time.time() + 5
    second = None
    while time.time() < deadline:
        rows = query("SELECT * FROM ledgers ORDER BY id DESC LIMIT 1", (), env.db_path)
        if rows[0]["status"] == "active" and rows[0]["id"] != first["id"]:
            second = rows[0]
            break
        time.sleep(0.05)
    assert second is not None
    rows = query("SELECT status, COUNT(*) c FROM ledgers GROUP BY status", (), env.db_path)
    counts = {r["status"]: r["c"] for r in rows}
    assert counts.get("active") == 1
    assert counts.get("replaced") == 1


# ---------- 建账与发布的并发语义 ----------

def test_build_includes_reports_published_during_build(env, monkeypatch):
    """建账期间发布的期内日报, 启用时被纳入。"""
    monkeypatch.setenv("LEDGER_BUILD_DELAY", "1.0")
    publish(env, days_ago(6), count=10)
    page = build(env, limit=1000)
    assert "建账中" in page
    # 建账进行中: 期内日报仍可发布
    page = publish(env, days_ago(5), count=20)
    assert "发布成功" in page
    led = wait_ledger(env, timeout=8)
    assert led is not None and led["status"] == "active"
    assert led["report_count"] == 2
    ent = entries(env, led["id"])
    assert ent[days_ago(5)] == 20


def test_failed_build_keeps_current_ledger(env, monkeypatch):
    """建账失败: 新台账标记失败, 原现行台账继续可查。"""
    publish(env, days_ago(4), count=10)
    build(env, limit=100)
    first = wait_ledger(env)
    assert first is not None

    def boom(*a, **k):
        raise RuntimeError("模拟建账失败")

    monkeypatch.setattr(ledger_mod, "activate_ledger", boom)
    build(env, limit=200)
    failed = wait_ledger(env, status="failed")
    assert failed is not None
    assert "模拟建账失败" in (failed["error"] or "")
    # 原台账仍是现行
    rows = query("SELECT * FROM ledgers WHERE status='active'", (), env.db_path)
    assert len(rows) == 1 and rows[0]["id"] == first["id"]
    page = body(env.client.get("/ledger"))
    assert "建账失败" in page
    assert "现行台账查询" in page and "东郊" in page


# ---------- 台账启用后的增量更新 ----------

def test_publish_updates_active_ledger_same_day_only(env):
    """台账启用后, 期内发布/重发只更新当日行; 期外发布不动台账。"""
    publish(env, days_ago(6), count=10)
    publish(env, days_ago(5), count=10)
    build(env, limit=1000)
    led = wait_ledger(env)
    assert led is not None
    before = entries(env, led["id"])

    # 期内重发: 当日 10 -> 25
    page = publish(env, days_ago(5), count=25)
    assert "发布成功" in page and "同步更新现行台账" in page
    after = entries(env, led["id"])
    assert after[days_ago(5)] == 25
    for d, t in before.items():
        if d != days_ago(5):
            assert after[d] == t

    # 期内首次发布(原缺报日): 该日由缺报变为实报
    page = publish(env, days_ago(4), count=7)
    assert "同步更新现行台账" in page
    assert entries(env, led["id"])[days_ago(4)] == 7

    # 期外发布: 不触及台账
    page = publish(env, days_ago(30), count=99)
    assert "发布成功" in page and "同步更新现行台账" not in page
    assert entries(env, led["id"]) == {**after, days_ago(4): 7}


def test_publish_and_ledger_update_atomic(env, monkeypatch):
    """台账更新失败 -> 日报也不生效, 沿用原状态。"""
    publish(env, days_ago(4), count=10)
    build(env, limit=100)
    led = wait_ledger(env)
    assert led is not None

    def boom(*a, **k):
        raise RuntimeError("模拟台账更新失败")

    monkeypatch.setattr(ledger_mod, "update_ledger_on_publish", boom)
    page = publish(env, days_ago(4), count=55)
    assert "已回滚" in page
    # 日报未被替换: 仍是旧内容
    rows = query("SELECT detail FROM reports WHERE biz_date=?", (days_ago(4),), env.db_path)
    assert len(rows) == 1
    assert json.loads(rows[0]["detail"])["total_out"] == 10
    # 台账行也未变
    assert entries(env, led["id"])[days_ago(4)] == 10


# ---------- 纯逻辑单元测试 ----------

def test_analyze_pure():
    entries = [("2026-11-01", 10), ("2026-11-02", None), ("2026-11-03", 25)]
    a = ledger_mod.analyze(entries, trip_limit=30, missing_cap=15)
    assert a["missing_dates"] == ["2026-11-02"]
    # 含上界: 10, 25, 50 -> 11-02 首超 30? 25 不超, 11-03 50 超
    assert a["earliest_possible"] == "2026-11-03"
    # 实报: 10, 10, 35 -> 11-03 确认
    assert a["earliest_confirmed"] == "2026-11-03"
    a = ledger_mod.analyze(entries, trip_limit=100, missing_cap=15)
    assert a["earliest_possible"] is None and a["earliest_confirmed"] is None
    assert a["total_actual"] == 35 and a["total_max"] == 50


def test_validate_params_boundary():
    p = ledger_mod.validate_params(
        " 东郊 ", days_ago(3), days_ago(1), " 100 ", "5")
    assert p["site"] == "东郊"
    assert p["trip_limit"] == 100 and p["missing_cap"] == 5
    with pytest.raises(ledger_mod.LedgerInputError):
        ledger_mod.validate_params("场", days_ago(1), days_ago(0), 1, 1)
    with pytest.raises(ledger_mod.LedgerInputError):
        ledger_mod.validate_params("场", "2026-13-01", "2026-12-01", 1, 1)
    with pytest.raises(ledger_mod.LedgerInputError):
        ledger_mod.validate_params("场", days_ago(3), days_ago(1), "abc", 1)
