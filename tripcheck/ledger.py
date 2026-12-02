"""许可期逐日台账:建账、查询分析、随日报发布增量更新。

台账针对一个消纳场和一个已结束的许可期(含首尾):
- 期内每一天一行; 有已发布日报的日期记当日该场实报车次(日报内同场多行相加,
  日报未列该场记 0), 无日报的日期为缺报(车次未知, 查询时按 0~缺报日上界计)。
- 任一时刻最多一份「现行」(active)台账; 建账异步进行, 期间期内日报仍可正常
  发布/重发; 新台账在启用事务中重新读取届时已生效的日报, 启用成功才替换现行
  台账, 建账失败则现行台账保持不变。
- 台账启用后, 期内日报发布/重发在同一事务中只取当日新日报更新台账对应行,
  日报与台账一起生效, 任一步失败都整体回滚、沿用原状态。
"""

import json
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta

MAX_PERIOD_DAYS = 366
BUILD_STUCK_MINUTES = 10  # 建账超过该时长仍未完成, 视为卡死, 允许重建


class LedgerInputError(ValueError):
    """建账参数不合法。"""


def parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


def daterange(start, end):
    d = start
    while d <= end:
        yield d.isoformat()
        d += timedelta(days=1)


def validate_params(site, period_start, period_end, trip_limit, missing_cap,
                    today=None):
    """校验并规范化建账参数, 返回 dict; 不合法抛 LedgerInputError。"""
    site = (site or "").strip()
    if not site:
        raise LedgerInputError("场名不能为空")
    if len(site) > 50:
        raise LedgerInputError("场名过长(不超过50字)")
    try:
        start = parse_date(period_start)
        end = parse_date(period_end)
    except (TypeError, ValueError):
        raise LedgerInputError("许可期起止日格式不正确")
    if start > end:
        raise LedgerInputError("许可期起日不能晚于止日")
    if (end - start).days + 1 > MAX_PERIOD_DAYS:
        raise LedgerInputError(f"许可期过长(不超过{MAX_PERIOD_DAYS}天)")
    today = today or date.today()
    if end >= today:
        raise LedgerInputError("许可期须已结束(止日须早于今天)")
    try:
        limit = int(str(trip_limit).strip())
        cap = int(str(missing_cap).strip())
    except (TypeError, ValueError):
        raise LedgerInputError("累计车次上限与缺报日上界须为整数")
    if limit < 0 or cap < 0:
        raise LedgerInputError("累计车次上限与缺报日上界须为非负整数")
    return {
        "site": site,
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "trip_limit": limit,
        "missing_cap": cap,
    }


def site_trips(report_detail, site):
    """从日报快照中汇总某场当日车次(同场多行相加; 未列该场为 0)。"""
    return sum(int(s["count"]) for s in report_detail["sites"] if s["site"] == site)


def compute_entries(reports, site, period_start, period_end):
    """生成逐日台账行。reports: {biz_date: 日报 detail dict}。

    返回 [(biz_date, trips|None), ...]: 有日报的日期记该场实报车次
    (日报未列该场为 0), 无日报的日期为缺报(trips=None)。
    """
    entries = []
    for d in daterange(parse_date(period_start), parse_date(period_end)):
        if d in reports:
            entries.append((d, site_trips(reports[d], site)))
        else:
            entries.append((d, None))
    return entries


def analyze(entries, trip_limit, missing_cap):
    """对逐日台账做超限分析。entries 按日期升序: [(biz_date, trips|None)]。

    - 缺报日车次未知, 按 0~缺报日上界计: 累计实报(缺报按 0)是累计下限,
      实报加缺报上界是累计上限。
    - earliest_possible: 按上界计累计最早超过上限的日期; 若按上界计整个
      许可期都未超过上限, 则可排除超限, 为 None。
    - earliest_confirmed: 仅凭实报(缺报按 0)累计最早超过上限的日期;
      若仅凭实报未超过上限, 则实报尚无法确认, 为 None。
    """
    missing, rows = [], []
    cum_actual = cum_max = 0
    earliest_possible = earliest_confirmed = None
    possible_cum_max = confirmed_cum_actual = None
    for biz_date, trips in entries:
        cum_actual += trips or 0
        cum_max += trips if trips is not None else missing_cap
        if trips is None:
            missing.append(biz_date)
        if earliest_possible is None and cum_max > trip_limit:
            earliest_possible = biz_date
            possible_cum_max = cum_max
        if earliest_confirmed is None and cum_actual > trip_limit:
            earliest_confirmed = biz_date
            confirmed_cum_actual = cum_actual
        rows.append({
            "biz_date": biz_date,
            "trips": trips,
            "cum_actual": cum_actual,
            "cum_max": cum_max,
        })
    return {
        "missing_dates": missing,
        "earliest_possible": earliest_possible,
        "possible_cum_max": possible_cum_max,
        "earliest_confirmed": earliest_confirmed,
        "confirmed_cum_actual": confirmed_cum_actual,
        "rows": rows,
        "total_actual": cum_actual,
        "total_max": cum_max,
    }


def activate_ledger(conn, ledger_id, now_str):
    """启用新台账: 读取届时已生效的期内日报, 生成逐日行并切换现行台账。

    调用方须在同一连接上管理事务(BEGIN ... COMMIT/ROLLBACK); 本函数失败
    抛异常, 由调用方回滚, 原现行台账不受影响。返回纳入的日报数。
    """
    ledger = conn.execute(
        "SELECT * FROM ledgers WHERE id=?", (ledger_id,)).fetchone()
    if ledger is None or ledger["status"] != "building":
        raise RuntimeError("台账不存在或不在建账中")
    rows = conn.execute(
        "SELECT biz_date, detail FROM reports WHERE biz_date BETWEEN ? AND ?",
        (ledger["period_start"], ledger["period_end"]),
    ).fetchall()
    reports = {r["biz_date"]: json.loads(r["detail"]) for r in rows}
    entries = compute_entries(
        reports, ledger["site"], ledger["period_start"], ledger["period_end"])
    conn.execute("DELETE FROM ledger_entries WHERE ledger_id=?", (ledger_id,))
    conn.executemany(
        "INSERT INTO ledger_entries (ledger_id, biz_date, trips) VALUES (?,?,?)",
        [(ledger_id, d, t) for d, t in entries],
    )
    conn.execute("UPDATE ledgers SET status='replaced' WHERE status='active'")
    conn.execute(
        "UPDATE ledgers SET status='active', activated_at=?, report_count=?"
        " WHERE id=?",
        (now_str, len(reports), ledger_id),
    )
    return len(reports)


def build_ledger_in_thread(db_path, ledger_id, delay=0.0):
    """后台建账: (可选延迟, 供演示建账期间发布日报)后在单个事务中启用新台账。

    建账期间不持有任何数据库锁, 期内日报可正常发布/重发; 启用事务读取的是
    届时已生效的日报, 因此建账期间发布的日报也会被纳入。建账失败只把本台账
    标记为 failed, 现行台账保持不变。
    """

    def worker():
        if delay > 0:
            time.sleep(delay)
        conn = sqlite3.connect(db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.isolation_level = None  # 显式管理事务
        try:
            conn.execute("BEGIN IMMEDIATE")
            activate_ledger(
                conn, ledger_id, datetime.now().isoformat(timespec="seconds"))
            conn.execute("COMMIT")
        except Exception as exc:  # 建账失败: 标记失败, 现行台账不动
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            try:
                conn.execute(
                    "UPDATE ledgers SET status='failed', error=?"
                    " WHERE id=? AND status='building'",
                    (str(exc), ledger_id),
                )
            except Exception:
                pass
        finally:
            conn.close()

    threading.Thread(target=worker, daemon=True).start()


def update_ledger_on_publish(db, biz_date, report_detail):
    """日报发布/重发时, 若现行台账覆盖该日, 只取当日新日报更新台账对应行。

    与日报写库在同一事务中执行, 由调用方统一 commit/rollback, 保证日报和
    台账一起生效、失败一起回滚。返回更新的台账 id, 不涉及台账时返回 None。
    """
    ledger = db.execute(
        "SELECT * FROM ledgers WHERE status='active'").fetchone()
    if ledger is None:
        return None
    if not (ledger["period_start"] <= biz_date <= ledger["period_end"]):
        return None
    trips = site_trips(report_detail, ledger["site"])
    db.execute(
        "INSERT INTO ledger_entries (ledger_id, biz_date, trips) VALUES (?,?,?)"
        " ON CONFLICT(ledger_id, biz_date) DO UPDATE SET trips=excluded.trips",
        (ledger["id"], biz_date, trips),
    )
    return ledger["id"]
