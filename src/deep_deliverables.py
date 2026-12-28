"""深度交付：①涨幅前100逐股证据核查 ②预测核验结果Excel ③分红时间表Excel + HTML总览。

用法：
  python src/deep_deliverables.py                 # 默认今天
  python src/deep_deliverables.py --date 2026-12-28
"""
import argparse
import html
import logging
import sys
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

import akshare as ak
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

import db
import fetch
from analysis import NEGATIVE_KEYWORDS, _match_notice, backtest_prediction_accuracy
from config import CACHE_DIR, REPORT_DIR, today_str, now_str

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.FileHandler(REPORT_DIR.parent / "logs" / "daily.log", encoding="utf-8"),
              logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("deep")

DATE_FMT = "%Y-%m-%d"
HDR_FILL = PatternFill("solid", fgColor="1D5FD0")
HDR_FONT = Font(color="FFFFFF", bold=True)
ALT_FILL = PatternFill("solid", fgColor="F5F8FD")
RED = "D93025"   # 涨（中国习惯）
GREEN = "1A9D5B"  # 跌


def _fmt_num(v, digits=2, suffix=""):
    try:
        f = float(v)
        return f"{f:,.{digits}f}{suffix}"
    except Exception:  # noqa: BLE001
        return "-"


def _write_sheet(wb: Workbook, title: str, headers: list[str], rows: list[list],
                 widths: list[int] | None = None, pct_cols: tuple[int, ...] = (),
                 link_cols: tuple[int, ...] = (), wrap_cols: tuple[int, ...] = ()):
    ws = wb.create_sheet(title)
    ws.append(headers)
    for c in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=c)
        cell.fill = HDR_FILL
        cell.font = HDR_FONT
        cell.alignment = Alignment(vertical="center", horizontal="center")
    ws.row_dimensions[1].height = 26
    for r_i, row in enumerate(rows, start=2):
        ws.append(row)
        for c in range(1, len(headers) + 1):
            cell = ws.cell(row=r_i, column=c)
            cell.alignment = Alignment(vertical="top", wrap_text=(c in wrap_cols))
            if r_i % 2 == 0:
                cell.fill = ALT_FILL
            val = cell.value
            if c in pct_cols and val is not None and val != "":
                try:
                    f = float(val)
                    cell.number_format = "+0.00%;-0.00%;0.00%"
                    cell.font = Font(color=RED if f > 0 else (GREEN if f < 0 else "646A73"))
                except Exception:  # noqa: BLE001
                    pass
            if c in link_cols and isinstance(val, str) and val.startswith("http"):
                cell.hyperlink = val
                cell.font = Font(color="1D5FD0", underline="single")
        if r_i % 2 == 0:
            pass
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(len(rows) + 1, 1)}"
    widths = widths or []
    for c in range(1, len(headers) + 1):
        w = widths[c - 1] if c <= len(widths) else 16
        ws.column_dimensions[get_column_letter(c)].width = w
    return ws


def _save(wb: Workbook, path: Path):
    if "Sheet" in wb.sheetnames:
        del wb["Sheet"]
    wb.save(path)
    log.info("已生成 %s (%s)", path.name, ", ".join(wb.sheetnames))


# ---------------------------------------------------------------------------
# 1. 涨幅前100逐股证据核查
# ---------------------------------------------------------------------------

def _load_news(date_str: str, codes: list[str]) -> dict[str, pd.DataFrame]:
    cache = CACHE_DIR / f"news_{date_str.replace('-', '')}.csv"
    if cache.exists():
        try:
            old = pd.read_csv(cache, dtype=str)
            return {str(k): g for k, g in old.groupby("code")}
        except Exception as exc:  # noqa: BLE001
            log.warning("新闻缓存读取失败: %s", exc)
    out: dict[str, pd.DataFrame] = {}
    for i, code in enumerate(codes, start=1):
        df = fetch.safe_call(f"个股新闻-{code}", lambda c=code: ak.stock_news_em(symbol=c), retries=0)
        if not df.empty:
            out[code] = df
        if i % 20 == 0:
            log.info("新闻核查进度 %d/%d", i, len(codes))
    if out:
        all_df = pd.concat([df.assign(code=code) for code, df in out.items()], ignore_index=True)
        all_df.to_csv(cache, index=False, encoding="utf-8")
    return out


def _map_by_code(df: pd.DataFrame) -> dict[str, dict]:
    out = {}
    if df.empty or "代码" not in df.columns:
        return out
    for _, r in df.iterrows():
        out[str(r["代码"]).zfill(6)] = r.to_dict()
    return out


def build_evidence_audit(date_str: str, con) -> dict:
    top = db.read_df(con, "SELECT * FROM top_movers WHERE trade_date=? ORDER BY rank", (date_str,))
    if top.empty:
        raise RuntimeError(f"未找到 {date_str} 的涨幅前100数据，请先运行 run_daily.py")
    codes = top["code"].astype(str).str.zfill(6).tolist()

    notices = fetch.fetch_notices(date_str)
    zt = fetch.fetch_zt_pool(date_str)
    strong = fetch.fetch_strong_pool(date_str)
    lhb = fetch.fetch_lhb(date_str)
    news_map = _load_news(date_str, codes)

    notice_map: dict[str, list[dict]] = defaultdict(list)
    if not notices.empty and {"code", "title"}.issubset(notices.columns):
        for _, r in notices.iterrows():
            notice_map[str(r["code"]).zfill(6)].append(r.to_dict())
    zt_map = _map_by_code(zt)
    strong_map = _map_by_code(strong)
    lhb_map = _map_by_code(lhb)

    summary_rows: list[list] = []
    detail_rows: list[list] = []
    for _, t in top.iterrows():
        code = str(t["code"]).zfill(6)
        name, chg = str(t["name"]), float(t["pct_chg"])
        rank = int(t["rank"])
        items: list[dict] = []

        # 当日公告（含链接）
        for nr in notice_map.get(code, []):
            title = str(nr.get("title", ""))
            tag = _match_notice(title)[0] if _match_notice(title) else "其他公告"
            risk = "风险类" if any(k in title for k in NEGATIVE_KEYWORDS) else "非风险类"
            items.append({"类别": "当日公告", "来源": "东方财富公告", "摘要": f"[{tag}/{risk}] {title[:100]}",
                          "链接": str(nr.get("url", "")), "硬证据": "是"})

        # 涨停池
        z = zt_map.get(code)
        if z:
            items.append({"类别": "涨停池", "来源": "东方财富涨停池",
                          "摘要": f"涨停统计{z.get('涨停统计','')}、连板{z.get('连板数','')}板、"
                                  f"封板资金{float(z.get('封板资金',0) or 0)/1e8:.2f}亿、"
                                  f"首次封板{z.get('首次封板时间','')}、炸板{z.get('炸板次数','')}次",
                          "链接": "", "硬证据": "是"})

        # 强势股池
        s = strong_map.get(code)
        if s:
            reason = str(s.get("入选理由", ""))
            items.append({"类别": "强势股池", "来源": "东方财富强势股池",
                          "摘要": f"入选理由：{reason}；是否新高：{s.get('是否新高','')}；量比：{s.get('量比','')}",
                          "链接": "", "硬证据": "是"})

        # 龙虎榜
        l = lhb_map.get(code)
        if l:
            net = float(l.get("龙虎榜净买额", 0) or 0)
            items.append({"类别": "龙虎榜", "来源": "东方财富龙虎榜",
                          "摘要": f"净买额{net/1e8:+.2f}亿；上榜原因：{str(l.get('上榜原因',''))[:60]}；解读：{str(l.get('解读',''))[:40]}",
                          "链接": "", "硬证据": "是"})

        # 当日个股新闻（每只最多 3 条，保留链接便于逐个核对）
        news_df = news_map.get(code)
        news_today = 0
        if news_df is not None and not news_df.empty:
            today_prefix = date_str[:10]
            cols = news_df.columns
            sub = news_df[news_df["发布时间"].astype(str).str.startswith(today_prefix)] if "发布时间" in cols else news_df
            for _, nr in sub.head(3).iterrows():
                title = str(nr.get("新闻标题", ""))
                src = str(nr.get("文章来源", ""))
                link = str(nr.get("新闻链接", ""))
                items.append({"类别": "当日新闻", "来源": f"东方财富个股新闻·{src}",
                              "摘要": title[:100], "链接": link, "硬证据": "是"})
                news_today += 1

        # 量价与行业（辅助证据，非独立催化）
        vol_parts = []
        for col, label, fmt in (("vol_ratio", "量比", "{:.2f}"), ("turnover", "换手率", "{:.1f}%"),
                                ("main_inflow", "主力净流入", "{:+.2f}亿")):
            v = pd.to_numeric(t.get(col), errors="coerce")
            if pd.notna(v) and v != 0:
                val = v / 1e8 if col == "main_inflow" else v
                vol_parts.append(f"{label}{fmt.format(val)}")
        if vol_parts:
            items.append({"类别": "量价特征", "来源": "腾讯行情快照",
                          "摘要": "、".join(vol_parts), "链接": "", "硬证据": "否"})
        ind = str(t.get("industry", ""))
        if ind and ind != "nan":
            items.append({"类别": "所属行业", "来源": "行业映射",
                          "摘要": ind, "链接": "", "硬证据": "否"})

        hard = [x for x in items if x["硬证据"] == "是"]
        cats = list(dict.fromkeys(x["类别"] for x in hard))
        conclusion = "有明确证据" if hard else ("仅量价/行业辅助" if items else "无证据")
        first_link = next((x["链接"] for x in hard if x["链接"]), "")

        summary_rows.append([
            rank, code, name, chg, str(t["reason_cat"]), str(t["confidence"]),
            len(items), len(hard), "、".join(cats) or "-",
            sum(1 for x in items if x["类别"] == "当日公告"), news_today,
            conclusion,
            "；".join(f"[{x['类别']}] {x['摘要']}" for x in hard[:3]) or
            ("；".join(x["摘要"] for x in items[:2]) if items else "未检索到任何证据"),
            first_link,
        ])
        for x in items:
            detail_rows.append([rank, code, name, chg, x["类别"], x["来源"], x["摘要"],
                                x["链接"], x["硬证据"], "是" if x["链接"] else "可追溯至数据源"])

    wb = Workbook()
    _write_sheet(wb, "逐股核查汇总",
                 ["#", "代码", "名称", "涨跌幅", "原归因分类", "原置信度", "证据条数", "硬证据条数",
                  "证据类型", "公告数", "当日新闻数", "核查结论", "主要证据摘要", "首条证据链接"],
                 summary_rows,
                 widths=[6, 10, 14, 10, 24, 10, 10, 11, 24, 8, 11, 16, 72, 36],
                 pct_cols=(4,), link_cols=(14,), wrap_cols=(13,))
    _write_sheet(wb, "证据明细(逐条)",
                 ["#", "代码", "名称", "涨跌幅", "证据类别", "数据来源", "证据摘要", "原文链接", "硬证据", "追溯性"],
                 detail_rows,
                 widths=[6, 10, 14, 10, 12, 26, 82, 48, 9, 18],
                 pct_cols=(4,), link_cols=(8,), wrap_cols=(7,))
    _write_sheet(wb, "核查说明", ["项目", "说明"], [
        ["核查对象", f"{date_str} 沪深A股涨幅前 100 名（逐一核对公告/涨停池/强势股池/龙虎榜/当日个股新闻/量价）"],
        ["硬证据定义", "当日公告、涨停池、强势股池、龙虎榜、当日个股新闻（含可点击原文链接），可独立追溯"],
        ["辅助证据", "量价特征与所属行业，仅作为背景，不单独认定「有明确催化」"],
        ["核查结论", "有明确证据=至少1条硬证据；仅量价/行业辅助=无硬证据；无证据=无任何记录"],
        ["数据边界", "当日新闻最多展示每只 3 条；个股新闻接口仅覆盖东财收录内容，未收录不等于无催化"],
        ["生成时间", now_str()],
    ], widths=[18, 100], wrap_cols=(2,))
    path = REPORT_DIR / f"{date_str}_涨幅前100证据核查.xlsx"
    _save(wb, path)
    return {"path": path, "summary": summary_rows, "details": detail_rows,
            "hard_count": sum(1 for r in summary_rows if r[11] == "有明确证据"),
            "total": len(summary_rows)}


# ---------------------------------------------------------------------------
# 2. 预测核验结果 Excel
# ---------------------------------------------------------------------------

def build_prediction_excel(date_str: str, con) -> dict:
    pred = db.read_df(con, "SELECT * FROM predictions ORDER BY predicted_ex_date, code")
    div_hist = db.read_df(con, "SELECT * FROM dividends")
    bt = backtest_prediction_accuracy(div_hist, [int(date_str[:4]) - 2, int(date_str[:4]) - 1])

    rows = []
    for _, r in pred.iterrows():
        rows.append([
            int(r["pred_id"]), r["created_date"], r["market"], r["code"], r["name"],
            int(r["target_year"]), r["predicted_ex_date"], r["confidence"], r["hist_std_days"],
            r["basis"], r["history_dates"], r["status"], r["evaluated_date"],
            r["actual_ex_date"], None if pd.isna(r["delta_days"]) else int(r["delta_days"]),
            r["result"],
        ])
    resolved = pred[pred["status"] == "resolved"] if not pred.empty else pd.DataFrame()
    hit = int(resolved["result"].isin(["正常", "轻微偏差"]).sum()) if not resolved.empty else 0
    normal = int((resolved["result"] == "正常").sum()) if not resolved.empty else 0
    metrics = [
        ["累计冻结预测", len(pred)], ["待核验", int((pred["status"] == "pending").sum()) if not pred.empty else 0],
        ["已到核验窗口", len(resolved)], ["命中数(±7天)", hit],
        ["命中率(±7天)", f"{hit/len(resolved)*100:.1f}%" if len(resolved) else "-"],
        ["正常数(±3天)", normal],
        ["正常率(±3天)", f"{normal/len(resolved)*100:.1f}%" if len(resolved) else "-"],
        ["回测样本数(无未来函数)", bt["total"]],
        ["回测命中率(±7天)", f"{bt['hit_rate']}%" if bt["hit_rate"] is not None else "-"],
        ["回测正常率(±3天)", f"{bt['normal_rate']}%" if bt["normal_rate"] is not None else "-"],
        ["回测命中样本平均绝对偏差", f"{bt['mae_days']} 天" if bt["mae_days"] is not None else "-"],
        ["生成时间", now_str()],
    ]
    bt_rows = [[b["year"], b["candidates"], b["hit"], b["hit_rate"], b["normal"], b["normal_rate"], b["mae_days"]]
               for b in bt.get("years", [])]
    conf_rows = []
    if not resolved.empty:
        for conf, grp in resolved.groupby("confidence"):
            conf_rows.append([conf, len(grp), round(grp["result"].isin(["正常", "轻微偏差"]).mean() * 100, 1),
                              round((grp["result"] == "正常").mean() * 100, 1)])

    wb = Workbook()
    _write_sheet(wb, "预测冻结与核验",
                 ["ID", "生成日期", "市场", "代码", "名称", "目标年度", "预测除息日", "置信度", "历史偏差(天)",
                  "预测依据", "历史除息日", "状态", "核验日期", "实际除息日", "偏差(天)", "判定结果"],
                 rows,
                 widths=[8, 12, 7, 10, 14, 10, 14, 9, 12, 70, 60, 10, 12, 14, 10, 14],
                 wrap_cols=(10, 11))
    _write_sheet(wb, "核验与回测汇总", ["指标", "数值"], metrics, widths=[28, 24])
    _write_sheet(wb, "同规则历史回测", ["预测年度", "候选数", "命中数(±7天)", "命中率(%)", "正常数(±3天)", "正常率(%)", "平均绝对偏差(天)"],
                 bt_rows, widths=[12, 12, 16, 12, 16, 12, 18])
    if conf_rows:
        _write_sheet(wb, "按置信度分组", ["置信度", "已核验", "命中率(%)", "正常率(%)"], conf_rows, widths=[12, 12, 14, 14])
    _write_sheet(wb, "判定口径", ["项目", "规则"], [
        ["候选条件", "上一年有除权除息、当年截至今日尚未除权除息、且仍在沪深A股活跃上市清单中"],
        ["预测方法", "以最近一次除权除息日月日为基准顺延至下一个未来年度，仅按工作日顺延（未扣法定节假日）"],
        ["冻结机制", "首次生成即写入 predictions 表，其后绝不回改预测日期，保证正确率可审计"],
        ["命中/正常", "预测日 ±7 天内出现真实除息日 = 命中；±3 天 = 正常；4~7 天 = 轻微偏差；超窗未派息 = 未命中(异常)"],
        ["回测口径", "严格无未来函数：每个预测年度只用该年 1 月 1 日之前的历史除息记录做预测，再与当年真实除息日核对"],
    ], widths=[18, 108], wrap_cols=(2,))
    path = REPORT_DIR / f"{date_str}_预测核验结果.xlsx"
    _save(wb, path)
    return {"path": path, "metrics": metrics, "backtest": bt, "total": len(pred)}


# ---------------------------------------------------------------------------
# 3. 分红时间表 Excel
# ---------------------------------------------------------------------------

def build_dividend_schedule(date_str: str, con) -> dict:
    today_dt = date.fromisoformat(date_str)
    tomorrow = today_dt + timedelta(days=1)
    horizon = 30

    # 已公告：百度日历未来 30 天 + 东财分红送配已公布的未来除息日
    cal_frames = []
    for i in range(1, horizon + 1):
        d = (today_dt + timedelta(days=i)).strftime(DATE_FMT)
        df = fetch.fetch_daily_dividend_calendar(d)
        if not df.empty:
            cal_frames.append(df)
    cal = pd.concat(cal_frames, ignore_index=True) if cal_frames else pd.DataFrame()
    db_div = db.read_df(con, "SELECT * FROM dividends WHERE ex_date >= ? AND market='A'", (tomorrow.strftime(DATE_FMT),))
    if not db_div.empty:
        db_div = db_div.rename(columns={"cash_text": "cash_text_db", "report_period": "report_period_db"})
        db_div["name"] = db_div["name"].astype(str)

    announced: dict[tuple[str, str], dict] = {}
    if not cal.empty:
        for _, r in cal.iterrows():
            code = str(r["code"]).zfill(6)
            cash = str(r.get("cash_text", "-"))
            stock = str(r.get("stock_text", "-"))
            transfer = str(r.get("transfer_text", "-"))
            plan = "；".join([x for x in (cash if cash not in ("-", "nan", "") else "",
                                          stock if stock not in ("-", "nan", "") else "",
                                          transfer if transfer not in ("-", "nan", "") else "") if x]) or "-"
            announced[(code, str(r["ex_date"])[:10])] = {
                "code": code, "name": str(r["name"]), "ex_date": str(r["ex_date"])[:10],
                "cash": cash, "plan": plan, "report_period": str(r.get("report_period", "-")),
                "source": "百度股市通分红日历",
            }
    if not db_div.empty:
        for _, r in db_div.iterrows():
            code = str(r["code"]).zfill(6)
            ex = str(r["ex_date"])[:10]
            if (code, ex) in announced:
                continue
            cash = r.get("cash_text_db")
            if pd.isna(cash) or str(cash) in ("", "nan"):
                cash = f"每10股派{float(r['cash_per10']):.2f}元" if pd.notna(r.get("cash_per10")) else "-"
            announced[(code, ex)] = {
                "code": code, "name": str(r["name"]), "ex_date": ex,
                "cash": str(cash), "plan": str(cash),
                "report_period": str(r.get("report_period_db", r.get("report_period", "-"))),
                "source": "东方财富分红送配",
            }
    ann_rows = []
    for item in sorted(announced.values(), key=lambda x: (x["ex_date"], x["code"])):
        d = date.fromisoformat(item["ex_date"])
        ann_rows.append([
            item["ex_date"], (d - today_dt).days, d.strftime("%a"), item["code"], item["name"],
            item["plan"], item["report_period"], "已公告(确定)", item["source"],
        ])

    pred = db.read_df(con, "SELECT * FROM predictions WHERE status='pending' ORDER BY predicted_ex_date, code")
    pred_rows = []
    for _, r in pred.iterrows():
        d = date.fromisoformat(str(r["predicted_ex_date"])[:10])
        pred_rows.append([
            r["predicted_ex_date"], (d - today_dt).days, d.strftime("%a"), r["market"], r["code"],
            r["name"], r["confidence"], r["hist_std_days"], r["basis"], "模型预测(非公告)",
        ])

    # 月度分布
    monthly = Counter(x[0][:7] for x in ann_rows)
    monthly_p = Counter(str(x[0])[:7] for x in pred_rows)
    months = sorted(set(monthly) | set(monthly_p))
    month_rows = [[m, monthly.get(m, 0), monthly_p.get(m, 0), monthly.get(m, 0) + monthly_p.get(m, 0)] for m in months]

    tomorrow_rows = [x for x in ann_rows if x[0] == tomorrow.strftime(DATE_FMT)]
    wb = Workbook()
    _write_sheet(wb, "明日除息明细",
                 ["除息日", "倒计时(天)", "星期", "代码", "名称", "分红/送转方案", "报告期", "确定性", "来源"],
                 tomorrow_rows or [["-", "-", "-", "-", "明日暂无已公告除息标的", "-", "-", "-", "-"]],
                 widths=[13, 12, 8, 10, 16, 30, 14, 15, 22])
    _write_sheet(wb, f"已公告除息时间表({horizon}天)",
                 ["除息日", "倒计时(天)", "星期", "代码", "名称", "分红/送转方案", "报告期", "确定性", "来源"],
                 ann_rows, widths=[13, 12, 8, 10, 16, 30, 14, 15, 22])
    _write_sheet(wb, "预测除息时间表",
                 ["预测除息日", "倒计时(天)", "星期", "市场", "代码", "名称", "置信度", "历史偏差(天)", "预测依据", "性质"],
                 pred_rows, widths=[14, 12, 8, 7, 10, 14, 9, 13, 70, 18], wrap_cols=(9,))
    _write_sheet(wb, "月度分布汇总", ["月份", "已公告除息数", "预测除息数", "合计"],
                 month_rows, widths=[12, 16, 16, 12])
    _write_sheet(wb, "时间口径说明", ["项目", "说明"], [
        ["除权除息日", "A股除权除息在除息日开盘前生效：当日 9:30 开盘价即为除息后价格，前一日为股权登记日"],
        ["现金到账", "分红现金到账时间由各上市公司公告决定，通常为除息日当日或之后数个交易日，本表不臆测具体到账时刻"],
        ["已公告时间表", f"覆盖 {tomorrow.strftime(DATE_FMT)} 起未来 {horizon} 天百度股市通分红日历与东财分红送配已公布除息日，按(代码,除息日)去重"],
        ["预测时间表", "来自「去年分红、今年未分红」模型的冻结预测，首次生成即锁定不回改，属于模型推算而非公司公告"],
        ["市场范围", "仅沪深A股，已剔除港股与北交所标的"],
        ["生成时间", now_str()],
    ], widths=[18, 108], wrap_cols=(2,))
    path = REPORT_DIR / f"{date_str}_分红时间表.xlsx"
    _save(wb, path)
    return {"path": path, "ann_rows": ann_rows, "pred_rows": pred_rows,
            "tomorrow_rows": tomorrow_rows, "month_rows": month_rows}


# ---------------------------------------------------------------------------
# 3b. 招投标结果与中央政策法规影响 Excel
# ---------------------------------------------------------------------------

def build_bid_policy_excel(date_str: str, con) -> dict:
    bids = db.read_df(con, "SELECT * FROM bid_results WHERE trade_date=? ORDER BY bid_type, code", (date_str,))
    pols = db.read_df(con, "SELECT * FROM policy_impacts WHERE trade_date=? ORDER BY policy", (date_str,))
    bid_rows = [[r["code"], r["name"], r["bid_type"], r["amount_text"], r["industry"],
                 None if pd.isna(r["pct_chg"]) else float(r["pct_chg"]), r["title"], r["url"]]
                for _, r in bids.iterrows()] if not bids.empty else []
    pol_rows = [[r["policy"], r["law"], r["authority"], r["direction"], r["industries"],
                 r["impact"], r["sector_reaction"], r["stock_reaction"], r["source"], r["excerpt"]]
                for _, r in pols.iterrows()] if not pols.empty else []
    wb = Workbook()
    _write_sheet(wb, "招投标结果",
                 ["代码", "名称", "类型", "金额", "所属行业", "当日涨跌幅", "公告标题", "原文链接"],
                 bid_rows or [["-", "当日暂无招投标结果类公告", "-", "-", "-", "-", "-", "-"]],
                 widths=[10, 14, 14, 22, 16, 12, 70, 52], pct_cols=(6,), link_cols=(8,), wrap_cols=(7,))
    _write_sheet(wb, "政策法规影响",
                 ["政策议题", "对应法规/文件", "机构", "影响方向", "关联行业", "影响逻辑",
                  "板块当日表现", "涨幅前100响应", "来源", "原文摘录"],
                 pol_rows or [["当日中央新闻未命中预设政策/法规关键词", "-", "-", "-", "-", "-", "-", "-", "-", "-"]],
                 widths=[20, 38, 24, 13, 32, 64, 42, 48, 16, 80], wrap_cols=(6, 7, 8, 10))
    _write_sheet(wb, "口径说明", ["项目", "说明"], [
        ["招投标结果", "筛选东财当日沪深A股公告中标题含「中标/预中标/中选/招标结果/成交结果/重大合同/采购合同/框架协议」的条目；金额仅在标题明示时摘录，其余以公告正文为准"],
        ["中央新闻来源", "央视《新闻联播》当日全文（主）+ 财联社电报 + 东财财经政策快讯"],
        ["政策法规映射", "仅在原文命中预设政策/法规关键词时输出，附原文摘录与来源；对应行业板块与涨幅前100个股响应为当日实际数据核对"],
        ["影响方向", "偏利好 / 结构性影响 / 中性待观察，为规则化定性，不代表投资建议"],
        ["生成时间", now_str()],
    ], widths=[18, 108], wrap_cols=(2,))
    path = REPORT_DIR / f"{date_str}_招投标与政策影响.xlsx"
    _save(wb, path)
    return {"path": path, "bid_rows": bid_rows, "pol_rows": pol_rows}


# ---------------------------------------------------------------------------
# 4. HTML 总览（便于直接预览）
# ---------------------------------------------------------------------------

def _esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


def build_overview_html(date_str: str, ev: dict, pred_out: dict, sched: dict, bp: dict) -> Path:
    def table(headers, rows, cls=""):
        th = "".join(f"<th>{_esc(h)}</th>" for h in headers)
        body = "".join("<tr>" + "".join(f"<td>{_esc(c)}</td>" for c in r) + "</tr>" for r in rows)
        return f"<div class='scroll'><table class='{cls}'><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>"

    ev_rows = [[r[0], r[1], r[2], f"{r[3]:+.2f}%", r[8] or "-", r[7], r[11], r[12]]
               for r in ev["summary"]]
    ann_rows = sched["ann_rows"]
    tomorrow_rows = sched["tomorrow_rows"]
    metrics = pred_out["metrics"]
    bt = pred_out["backtest"]
    bt_rows = [[b["year"], b["candidates"], b["hit"], f"{b['hit_rate']}%" if b["hit_rate"] is not None else "-",
                b["normal"], f"{b['normal_rate']}%" if b["normal_rate"] is not None else "-",
                f"{b['mae_days']} 天" if b["mae_days"] is not None else "-"] for b in bt.get("years", [])]
    pred_head = [[r[0], r[1]] for r in metrics]

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>深度核查与时间表 · {date_str}</title>
<style>
:root{{--bg:#f7f8fa;--fg:#1f2329;--muted:#646a73;--line:#e5e6eb;--card:#fff;--up:#d93025;--down:#1a9d5b;--accent:#1d5fd0}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}}
.wrap{{max-width:1200px;margin:0 auto;padding:26px 20px 60px}}h1{{font-size:25px;margin:0 0 6px}}
h2{{font-size:18px;margin:28px 0 10px;border-left:4px solid var(--accent);padding-left:10px}}
.sub{{color:var(--muted);margin-bottom:18px}}.narr{{background:#eef4ff;border:1px solid #d6e4ff;border-radius:8px;padding:10px 14px;margin:10px 0}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}}
.card-t{{color:var(--muted);font-size:13px}}.kpi{{font-size:28px;font-weight:700;color:var(--accent)}}
.scroll{{overflow-x:auto;max-height:520px;background:var(--card);border:1px solid var(--line);border-radius:8px}}
table{{width:100%;border-collapse:collapse;font-size:13px}}th,td{{padding:7px 9px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}}
th{{background:#f2f4f7;color:var(--muted);position:sticky;top:0}}td:last-child{{white-space:normal;min-width:240px;color:#4e5969}}
.tag{{padding:2px 8px;border-radius:10px;font-size:12px;background:#e6f7ee;color:#0f8a4d}}
.mono{{font-family:Consolas,monospace}}.note{{color:var(--muted);font-size:12px}}
</style></head><body><div class="wrap">
<h1>每日股票个人知识库 · 深度核查与时间表</h1>
<div class="sub">日期：{date_str}｜范围：沪深A股｜生成时间：{now_str()}（北京时间）</div>
<div class="cards">
<div class="card"><div class="card-t">涨幅前100 · 有明确证据</div><div class="kpi">{ev['hard_count']} / {ev['total']}</div><div class="note">逐股核查公告/涨停池/龙虎榜/当日新闻</div></div>
<div class="card"><div class="card-t">预测冻结与核验</div><div class="kpi">{pred_out['total']} 条</div><div class="note">全部待到期核验；同规则回测命中率 {bt['hit_rate']}%</div></div>
<div class="card"><div class="card-t">明日已公告除息</div><div class="kpi">{len(tomorrow_rows)} 只</div><div class="note">未来 30 天已公告 {len(ann_rows)} 条</div></div>
<div class="card"><div class="card-t">招投标 / 政策法规</div><div class="kpi">{len(bp['bid_rows'])} / {len(bp['pol_rows'])}</div><div class="note">中标公告 / 中央政策议题</div></div>
</div>
<h2>一、涨幅前 100 逐股证据核查</h2>
<div class="narr">对当日涨幅前 100 名逐只核对当日公告、涨停池、强势股池、龙虎榜、当日个股新闻（附原文链接）与量价特征；
其中 <b>{ev['hard_count']} 只</b>找到至少一条可追溯硬证据，其余 {ev['total']-ev['hard_count']} 只仅有量价/行业辅助，已标注。
完整逐条证据与原文链接见 Excel《{_esc(ev['path'].name)}》。</div>
{table(["#", "代码", "名称", "涨跌幅", "证据类型", "首条链接", "核查结论", "主要证据摘要"], ev_rows)}
<h2>二、预测核验结果</h2>
<div class="narr">预测首次生成即冻结不回改；当前 {pred_out['total']} 条冻结预测尚未到核验窗口，正确率将在预测日到达后逐日核验。
同规则对 {bt['years'][0]['year'] if bt.get('years') else '-'}、{bt['years'][-1]['year'] if bt.get('years') else '-'} 年无未来函数回测共 {bt['total']} 个样本，
命中率（±7天）{bt['hit_rate']}%、正常率（±3天）{bt['normal_rate']}%、命中样本平均绝对偏差 {bt['mae_days']} 天。
完整清单与判定口径见 Excel《{_esc(pred_out['path'].name)}》。</div>
{table(["指标", "数值"], pred_head)}
<h3>同规则历史回测</h3>
{table(["预测年度", "候选数", "命中数", "命中率", "正常数", "正常率", "平均绝对偏差"], bt_rows)}
<h2>三、分红时间表（明日及未来 30 天已公告）</h2>
<div class="narr">A股除权除息在除息日<b>开盘前生效</b>（当日 9:30 即为除息后价格）；分红现金到账时间以上市公司公告为准，本表不臆测具体到账时刻。
模型预测时间表（{len(sched['pred_rows'])} 条）见 Excel《{_esc(sched['path'].name)}》。</div>
<h3>明日（{tomorrow_rows[0][0] if tomorrow_rows else '暂无'}）除息明细</h3>
{table(["除息日", "倒计时", "星期", "代码", "名称", "分红/送转方案", "报告期", "确定性", "来源"], tomorrow_rows)}
<h3>未来 30 天已公告除息时间表</h3>
{table(["除息日", "倒计时", "星期", "代码", "名称", "分红/送转方案", "报告期", "确定性", "来源"], ann_rows)}
<h2>四、招投标结果与中央新闻对应政策/法规影响</h2>
<div class="narr">当日招投标结果类公告 {len(bp['bid_rows'])} 条；中央新闻对应政策/法规议题 {len(bp['pol_rows'])} 项，
逐项核对板块与涨幅前100响应。完整原文摘录与链接见 Excel《{_esc(bp['path'].name)}》。</div>
<h3>4.1 当日招投标结果</h3>
{table(["代码", "名称", "类型", "金额", "所属行业", "当日涨跌幅", "公告标题", "原文链接"], bp["bid_rows"])}
<h3>4.2 中央新闻对应政策/法规与行业影响</h3>
{table(["政策议题", "对应法规/文件", "机构", "影响方向", "关联行业", "影响逻辑", "板块当日表现", "涨幅前100响应", "来源", "原文摘录"],
       [r[:2] + r[3:6] + r[6:10] for r in bp["pol_rows"]])}
<div class="note" style="margin-top:20px">免责声明：以上内容基于公开数据和量化分析，仅供参考，不构成投资建议。市场有风险，投资需谨慎。</div>
</div></body></html>"""
    path = REPORT_DIR / f"{date_str}_深度核查.html"
    path.write_text(doc, encoding="utf-8")
    log.info("已生成 %s", path.name)
    return path


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--date", default=today_str())
    args = p.parse_args()
    date_str = args.date
    con = db.open_connection()
    try:
        ev = build_evidence_audit(date_str, con)
        pred_out = build_prediction_excel(date_str, con)
        sched = build_dividend_schedule(date_str, con)
        bp = build_bid_policy_excel(date_str, con)
        overview = build_overview_html(date_str, ev, pred_out, sched, bp)
        print("DELIVERABLES:")
        for x in (ev["path"], pred_out["path"], sched["path"], bp["path"], overview):
            print(" -", x)
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
