"""每日股票个人知识库主入口。

用法：
  python src/run_daily.py                    # 正常运行（本地 SQLite + CSV）
  python src/run_daily.py --once-per-day     # 开机自启/定时任务：当天已跑过则跳过
  python src/run_daily.py --force            # 强制重跑
  python src/run_daily.py --no-sqlite        # GitHub Actions：从 CSV 恢复状态，不写 SQLite
"""
import argparse
import json
import logging
import sys
import time
from pathlib import Path

import pandas as pd

import db
import fetch
import report
import workbench
from analysis import (analyze_bids_and_policy, analyze_dividends, analyze_market_overview,
                      attribute_top_movers, build_and_verify_predictions)
from config import DATA_DIR, LOG_DIR, REPORT_DIR, today_str, now_str

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "daily.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("daily")


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--date", default=today_str(), help="交易日 YYYY-MM-DD，默认今天")
    p.add_argument("--force", action="store_true")
    p.add_argument("--once-per-day", action="store_true")
    p.add_argument("--no-sqlite", action="store_true", help="GitHub Actions 模式：状态存 CSV")
    p.add_argument("--skip-news", action="store_true", help="跳过个股新闻抓取（更快）")
    return p.parse_args()


def main():
    args = parse_args()
    date_str = args.date
    marker = DATA_DIR / "last_run_date.txt"
    if args.once_per_day and not args.force and marker.exists() and marker.read_text(encoding="utf-8").strip() == date_str:
        log.info("今日 %s 已运行过，跳过（--force 可强制重跑）", date_str)
        return 0
    started = now_str()
    log.info("=== 开始每日知识库任务 %s ===", date_str)
    con = None
    try:
        if args.no_sqlite:
            db.SQLITE_PATH = Path(":memory:")
        con = db.open_connection()
        if args.no_sqlite:
            db.load_state_csvs(con)

        # ---- 1. 行情与板块（仅沪深A股） ----
        quotes = fetch.fetch_a_spot()
        quotes["market"] = "A"
        indices = fetch.fetch_indices()
        sectors = fetch.fetch_sector_spot()
        industry_map = fetch.refresh_industry_map_from_pools(date_str)

        # ---- 2. 分红日历与历史（仅沪深A股） ----
        cal_today = fetch.fetch_daily_dividend_calendar(date_str)
        div_hist = fetch.fetch_a_dividend_periods(years_back=7)
        # 当日日历同步写入 dividends 表
        if not cal_today.empty:
            cal_div = pd.DataFrame({
                "market": cal_today["market"], "code": cal_today["code"], "name": cal_today["name"],
                "report_period": cal_today["report_period"], "ann_date": pd.NA,
                "ex_date": cal_today["ex_date"], "cash_per10": pd.NA, "stock_div_per10": pd.NA,
                "cash_text": cal_today["cash_text"], "progress": "当日除权除息",
                "source": cal_today["source"], "updated_at": now_str(),
            })
            div_hist = pd.concat([div_hist, cal_div], ignore_index=True)

        # ---- 3. 归因与政策辅助数据 ----
        notices = fetch.fetch_notices(date_str)
        zt = fetch.fetch_zt_pool(date_str)
        strong = fetch.fetch_strong_pool(date_str)
        lhb = fetch.fetch_lhb(date_str)
        global_news = fetch.fetch_global_news()
        cctv = fetch.fetch_cctv_news(date_str)
        cls_news = fetch.fetch_cls_news()
        policy_brief = fetch.fetch_policy_brief()
        news_fn = None if args.skip_news else fetch.fetch_stock_news

        # ---- 4. 入库 ----
        if not quotes.empty:
            q_save = quotes[["market", "code", "name", "price", "pct_chg",
                             "amount", "turnover", "vol_ratio", "amplitude", "total_mv", "source"]].copy()
            for col in ["turnover", "vol_ratio", "amplitude", "total_mv"]:
                if col not in q_save.columns:
                    q_save[col] = pd.NA
            q_save.insert(0, "trade_date", date_str)
            q_save["fetched_at"] = now_str()
            q_save["industry"] = q_save["code"].map(industry_map)
            db.upsert_df(con, "daily_quotes", q_save,
                         ["trade_date", "market", "code", "name", "price", "pct_chg", "amount",
                          "turnover", "vol_ratio", "amplitude", "total_mv", "industry", "source", "fetched_at"],
                         ["trade_date", "market", "code"])
        if not div_hist.empty:
            d_save = div_hist.copy()
            d_save["div_year"] = pd.to_datetime(d_save["ex_date"], errors="coerce").dt.year
            d_save["updated_at"] = now_str()
            for col in ["cash_per10", "stock_div_per10", "cash_text", "progress"]:
                if col not in d_save.columns:
                    d_save[col] = pd.NA
            db.upsert_df(con, "dividends", d_save,
                         ["market", "code", "name", "report_period", "ann_date", "ex_date",
                          "cash_per10", "stock_div_per10", "cash_text", "progress", "div_year", "source", "updated_at"],
                         ["market", "code", "report_period", "ex_date"])

        # ---- 5. 四项分析 ----
        div_hist_db = db.read_df(con, "SELECT * FROM dividends")
        ov = analyze_market_overview(quotes, indices, sectors, industry_map)
        div = analyze_dividends(cal_today, div_hist_db, quotes, date_str)
        pred = build_and_verify_predictions(div_hist_db, quotes, cal_today, date_str, con)
        top = attribute_top_movers(quotes, date_str, notices, zt, strong, lhb, global_news, industry_map, news_fn)
        extra = analyze_bids_and_policy(date_str, notices, cctv, cls_news, policy_brief,
                                        quotes, sectors, industry_map, top.get("A", []))

        # 汇总与 top_movers 入库
        for m in ("A",):
            o = ov.get(m, {})
            if o.get("available"):
                srow = {
                    "trade_date": date_str, "market": m, "total_count": o["total"],
                    "up_count": o["up"], "down_count": o["down"], "flat_count": o["flat"],
                    "limit_up_count": o["limit_up"], "limit_down_count": o["limit_down"],
                    "total_amount": o["amount_yi"], "mean_pct": o["mean_pct"],
                    "median_pct": o["median_pct"],
                    "top_industry": o["sectors"][0]["sector"] if o["sectors"] else "",
                    "payload_json": json.dumps(o["narrative"], ensure_ascii=False),
                    "source": "腾讯/新浪行情(akshare)",
                }
                db.upsert_df(con, "daily_summary", pd.DataFrame([srow]),
                             list(srow.keys()), ["trade_date", "market"])
            trows = top.get(m, [])
            if trows:
                tdf = pd.DataFrame([{
                    "trade_date": date_str, "market": m, "rank": r["rank"], "code": r["code"],
                    "name": r["name"], "pct_chg": r["pct_chg"], "price": r["price"],
                    "amount": r["amount"], "reason_cat": r["reason_cat"], "reason": r["reason"],
                    "evidence": r["evidence"], "confidence": r["confidence"], "source": r["source"],
                } for r in trows])
                db.upsert_df(con, "top_movers", tdf,
                             ["trade_date", "market", "rank", "code", "name", "pct_chg", "price",
                              "amount", "reason_cat", "reason", "evidence", "confidence", "source"],
                             ["trade_date", "market", "rank"])
        bid_cols = ["trade_date", "code", "name", "title", "bid_type", "amount_text", "industry", "pct_chg", "url", "source"]
        db.upsert_df(con, "bid_results", pd.DataFrame([{"trade_date": date_str, **r} for r in extra["bid_records"]]),
                     bid_cols, ["trade_date", "code", "title"])
        pol_cols = ["trade_date", "policy", "law", "authority", "direction", "industries", "impact",
                    "sector_reaction", "stock_reaction", "excerpt", "source"]
        db.upsert_df(con, "policy_impacts", pd.DataFrame([{"trade_date": date_str, **r} for r in extra["policy_records"]]),
                     pol_cols, ["trade_date", "policy", "law"])
        con.execute("INSERT INTO run_log (trade_date, started_at, finished_at, status, message) VALUES (?,?,?,?,?)",
                    (date_str, started, now_str(), "OK", f"quotes={len(quotes)}, div_today={len(div['records'])}, pred_new={pred['new_count']}"))

        # ---- 6. 输出日报 ----
        sources = [
            "GitHub 开源库 akfamily/akshare",
            "腾讯行情 / 新浪行情 / 新浪指数",
            "百度股市通分红日历",
            "东方财富分红送配 / 公告 / 涨停池 / 强势股池 / 龙虎榜 / 新闻 / 财经政策",
            "央视《新闻联播》 / 财联社电报（中央新闻与政策法规）",
        ]
        md = report.build_markdown(date_str, ov, div, pred, top, len(notices), sources, extra)
        html_text = report.build_html(date_str, ov, div, pred, top, sources, extra)
        (REPORT_DIR / f"{date_str}.md").write_text(md, encoding="utf-8")
        (REPORT_DIR / f"{date_str}.html").write_text(html_text, encoding="utf-8")
        wb_path = workbench.build_workbench(con, date_str, ov, div, pred, top, extra, sources)
        report.build_index()
        db.export_state_csvs(con)
        con.commit()
        marker.write_text(date_str, encoding="utf-8")

        # ---- 7. 10 万元模拟盘：每日核算 + 持久化保存（失败不阻断知识库主流程） ----
        try:
            import paper_trade
            acc = paper_trade.settle(date_str, quotes)
            if acc and acc.get("init_date") == date_str:
                paper_trade.run_attribution(date_str)
            log.info("模拟盘核算完成：%s", paper_trade.REPORT_HTML)
        except Exception as pt_exc:  # noqa: BLE001
            log.warning("模拟盘核算失败（不阻断主流程）: %s", pt_exc)

        log.info("=== 完成：%s.md / %s.html / %s ===", date_str, date_str, wb_path.name)
        return 0
    except Exception as exc:  # noqa: BLE001
        log.exception("任务失败: %s", exc)
        if con is not None:
            try:
                con.execute("INSERT INTO run_log (trade_date, started_at, finished_at, status, message) VALUES (?,?,?,?,?)",
                            (date_str, started, now_str(), "ERROR", str(exc)[:500]))
                con.commit()
            except Exception:  # noqa: BLE001
                pass
        return 1
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    raise SystemExit(main())
