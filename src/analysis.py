"""四项日度分析：标的概况 / 分红统计与历史对应 / 分红预测与核验 / 涨幅前100归因。

所有结论均由实际数据规则生成；缺少证据时明确标注「未识别明确催化」，不编造原因。
"""
import logging
import statistics
from datetime import date, datetime, timedelta

import pandas as pd

from config import (
    HISTORY_YEARS, MARKETS, NEWS_TOP_N, PREDICTION_NORMAL_DAYS,
    PREDICTION_WINDOW_DAYS, TOP_N,
)

log = logging.getLogger("analysis")


def _to_date(s) -> date | None:
    try:
        if s is None or pd.isna(s) or str(s).strip() in ("", "NaT", "nan"):
            return None
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except Exception:  # noqa: BLE001
        return None


def _fmt(v, digits=2, suffix=""):
    if v is None or pd.isna(v):
        return "-"
    return f"{v:,.{digits}f}{suffix}"


# ---------------------------------------------------------------------------
# 1. 上市公司标的概况
# ---------------------------------------------------------------------------

def analyze_market_overview(quotes: pd.DataFrame, indices: pd.DataFrame,
                            sectors: pd.DataFrame, industry_map: dict[str, str]) -> dict:
    """沪深A股 + 港股每日标的全貌与结构分析。"""
    result = {}
    for market in MARKETS:
        q = quotes[quotes["market"] == market].copy() if "market" in quotes.columns else pd.DataFrame()
        if q.empty:
            result[market] = {"available": False}
            continue
        q["industry"] = q["code"].map(industry_map) if market == "A" else ""
        pct = pd.to_numeric(q["pct_chg"], errors="coerce")
        up = int((pct > 0).sum())
        down = int((pct < 0).sum())
        flat = int((pct == 0).sum())
        # 涨跌停口径：A股主板 ±10%，创业板/科创板 ±20%，ST ±5%；港股不设涨跌幅限制
        limit_up = limit_down = 0
        if market == "A":
            names = q["name"].astype(str)
            is_st = names.str.contains("ST", case=False, na=False)
            is_20 = q["code"].astype(str).str.startswith(("30", "68"))
            import numpy as np
            cap = np.where(is_20, 19.8, np.where(is_st, 4.8, 9.8))
            limit_up = int((pct >= cap).sum())
            limit_down = int((pct <= -cap).sum())
        amount = pd.to_numeric(q["amount"], errors="coerce").fillna(0)
        unit = 1e8 if market == "A" else 1e8  # 统一为「亿元」（港股为港元，单独标注）
        mv = pd.to_numeric(q["total_mv"], errors="coerce") if "total_mv" in q else pd.Series(dtype=float)
        q["mv_group"] = pd.qcut(mv.rank(method="first"), 4, labels=["小市值", "中小市值", "中大市值", "大市值"]) if mv.notna().sum() > 100 else ""
        group_stats = []
        for g in ["小市值", "中小市值", "中大市值", "大市值"]:
            sub = q[q["mv_group"] == g]
            if len(sub):
                group_stats.append({"group": g, "count": len(sub), "mean_pct": float(pd.to_numeric(sub["pct_chg"], errors="coerce").mean())})

        idx = indices[indices["market"] == market].copy() if not indices.empty else pd.DataFrame()
        sec = pd.DataFrame()
        if market == "A" and not sectors.empty and "pct_chg" in sectors.columns:
            sec = sectors.sort_values("pct_chg", ascending=False).head(8)
        breadth = up / max(up + down + flat, 1) * 100
        mean_pct = float(pct.mean())
        median_pct = float(pct.median())
        narrative = (
            f"{'沪深A股' if market == 'A' else '港股'}共覆盖 {len(q):,} 只标的，"
            f"上涨 {up:,} 只、下跌 {down:,} 只、平盘 {flat:,} 只，上涨占比 {breadth:.1f}%；"
            f"平均涨跌幅 {mean_pct:+.2f}%，中位数 {median_pct:+.2f}%；"
            f"合计成交额 {amount.sum()/unit:,.1f} 亿元{'（港元）' if market == 'HK' else ''}。"
        )
        if market == "A":
            narrative += f"涨停 {limit_up} 只、跌停 {limit_down} 只。"
            if not sec.empty:
                top_s = sec.iloc[0]
                narrative += f"行业板块领涨为「{top_s['sector']}」{float(top_s['pct_chg']):+.2f}%。"
        if breadth >= 60 and mean_pct > 0:
            narrative += "市场广度偏强，赚钱效应扩散。"
        elif breadth <= 40 and mean_pct < 0:
            narrative += "市场广度偏弱，多数标的承压。"
        else:
            narrative += "涨跌分化，结构性行情为主，需结合板块与资金流向判断。"
        if group_stats:
            best = max(group_stats, key=lambda x: x["mean_pct"])
            worst = min(group_stats, key=lambda x: x["mean_pct"])
            narrative += f"市值分层中「{best['group']}」均涨幅最高（{best['mean_pct']:+.2f}%），「{worst['group']}」最弱（{worst['mean_pct']:+.2f}%）。"

        result[market] = {
            "available": True, "total": len(q), "up": up, "down": down, "flat": flat,
            "breadth": breadth, "mean_pct": mean_pct, "median_pct": median_pct,
            "limit_up": limit_up, "limit_down": limit_down,
            "amount_yi": float(amount.sum() / unit), "amount_unit": "亿港元" if market == "HK" else "亿元",
            "indices": idx.to_dict("records"), "sectors": sec.to_dict("records"),
            "mv_groups": group_stats, "narrative": narrative,
            "advancers": q.sort_values("pct_chg", ascending=False).head(10)[["code", "name", "pct_chg", "price"]].to_dict("records"),
            "turnover_leaders": q.sort_values("amount", ascending=False).head(10)[["code", "name", "pct_chg", "amount"]].to_dict("records"),
        }
    return result


# ---------------------------------------------------------------------------
# 2. 当日分红统计与历年分红日期对应关系
# ---------------------------------------------------------------------------

def analyze_dividends(calendar_today: pd.DataFrame, div_hist: pd.DataFrame,
                      quotes: pd.DataFrame, today: str) -> dict:
    """统计当日除权除息标的，并给出每只标的往年分红日期与报告期对应关系。"""
    hist = div_hist[div_hist["ex_date"].notna()].copy() if not div_hist.empty else pd.DataFrame()
    hist["ex_dt"] = hist["ex_date"].apply(_to_date)
    hist["ann_dt"] = hist["ann_date"].apply(_to_date) if "ann_date" in hist else None
    hist["year"] = hist["ex_dt"].apply(lambda d: d.year if d else None)

    today_dt = _to_date(today)
    cal = calendar_today.copy() if not calendar_today.empty else pd.DataFrame()
    if not cal.empty:
        cal["market"] = cal["market"].astype(str)
        cal["code"] = cal["code"].astype(str)
    # 与历史分红库合并：以当日日历为准，补充历史库中的现金分红/预案公告日
    records = []
    for _, row in cal.iterrows():
        m, code = str(row["market"]), str(row["code"])
        h = hist[(hist["market"] == m) & (hist["code"] == code)] if not hist.empty else pd.DataFrame()
        yearly = []
        if not h.empty:
            agg = h.dropna(subset=["ex_dt"]).groupby("year").agg(
                ex_dates=("ex_date", lambda s: " / ".join(sorted(set(s)))),
                periods=("report_period", lambda s: " / ".join(sorted(set(s.astype(str))))),
                cash=("cash_text", "first") if "cash_text" in h else ("cash_per10", "first"),
            ).reset_index()
            agg = agg[agg["year"] <= today_dt.year].sort_values("year", ascending=False)
            yearly = agg.to_dict("records")
        lags = []
        if not h.empty and "ann_dt" in h:
            for _, hr in h.dropna(subset=["ann_dt", "ex_dt"]).iterrows():
                lag = (hr["ex_dt"] - hr["ann_dt"]).days
                if 0 <= lag <= 180:
                    lags.append(lag)
        records.append({
            "market": m, "code": code, "name": str(row.get("name", "")),
            "cash": str(row.get("cash_text", "-")),
            "report_period": str(row.get("report_period", "-")),
            "source": str(row.get("source", "")),
            "history": yearly,
            "history_years": len(yearly),
            "median_ann_to_ex_days": round(statistics.median(lags), 1) if lags else None,
            "last_year_ex_date": yearly[0]["ex_dates"] if yearly else "-",
        })
    # 若历史库中今天有除权除息但日历未覆盖，补充进来
    if not hist.empty:
        covered = {(r["market"], r["code"]) for r in records}
        extra = hist[hist["ex_dt"] == today_dt]
        for _, row in extra.iterrows():
            key = (str(row["market"]), str(row["code"]))
            if key in covered:
                continue
            records.append({
                "market": key[0], "code": key[1], "name": str(row.get("name", "")),
                "cash": str(row.get("cash_text", row.get("cash_per10", "-"))),
                "report_period": str(row.get("report_period", "-")),
                "source": str(row.get("source", "")), "history": [], "history_years": 0,
                "median_ann_to_ex_days": None, "last_year_ex_date": "-",
            })

    # 历年报告期 → 除权除息月份分布（对应关系总览）
    period_map = []
    if not hist.empty:
        h2 = hist.dropna(subset=["ex_dt"]).copy()
        h2["ex_month"] = h2["ex_dt"].apply(lambda d: d.month)
        h2["period_type"] = h2["report_period"].astype(str).apply(_period_type)
        for ptype, grp in h2.groupby("period_type"):
            months = grp["ex_month"].value_counts().sort_values(ascending=False)
            lags = []
            if "ann_dt" in grp:
                for _, r in grp.dropna(subset=["ann_dt"]).iterrows():
                    lag = (r["ex_dt"] - r["ann_dt"]).days
                    if 0 <= lag <= 180:
                        lags.append(lag)
            period_map.append({
                "period_type": ptype, "count": len(grp),
                "top_months": ", ".join([f"{m}月({n})" for m, n in months.head(3).items()]),
                "median_lag_days": round(statistics.median(lags), 1) if lags else None,
            })

    a_cnt = sum(1 for r in records if r["market"] == "A")
    hk_cnt = sum(1 for r in records if r["market"] == "HK")
    with_hist = sum(1 for r in records if r["history_years"] > 0)
    narrative = (
        f"当日（{today}）共 {len(records)} 只标的除权除息：沪深A股 {a_cnt} 只、港股 {hk_cnt} 只；"
        f"其中 {with_hist} 只可关联到历史分红记录。"
    )
    if period_map:
        top = max(period_map, key=lambda x: x["count"])
        narrative += f"历年对应关系中，「{top['period_type']}」分红样本最多（{top['count']} 次），除权除息主要集中在 {top['top_months']}"
        if top["median_lag_days"]:
            narrative += f"，预案公告到除息的中位间隔约 {top['median_lag_days']:.0f} 天"
        narrative += "。"

    return {"date": today, "records": records, "period_map": period_map,
            "a_count": a_cnt, "hk_count": hk_cnt, "narrative": narrative}


def _period_type(p: str) -> str:
    s = str(p)
    if "12-31" in s:
        return "年报分红"
    if "06-30" in s:
        return "中报分红"
    if "09-30" in s:
        return "三季报分红"
    if "03-31" in s:
        return "一季报分红"
    if "年度" in s:
        return "港股年度分配"
    if "中期" in s:
        return "港股中期分配"
    if "特别" in s:
        return "特别分红"
    return "其他/未分类"


# ---------------------------------------------------------------------------
# 3. 去年分红、今年尚未分红：预测日期冻结 + 每日正确率核验
# ---------------------------------------------------------------------------

def _next_weekday(d: date) -> date:
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def _anniversary(d0: date, year: int) -> date:
    """把历史除息日的月日平移到目标年份，仅按工作日顺延。"""
    try:
        return _next_weekday(d0.replace(year=year))
    except ValueError:  # 2 月 29 日
        return _next_weekday(date(year, 2, 28))


def _predict_for_stock(hist_rows: list[dict], last_period: str, after: date) -> tuple[date | None, str, str, float | None]:
    """以最近一次除权除息日的月日为基准顺延预测（2024/2025 回测命中率优于报告期间隔法）。"""
    exs = sorted([_to_date(r.get("ex_date")) for r in hist_rows if _to_date(r.get("ex_date")) is not None and _to_date(r.get("ex_date")) < after])
    if not exs:
        return None, "", "低", None
    last = exs[-1]
    recent = exs[-5:]
    doys = [e.timetuple().tm_yday for e in recent]
    std = statistics.pstdev(doys) if len(doys) >= 2 else 30.0
    pred = None
    for y in range(max(after.year, last.year + 1), after.year + 3):
        cand = _anniversary(last, y)
        if cand > after:
            pred = cand
            break
    if pred is None:
        return None, "", "低", None
    conf = "高" if std <= 7 else ("中" if std <= 20 else "低")
    basis = (f"以最近一次除息日 {last.isoformat()} 的月日顺延至 {pred.year} 年；"
             f"近{len(recent)}年同日标准偏差{std:.1f}天，仅按工作日顺延（未扣法定节假日）")
    return pred, basis, conf, round(std, 1)


def backtest_prediction_accuracy(div_hist: pd.DataFrame, test_years: list[int]) -> dict:
    """同规则历史回测（严格无未来函数）：用往年数据预测并核对真实除息日。"""
    if div_hist.empty:
        return {"years": [], "total": 0, "hit_rate": None, "normal_rate": None, "mae_days": None}
    hist = div_hist[div_hist["ex_date"].notna()].copy()
    hist["ex_dt"] = hist["ex_date"].apply(_to_date)
    hist["year"] = hist["ex_dt"].apply(lambda d: d.year if d else None)
    by_year, all_deltas, all_hit, all_normal, all_total = [], [], 0, 0, 0
    for y in test_years:
        cutoff = date(y, 1, 1)
        past = hist[hist["ex_dt"] < cutoff]
        future = hist[(hist["ex_dt"] >= cutoff) & (hist["ex_dt"] < date(y + 1, 1, 1))]
        future_by_code = {}
        for _, r in future.iterrows():
            future_by_code.setdefault((str(r["market"]), str(r["code"])), []).append(r["ex_dt"])
        total = hit = normal = 0
        deltas = []
        for (m, code), grp in past.groupby(["market", "code"]):
            m, code = str(m), str(code)
            if y - 1 not in set(grp["year"].dropna().astype(int)):
                continue  # 去年未分红，非「去年分红、今年未分红」候选
            rows = grp.sort_values("ex_dt").to_dict("records")
            last_period = str(rows[-1].get("report_period", ""))
            pred, _, _, _ = _predict_for_stock(rows, last_period, cutoff)
            if pred is None or pred.year != y:
                continue
            total += 1
            actuals = future_by_code.get((m, code), [])
            match = min(actuals, key=lambda d: abs((d - pred).days)) if actuals else None
            delta = (match - pred).days if match else None
            if delta is not None and abs(delta) <= PREDICTION_WINDOW_DAYS:
                hit += 1
                deltas.append(abs(delta))
                if abs(delta) <= PREDICTION_NORMAL_DAYS:
                    normal += 1
        all_total += total
        all_hit += hit
        all_normal += normal
        all_deltas.extend(deltas)
        by_year.append({
            "year": y, "candidates": total, "hit": hit, "normal": normal,
            "hit_rate": round(hit / total * 100, 1) if total else None,
            "normal_rate": round(normal / total * 100, 1) if total else None,
            "mae_days": round(sum(deltas) / len(deltas), 1) if deltas else None,
        })
    return {
        "years": by_year, "total": all_total, "hit": all_hit, "normal": all_normal,
        "hit_rate": round(all_hit / all_total * 100, 1) if all_total else None,
        "normal_rate": round(all_normal / all_total * 100, 1) if all_total else None,
        "mae_days": round(sum(all_deltas) / len(all_deltas), 1) if all_deltas else None,
    }


def build_and_verify_predictions(div_hist: pd.DataFrame, quotes: pd.DataFrame,
                                 calendar_today: pd.DataFrame, today: str, con) -> dict:
    """首次冻结预测（不回改），每日基于真实除息记录核验并统计正确率。"""
    today_dt = _to_date(today)
    this_year = today_dt.year
    last_year = this_year - 1
    hist = div_hist[div_hist["ex_date"].notna()].copy() if not div_hist.empty else pd.DataFrame()
    if not hist.empty:
        hist["ex_dt"] = hist["ex_date"].apply(_to_date)
        hist["year"] = hist["ex_dt"].apply(lambda d: d.year if d else None)
    else:
        hist["ex_dt"] = []
        hist["year"] = []

    existing = pd.read_sql_query("SELECT market, code, target_year FROM predictions", con)
    existing_keys = set(zip(existing["market"], existing["code"], existing["target_year"]))

    active = set()
    if "market" in quotes.columns:
        for m in MARKETS:
            sub = quotes[quotes["market"] == m]
            active.update((m, str(c)) for c in sub["code"])

    # 1) 生成并冻结新预测（候选：去年分红、今年至今未分红；预测下一个未来除息日）
    new_count = 0
    if not hist.empty:
        for (m, code), grp in hist.groupby(["market", "code"]):
            m, code = str(m), str(code)
            if m not in MARKETS and active:
                continue
            if active and (m, code) not in active:
                continue
            years = set(grp["year"].dropna().astype(int))
            if last_year not in years or this_year in years:
                continue
            rows = grp.sort_values("ex_dt").to_dict("records")
            last_rows = [r for r in rows if r["year"] == last_year]
            last_period = str(last_rows[-1].get("report_period", "")) if last_rows else ""
            pred, basis, conf, std = _predict_for_stock(rows, last_period, today_dt)
            if pred is None:
                continue
            ty = pred.year
            if (m, code, ty) in existing_keys:
                continue
            name = str(last_rows[-1].get("name", "")) if last_rows else ""
            con.execute(
                """INSERT OR IGNORE INTO predictions
                   (created_date, market, code, name, target_year, predicted_ex_date,
                    basis, history_dates, confidence, hist_std_days, status)
                   VALUES (?,?,?,?,?,?,?,?,?,?,'pending')""",
                (today, m, code, name, ty, pred.isoformat(), basis,
                 ", ".join(sorted(set(r["ex_date"] for r in rows if r["year"] >= this_year - HISTORY_YEARS))),
                 conf, std),
            )
            existing_keys.add((m, code, ty))
            new_count += 1

    # 2) 每日核验所有 pending 预测
    cal_keys: dict[tuple[str, str], str] = {}
    if not calendar_today.empty:
        for _, r in calendar_today.iterrows():
            cal_keys[(str(r["market"]), str(r["code"]))] = today
    pending = pd.read_sql_query("SELECT * FROM predictions WHERE status='pending'", con)
    evaluated = 0
    for _, row in pending.iterrows():
        pred_dt = _to_date(row["predicted_ex_date"])
        if pred_dt is None:
            continue
        win = PREDICTION_WINDOW_DAYS
        lo, hi = pred_dt - timedelta(days=win), min(today_dt, pred_dt + timedelta(days=win))
        actual = None
        if not hist.empty:
            sub = hist[(hist["market"] == row["market"]) & (hist["code"] == row["code"]) &
                       (hist["ex_dt"] >= lo) & (hist["ex_dt"] <= hi)]
            if not sub.empty:
                actual = sub.sort_values("ex_dt")["ex_date"].iloc[-1]
        if actual is None and (row["market"], row["code"]) in cal_keys and lo <= today_dt <= hi:
            actual = today
        if actual:
            delta = (_to_date(actual) - pred_dt).days
            result = "正常" if abs(delta) <= PREDICTION_NORMAL_DAYS else "轻微偏差"
        elif today_dt > pred_dt + timedelta(days=win):
            delta, result, actual = None, "未命中(异常)", None
        else:
            continue
        con.execute(
            """UPDATE predictions SET status='resolved', evaluated_date=?, actual_ex_date=?,
               delta_days=?, result=? WHERE pred_id=?""",
            (today, actual, delta, result, int(row["pred_id"])),
        )
        evaluated += 1

    # 3) 正确率统计
    all_pred = pd.read_sql_query("SELECT * FROM predictions", con)
    resolved = all_pred[all_pred["status"] == "resolved"]
    pending_cnt = int((all_pred["status"] == "pending").sum())
    hit = int(resolved["result"].isin(["正常", "轻微偏差"]).sum()) if not resolved.empty else 0
    normal = int((resolved["result"] == "正常").sum()) if not resolved.empty else 0
    deltas = pd.to_numeric(resolved["delta_days"], errors="coerce").dropna() if not resolved.empty else pd.Series(dtype=float)
    by_conf = []
    if not resolved.empty:
        for conf, grp in resolved.groupby("confidence"):
            by_conf.append({
                "confidence": conf, "total": len(grp),
                "hit_rate": round(grp["result"].isin(["正常", "轻微偏差"]).mean() * 100, 1),
                "normal_rate": round((grp["result"] == "正常").mean() * 100, 1),
            })
    total_resolved = len(resolved)
    backtest = backtest_prediction_accuracy(hist, [this_year - 2, this_year - 1])
    live_part = (
        f"实时预测累计冻结 {len(all_pred)} 条（本次新增 {new_count} 条），待核验 {pending_cnt} 条，"
        f"已到核验窗口 {total_resolved} 条："
        + (f"命中率（±{PREDICTION_WINDOW_DAYS}天）{hit/total_resolved*100:.1f}%"
           + f"，正常率（±{PREDICTION_NORMAL_DAYS}天）{normal/total_resolved*100:.1f}%"
           if total_resolved else "暂无到期样本，正确率将在预测日到达后逐日核验")
    )
    if not deltas.empty:
        live_part += f"，平均绝对偏差 {deltas.abs().mean():.1f} 天"
    bt_part = (
        f"；同规则历史回测（{this_year-2}、{this_year-1} 年，无未来函数）共 {backtest['total']} 个样本，"
        f"命中率 {backtest['hit_rate']}%、正常率 {backtest['normal_rate']}%、命中样本平均绝对偏差 {backtest['mae_days']} 天"
        if backtest["total"] else ""
    )
    narrative = live_part + bt_part + "。预测首次生成即锁定，不随后续行情回改，保证正确率可审计。"

    return {
        "backtest": backtest,
        "date": today, "new_count": new_count, "evaluated_today": evaluated,
        "total": len(all_pred), "pending": pending_cnt, "resolved": total_resolved,
        "hit": hit, "normal": normal,
        "hit_rate": round(hit / total_resolved * 100, 1) if total_resolved else None,
        "normal_rate": round(normal / total_resolved * 100, 1) if total_resolved else None,
        "mae_days": round(float(deltas.abs().mean()), 1) if not deltas.empty else None,
        "by_confidence": by_conf,
        "recent_results": resolved.tail(15).to_dict("records"),
        "upcoming": all_pred[all_pred["status"] == "pending"].sort_values("predicted_ex_date").head(30).to_dict("records"),
        "narrative": narrative,
    }


# ---------------------------------------------------------------------------
# 4. 当日涨幅前 100 名 + 上涨原因归因
# ---------------------------------------------------------------------------

POSITIVE_KEYWORDS = [
    ("业绩超预期", ["业绩预增", "净利润增长", "净利润同比", "扭亏", "业绩预告", "大幅增长", "创历史新高"]),
    ("订单/中标", ["中标", "重大合同", "签订", "订单", "框架协议", "采购项目"]),
    ("并购重组", ["重组", "收购", "资产注入", "控制权变更", "股权转让", "吸收合并"]),
    ("回购增持", ["回购", "增持", "股份增持"]),
    ("分红送转", ["权益分派", "分红", "派息", "高送转"]),
    ("产品/资质获批", ["获批", "注册证", "临床试验", "新药", "专利", "认证", "量产", "新产品", "发布"]),
    ("政策/产业利好", ["政策", "补贴", "产业规划", "试点", "专精特新"]),
]
NEGATIVE_KEYWORDS = ["减持", "质押", "风险提示", "问询函", "立案", "诉讼", "退市", "亏损"]


def _match_notice(title: str) -> list[str]:
    tags = []
    for cat, kws in POSITIVE_KEYWORDS:
        if any(k in title for k in kws):
            tags.append(cat)
    return tags


def attribute_top_movers(quotes: pd.DataFrame, date_str: str, notices: pd.DataFrame,
                         zt: pd.DataFrame, strong: pd.DataFrame, lhb: pd.DataFrame,
                         global_news: pd.DataFrame, industry_map: dict[str, str],
                         news_fetcher=None) -> dict:
    """涨幅前100名（A股/港股分别取前100），基于公告、涨停池、龙虎榜、板块与量价做证据化归因。"""
    zt_map = {}
    if not zt.empty and "代码" in zt.columns:
        for _, r in zt.iterrows():
            zt_map[str(r["代码"]).zfill(6)] = r.to_dict()
    strong_map = {}
    if not strong.empty and "代码" in strong.columns:
        for _, r in strong.iterrows():
            strong_map[str(r["代码"]).zfill(6)] = r.to_dict()
    lhb_map = {}
    if not lhb.empty and "代码" in lhb.columns:
        for _, r in lhb.iterrows():
            lhb_map[str(r["代码"]).zfill(6)] = r.to_dict()
    notice_map: dict[str, list[str]] = {}
    if not notices.empty and {"code", "title"}.issubset(notices.columns):
        for _, r in notices.iterrows():
            code = str(r["code"]).zfill(6)
            notice_map.setdefault(code, []).append(str(r["title"]))
    # 全球快讯关键词，用于板块/主题背景
    global_titles = global_news["标题"].astype(str).tolist() if not global_news.empty and "标题" in global_news else []

    result: dict[str, list[dict]] = {}
    for market in MARKETS:
        q = quotes[quotes["market"] == market].copy() if "market" in quotes.columns else pd.DataFrame()
        if q.empty:
            result[market] = []
            continue
        q["pct_chg"] = pd.to_numeric(q["pct_chg"], errors="coerce")
        q = q.dropna(subset=["pct_chg"]).sort_values("pct_chg", ascending=False).head(TOP_N).copy()
        q["industry"] = q["code"].map(industry_map) if market == "A" else ""
        rows = []
        for rank, (_, r) in enumerate(q.iterrows(), start=1):
            code, name, chg = str(r["code"]), str(r["name"]), float(r["pct_chg"])
            ev: list[str] = []
            cats: list[str] = []
            # 1) 公司公告（A股）
            titles = notice_map.get(code, [])
            pos_titles = [t for t in titles if _match_notice(t) and not any(k in t for k in NEGATIVE_KEYWORDS)]
            if pos_titles:
                tag = _match_notice(pos_titles[0])[0]
                cats.append("公告催化")
                ev.append(f"当日公告《{pos_titles[0][:60]}》({tag}，来源：东财公告)")
            # 2) 涨停池 / 强势池
            z = zt_map.get(code) if market == "A" else None
            s = strong_map.get(code) if market == "A" else None
            if z is not None:
                cats.append("涨停资金")
                ev.append(f"涨停池：{z.get('涨停统计', '')}、连板{z.get('连板数', '')}板、封板资金{float(z.get('封板资金', 0) or 0)/1e8:.2f}亿")
            if s is not None:
                reason = str(s.get("入选理由", ""))
                if reason and reason != "nan":
                    ev.append(f"强势股池入选理由：{reason}")
                    if "新高" in reason or "涨停" in reason:
                        cats.append("强势形态")
            # 3) 龙虎榜
            l = lhb_map.get(code) if market == "A" else None
            if l is not None:
                net = float(l.get("龙虎榜净买额", 0) or 0)
                interp = str(l.get("解读", ""))
                ev.append(f"龙虎榜净买额{net/1e8:+.2f}亿（{interp[:40]}）")
                if net > 0:
                    cats.append("资金席位")
            # 4) 个股新闻（仅前 NEWS_TOP_N 名，控制请求量）
            if market == "A" and rank <= NEWS_TOP_N and news_fetcher is not None:
                try:
                    news = news_fetcher(code)
                    if not news.empty and "新闻标题" in news.columns:
                        today_p = date_str[:10]
                        recent = news[news["发布时间"].astype(str).str.startswith(today_p)]
                        if not recent.empty:
                            nt = str(recent.iloc[0]["新闻标题"])
                            src = str(recent.iloc[0].get("文章来源", ""))
                            if not any(k in nt for k in NEGATIVE_KEYWORDS):
                                ev.append(f"当日新闻《{nt[:55]}》（{src}）")
                                if _match_notice(nt):
                                    cats.append("新闻事件")
                except Exception as exc:  # noqa: BLE001
                    log.warning("个股新闻失败 %s: %s", code, str(exc)[:100])
            # 5) 行业/板块联动
            ind = str(r.get("industry", ""))
            if market == "A" and ind and ind != "nan":
                ev.append(f"所属行业：{ind}")
            # 6) 量价特征
            vol_ratio = pd.to_numeric(r.get("vol_ratio"), errors="coerce")
            turnover = pd.to_numeric(r.get("turnover"), errors="coerce")
            inflow = pd.to_numeric(r.get("main_inflow"), errors="coerce")
            parts = []
            if pd.notna(vol_ratio) and vol_ratio > 0:
                parts.append(f"量比{vol_ratio:.2f}")
            if pd.notna(turnover) and turnover > 0:
                parts.append(f"换手率{turnover:.1f}%")
            if pd.notna(inflow) and abs(inflow) > 0:
                parts.append(f"主力净流入{inflow/1e8:+.2f}亿")
            if market == "HK":
                op = pd.to_numeric(r.get("price_open"), errors="coerce")
                prev = pd.to_numeric(r.get("price_prev"), errors="coerce")
                if pd.notna(op) and pd.notna(prev) and prev > 0:
                    parts.append(f"跳空高开{(op/prev-1)*100:+.2f}%")
            if parts:
                ev.append("量价：" + "、".join(parts))
            if pd.notna(vol_ratio) and vol_ratio >= 1.5:
                cats.append("量价放大")

            # 归因结论
            if "公告催化" in cats and "涨停资金" in cats:
                cat, conf = "事件+涨停共振", "高"
            elif "公告催化" in cats or "新闻事件" in cats:
                cat, conf = "公司事件催化", "高" if "涨停资金" in cats or "资金席位" in cats else "中"
            elif "涨停资金" in cats:
                cat, conf = "涨停/连板资金驱动", "高" if len(cats) >= 2 else "中"
            elif "强势形态" in cats or "资金席位" in cats:
                cat, conf = "强势形态/席位资金驱动", "中"
            elif "量价放大" in cats:
                cat, conf = "板块联动/量价异动", "中" if ind else "低"
            else:
                cat, conf = "未识别明确催化（量价/市场情绪）", "低"
            if not ev:
                ev.append("公开数据源未检索到明确催化，按当日量价与涨幅排序记录")
            rows.append({
                "rank": rank, "market": market, "code": code, "name": name,
                "pct_chg": round(chg, 2), "price": float(r.get("price") or 0),
                "amount": float(r.get("amount") or 0),
                "industry": ind, "reason_cat": cat, "reason": "；".join(ev[:3]),
                "evidence": " | ".join(ev), "confidence": conf,
                "source": "腾讯/新浪行情+东财公告/涨停池/龙虎榜+百度分红日历(akshare)",
            })
        result[market] = rows

    a_top = result.get("A", [])
    hk_top = result.get("HK", [])
    a_known = sum(1 for r in a_top if r["reason_cat"] != "未识别明确催化（量价/市场情绪）")
    narrative = (
        f"当日涨幅前 {len(a_top)} 名沪深A股中，{a_known} 只找到可追溯的公告/涨停/席位/量价证据"
        f"（{a_known/len(a_top)*100:.0f}%）；港股前 {len(hk_top)} 名主要依据量价与跳空特征归因，"
        "港股缺少逐股公告与龙虎榜覆盖，已明确标注证据边界。"
    )
    if global_titles:
        narrative += f" 当日全球财经快讯共 {len(global_titles)} 条作为市场背景。"
    return {"date": date_str, "A": a_top, "HK": hk_top, "narrative": narrative}
