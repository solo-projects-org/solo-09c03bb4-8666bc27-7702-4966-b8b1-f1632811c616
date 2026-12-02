"""Flask 路由:上传/更正两张表、核对、发布日报、许可期台账、样例试跑。"""

import json
import os
from datetime import date, datetime, timedelta

from flask import Flask, flash, redirect, render_template, request, url_for

from . import ledger as ledger_mod
from .db import close_db, get_db, init_db
from .parsing import ParseError, parse_departures, parse_receipts
from .reconcile import reconcile
from .samples import LEDGER_DEMO, SAMPLES

KIND_LABEL = {"departures": "出场表", "receipts": "收车表"}


def create_app(db_path=None):
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "tripcheck-dev")
    app.config["DB_PATH"] = db_path or os.environ.get("TRIPCHECK_DB", "tripcheck.db")
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024

    init_db(app.config["DB_PATH"])
    app.teardown_appcontext(close_db)

    def now_str():
        return datetime.now().isoformat(timespec="seconds")

    def valid_date(s):
        try:
            datetime.strptime(s, "%Y-%m-%d")
            return True
        except (TypeError, ValueError):
            return False

    def latest_upload(db, biz_date, kind):
        return db.execute(
            "SELECT * FROM uploads WHERE biz_date=? AND kind=? ORDER BY id DESC LIMIT 1",
            (biz_date, kind),
        ).fetchone()

    def latest_reconciliation(db, biz_date):
        return db.execute(
            "SELECT * FROM reconciliations WHERE biz_date=? ORDER BY id DESC LIMIT 1",
            (biz_date,),
        ).fetchone()

    def run_reconciliation(biz_date):
        """取同一时点的最新两表核对并落库, 返回 (核对ID, 错误信息)。"""
        db = get_db()
        dep = latest_upload(db, biz_date, "departures")
        rec = latest_upload(db, biz_date, "receipts")
        missing = [KIND_LABEL[k] for k, r in (("departures", dep), ("receipts", rec)) if r is None]
        if missing:
            return None, "缺少" + "、".join(missing) + ", 请先上传"
        result = reconcile(json.loads(dep["payload"]), json.loads(rec["payload"]))
        cur = db.execute(
            "INSERT INTO reconciliations"
            " (biz_date, departures_upload_id, receipts_upload_id, created_at, status, detail)"
            " VALUES (?,?,?,?,?,?)",
            (biz_date, dep["id"], rec["id"], now_str(), result["status"],
             json.dumps(result, ensure_ascii=False)),
        )
        db.commit()
        return cur.lastrowid, None

    def publish_current(db, biz_date):
        """用当日最新两表与最新核对发布日报, 并在同一事务更新现行台账。

        返回 (是否成功, 提示信息)。日报与台账更新一起提交, 任一失败整体
        回滚, 沿用原状态。
        """
        dep = latest_upload(db, biz_date, "departures")
        rec = latest_upload(db, biz_date, "receipts")
        recon = latest_reconciliation(db, biz_date)
        if not dep or not rec:
            return False, "发布失败: 请先上传两张表"
        if recon is None:
            return False, "发布失败: 尚未核对"
        if (recon["departures_upload_id"] != dep["id"]
                or recon["receipts_upload_id"] != rec["id"]):
            return False, "发布失败: 表格在核对后更正过, 需重新核对"
        if recon["status"] != "balanced":
            return False, "发布失败: 未配平, 不能确认发布"

        detail = json.loads(recon["detail"])
        report = {
            "biz_date": biz_date,
            "total_out": detail["total_out"],
            "total_in": detail["total_in"],
            "sections": json.loads(dep["payload"]),
            "sites": json.loads(rec["payload"]),
            "reconciliation_id": recon["id"],
            "published_at": now_str(),
        }
        try:
            db.execute(
                "INSERT INTO reports (biz_date, reconciliation_id, published_at, detail)"
                " VALUES (?,?,?,?)"
                " ON CONFLICT(biz_date) DO UPDATE SET"
                " reconciliation_id=excluded.reconciliation_id,"
                " published_at=excluded.published_at, detail=excluded.detail",
                (biz_date, recon["id"], report["published_at"],
                 json.dumps(report, ensure_ascii=False)),
            )
            # 现行台账覆盖该日时, 只取当日新日报更新台账对应行, 同事务生效
            ledger_id = ledger_mod.update_ledger_on_publish(db, biz_date, report)
            db.commit()
        except Exception:
            db.rollback()
            return False, "发布失败: 写入日报或更新台账出错, 已回滚, 原状态不变"
        if ledger_id is not None:
            return True, (f"发布成功, 已替换当日旧日报(如有), "
                          f"并同步更新现行台账#{ledger_id}的当日行")
        return True, "发布成功, 已替换当日旧日报(如有)"

    @app.get("/")
    def index():
        biz_date = request.args.get("date") or datetime.now().date().isoformat()
        if not valid_date(biz_date):
            flash("日期格式不正确", "error")
            biz_date = datetime.now().date().isoformat()
        db = get_db()
        dep = latest_upload(db, biz_date, "departures")
        rec = latest_upload(db, biz_date, "receipts")
        latest_recon = latest_reconciliation(db, biz_date)

        # 可通过 ?rec= 查看当日某次历史核对, 默认展示最新一次
        shown = None
        rec_id = request.args.get("rec", type=int)
        if rec_id is not None:
            shown = db.execute(
                "SELECT * FROM reconciliations WHERE id=? AND biz_date=?",
                (rec_id, biz_date),
            ).fetchone()
            if shown is None:
                flash("核对记录不存在", "error")
        if shown is None:
            shown = latest_recon

        # 核对后任一表被更正 -> 核对结果失效, 需重核
        stale = bool(
            latest_recon and dep and rec
            and (latest_recon["departures_upload_id"] != dep["id"]
                 or latest_recon["receipts_upload_id"] != rec["id"])
        )
        can_publish = bool(
            latest_recon and not stale and latest_recon["status"] == "balanced"
        )
        report = db.execute(
            "SELECT * FROM reports WHERE biz_date=?", (biz_date,)
        ).fetchone()
        recent_recons = db.execute(
            "SELECT id, created_at, status FROM reconciliations"
            " WHERE biz_date=? ORDER BY id DESC LIMIT 5",
            (biz_date,),
        ).fetchall()
        report_dates = db.execute(
            "SELECT biz_date, published_at FROM reports ORDER BY biz_date DESC"
        ).fetchall()

        return render_template(
            "index.html",
            date=biz_date,
            dep=dep,
            rec=rec,
            dep_rows=json.loads(dep["payload"]) if dep else None,
            rec_rows=json.loads(rec["payload"]) if rec else None,
            recon=shown,
            recon_detail=json.loads(shown["detail"]) if shown else None,
            recon_is_latest=bool(
                shown and latest_recon and shown["id"] == latest_recon["id"]
            ),
            stale=stale,
            can_publish=can_publish,
            report=report,
            report_detail=json.loads(report["detail"]) if report else None,
            recent_recons=recent_recons,
            report_dates=report_dates,
            samples=SAMPLES,
        )

    @app.post("/upload")
    def upload():
        kind = request.form.get("kind", "")
        biz_date = request.form.get("biz_date", "")
        if kind not in KIND_LABEL:
            flash("表种不正确", "error")
            return redirect(url_for("index", date=biz_date))
        if not valid_date(biz_date):
            flash("日期格式不正确", "error")
            return redirect(url_for("index"))

        f = request.files.get("file")
        if f and f.filename:
            raw = f.read()
            text = None
            for enc in ("utf-8-sig", "gb18030"):  # 兼容 Excel 导出的 GBK CSV
                try:
                    text = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            if text is None:
                flash("文件编码无法识别(请用 UTF-8 或 GBK)", "error")
                return redirect(url_for("index", date=biz_date))
            source = f.filename
        else:
            text = request.form.get("text", "")
            source = "粘贴"

        try:
            rows = parse_departures(text) if kind == "departures" else parse_receipts(text)
        except ParseError as e:
            flash(f"{KIND_LABEL[kind]}解析失败: {e}", "error")
            return redirect(url_for("index", date=biz_date))

        db = get_db()
        db.execute(
            "INSERT INTO uploads (biz_date, kind, uploaded_at, source, payload)"
            " VALUES (?,?,?,?,?)",
            (biz_date, kind, now_str(), source, json.dumps(rows, ensure_ascii=False)),
        )
        db.commit()
        total = sum(r["trips"] if kind == "departures" else r["count"] for r in rows)
        flash(
            f"{KIND_LABEL[kind]}已更新: {len(rows)}行, 合计{total}车次。"
            "如此前已核对, 需重新核对。",
            "ok",
        )
        return redirect(url_for("index", date=biz_date))

    @app.post("/reconcile")
    def do_reconcile():
        biz_date = request.form.get("biz_date", "")
        if not valid_date(biz_date):
            flash("日期格式不正确", "error")
            return redirect(url_for("index"))
        recon_id, err = run_reconciliation(biz_date)
        if err:
            flash(err, "error")
            return redirect(url_for("index", date=biz_date))
        flash("核对完成", "ok")
        return redirect(url_for("index", date=biz_date, rec=recon_id))

    @app.post("/load_sample")
    def load_sample():
        biz_date = request.form.get("biz_date", "")
        sample = SAMPLES.get(request.form.get("sample_id", ""))
        if not valid_date(biz_date) or sample is None:
            flash("样例参数不正确", "error")
            return redirect(url_for("index"))
        db = get_db()
        for kind, parser in (("departures", parse_departures), ("receipts", parse_receipts)):
            rows = parser(sample[kind])
            db.execute(
                "INSERT INTO uploads (biz_date, kind, uploaded_at, source, payload)"
                " VALUES (?,?,?,?,?)",
                (biz_date, kind, now_str(), "样例", json.dumps(rows, ensure_ascii=False)),
            )
        db.commit()
        recon_id, err = run_reconciliation(biz_date)
        if err:
            flash(err, "error")
            return redirect(url_for("index", date=biz_date))
        flash(f"已载入「{sample['label']}」并完成核对", "ok")
        return redirect(url_for("index", date=biz_date, rec=recon_id))

    @app.post("/publish")
    def publish():
        biz_date = request.form.get("biz_date", "")
        if not valid_date(biz_date):
            flash("日期格式不正确", "error")
            return redirect(url_for("index"))
        ok, msg = publish_current(get_db(), biz_date)
        flash(msg, "ok" if ok else "error")
        return redirect(url_for("index", date=biz_date))

    # ---------------- 许可期逐日台账 ----------------

    def demo_context():
        end = date.today() - timedelta(days=LEDGER_DEMO["days_before_end"])
        start = end - timedelta(days=len(LEDGER_DEMO["trips"]) - 1)
        return {
            "site": LEDGER_DEMO["site"],
            "start": start.isoformat(),
            "end": end.isoformat(),
            "days": len(LEDGER_DEMO["trips"]),
            "missing": sum(1 for t in LEDGER_DEMO["trips"] if t is None),
            "trip_limit": LEDGER_DEMO["trip_limit"],
            "missing_cap": LEDGER_DEMO["missing_cap"],
        }

    @app.get("/ledger")
    def ledger_page():
        db = get_db()
        active = db.execute(
            "SELECT * FROM ledgers WHERE status='active'").fetchone()
        building = db.execute(
            "SELECT * FROM ledgers WHERE status='building'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        last_failed = db.execute(
            "SELECT * FROM ledgers WHERE status='failed'"
            " ORDER BY id DESC LIMIT 1").fetchone()
        history = db.execute(
            "SELECT * FROM ledgers WHERE status='replaced'"
            " ORDER BY id DESC LIMIT 5").fetchall()
        analysis = None
        if active:
            entries = [
                (r["biz_date"], r["trips"])
                for r in db.execute(
                    "SELECT biz_date, trips FROM ledger_entries"
                    " WHERE ledger_id=? ORDER BY biz_date",
                    (active["id"],)).fetchall()
            ]
            analysis = ledger_mod.analyze(
                entries, active["trip_limit"], active["missing_cap"])
        # 建账表单默认值: 有现行台账沿用其参数, 否则用演示参数
        if active:
            form = {
                "site": active["site"],
                "period_start": active["period_start"],
                "period_end": active["period_end"],
                "trip_limit": active["trip_limit"],
                "missing_cap": active["missing_cap"],
            }
        else:
            demo = demo_context()
            form = {
                "site": demo["site"],
                "period_start": demo["start"],
                "period_end": demo["end"],
                "trip_limit": demo["trip_limit"],
                "missing_cap": demo["missing_cap"],
            }
        return render_template(
            "ledger.html",
            active=active,
            building=building,
            last_failed=last_failed,
            history=history,
            analysis=analysis,
            form=form,
            demo=demo_context(),
        )

    @app.post("/ledger/build")
    def build_ledger():
        try:
            params = ledger_mod.validate_params(
                request.form.get("site"),
                request.form.get("period_start"),
                request.form.get("period_end"),
                request.form.get("trip_limit"),
                request.form.get("missing_cap"),
            )
        except ledger_mod.LedgerInputError as e:
            flash(f"建账参数不正确: {e}", "error")
            return redirect(url_for("ledger_page"))
        db = get_db()
        # 卡死过久的建账视为失败, 允许重新建账
        stuck_before = (
            datetime.now() - timedelta(minutes=ledger_mod.BUILD_STUCK_MINUTES)
        ).isoformat(timespec="seconds")
        db.execute(
            "UPDATE ledgers SET status='failed', error='建账超时'"
            " WHERE status='building' AND created_at < ?",
            (stuck_before,),
        )
        if db.execute(
                "SELECT 1 FROM ledgers WHERE status='building' LIMIT 1"
        ).fetchone():
            db.commit()
            flash("已有台账正在建账中, 请稍候再试", "error")
            return redirect(url_for("ledger_page"))
        cur = db.execute(
            "INSERT INTO ledgers"
            " (site, period_start, period_end, trip_limit, missing_cap,"
            "  status, created_at)"
            " VALUES (?,?,?,?,?, 'building', ?)",
            (params["site"], params["period_start"], params["period_end"],
             params["trip_limit"], params["missing_cap"], now_str()),
        )
        db.commit()
        # 异步建账: 期间不持锁, 期内日报可正常发布/重发; 启用事务读取届时
        # 已生效的日报。LEDGER_BUILD_DELAY 仅供演示建账期间的并发发布。
        delay = float(os.environ.get("LEDGER_BUILD_DELAY", "0") or 0)
        ledger_mod.build_ledger_in_thread(
            app.config["DB_PATH"], cur.lastrowid, delay)
        flash(
            f"台账建账中(#{cur.lastrowid}), 期间期内日报仍可正常发布/重发;"
            "新台账启用时纳入届时已生效的日报, 建账失败不影响现行台账",
            "ok",
        )
        return redirect(url_for("ledger_page"))

    @app.post("/ledger/demo")
    def ledger_demo():
        """一键发布许可期演示日报(部分日期缺报), 供建账演示。"""
        demo = demo_context()
        db = get_db()
        published, missing = 0, []
        for i, trips in enumerate(LEDGER_DEMO["trips"]):
            d = (date.today()
                 - timedelta(days=LEDGER_DEMO["days_before_end"]
                             + len(LEDGER_DEMO["trips"]) - 1 - i)).isoformat()
            if trips is None:
                missing.append(d)
                continue
            site = LEDGER_DEMO["site"]
            dep_rows = parse_departures(
                f"标段,车次,许可去向\n一标段,{trips},{site}\n")
            rec_rows = parse_receipts(f"消纳场,收车数\n{site},{trips}\n")
            for kind, rows in (("departures", dep_rows), ("receipts", rec_rows)):
                db.execute(
                    "INSERT INTO uploads"
                    " (biz_date, kind, uploaded_at, source, payload)"
                    " VALUES (?,?,?,?,?)",
                    (d, kind, now_str(), "台账演示",
                     json.dumps(rows, ensure_ascii=False)),
                )
            db.commit()
            _recon_id, err = run_reconciliation(d)
            if err:
                flash(f"演示数据生成失败({d}): {err}", "error")
                return redirect(url_for("ledger_page"))
            ok, msg = publish_current(db, d)
            if not ok:
                flash(f"演示数据生成失败({d}): {msg}", "error")
                return redirect(url_for("ledger_page"))
            published += 1
        flash(
            f"已发布 {published} 天演示日报({demo['start']} ~ {demo['end']}), "
            f"缺报 {len(missing)} 天: {'、'.join(missing)}。"
            "建账表单已按演示参数预填, 可直接开始建账",
            "ok",
        )
        return redirect(url_for("ledger_page"))

    return app


def main():
    app = create_app()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))


if __name__ == "__main__":
    main()
