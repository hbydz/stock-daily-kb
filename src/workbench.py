"""每日股票个人知识库 · 交互式工作台生成器。

把当日所有分析结果（标的概况、分红日历、预测核验、涨幅前100、招投标与政策影响）
打包为单文件离线工作台 HTML，内嵌 JSON 数据，零外部依赖、零积分消耗。
每日流水线 run_daily.py 执行后自动刷新 reports/workbench.html。
"""
from __future__ import annotations

import json
import shutil
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from config import REPORT_DIR, now_str

ROOT_DIR = Path(__file__).resolve().parent.parent
WORKBENCH_PATH = REPORT_DIR / "workbench.html"


def ensure_echarts_vendor():
    """把 vendor/echarts.min.js 复制到 reports/vendor/，保证 reports/ 单独发布（GitHub Pages docs/）时图表也能加载。"""
    src = ROOT_DIR / "vendor" / "echarts.min.js"
    dst = REPORT_DIR / "vendor" / "echarts.min.js"
    if not src.exists():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    if (not dst.exists()) or dst.stat().st_size != src.stat().st_size:
        shutil.copyfile(src, dst)


def _clean(obj):
    """把 DataFrame / numpy / NaN 转为可 JSON 序列化的纯 Python 对象。"""
    if isinstance(obj, pd.DataFrame):
        return [_clean(r) for r in obj.to_dict("records")]
    if isinstance(obj, pd.Series):
        return _clean(obj.to_dict())
    if isinstance(obj, dict):
        return {str(k): _clean(v) for k, v in obj.items()
                if v is not None and not (isinstance(v, float) and pd.isna(v))}
    if isinstance(obj, (list, tuple, set)):
        return [_clean(x) for x in obj]
    if hasattr(obj, "item"):
        try:
            return _clean(obj.item())
        except Exception:  # noqa: BLE001
            pass
    if pd.isna(obj):
        return None
    return obj


def collect_payload(con, date_str: str, ov: dict, div: dict, pred: dict,
                    top: dict, extra: dict, sources: list[str]) -> dict:
    """从分析结果与 SQLite 知识库汇总工作台数据。"""
    o = ov.get("A", {})
    max_date = (date.fromisoformat(date_str) + timedelta(days=30)).isoformat()

    # 未来 30 天已公告除息
    ann = pd.read_sql_query(
        "SELECT code, name, ex_date, report_period, cash_text, ann_date, source "
        "FROM dividends WHERE market='A' AND ex_date >= ? AND ex_date <= ? "
        "ORDER BY ex_date, code", con, params=(date_str, max_date))
    ann_rows = []
    for r in ann.to_dict("records"):
        try:
            delta = (date.fromisoformat(str(r["ex_date"])[:10]) - date.fromisoformat(date_str)).days
        except Exception:  # noqa: BLE001
            delta = None
        ann_rows.append({**r, "countdown": delta})

    # 分红历史月度分布（近 3 年）
    div_monthly = []
    try:
        dm = pd.read_sql_query(
            "SELECT substr(ex_date,1,7) AS ym, COUNT(*) AS cnt FROM dividends "
            "WHERE market='A' AND ex_date >= ? AND ex_date <= ? GROUP BY ym ORDER BY ym",
            con, params=(f"{int(date_str[:4]) - 3}-01-01", date_str))
        div_monthly = dm.to_dict("records")
    except Exception:  # noqa: BLE001
        pass

    # 预测冻结清单
    pred_rows = pd.read_sql_query("SELECT * FROM predictions ORDER BY predicted_ex_date, code", con).to_dict("records")

    # 涨幅前 100
    top_rows = pd.read_sql_query(
        "SELECT * FROM top_movers WHERE trade_date=? AND market='A' ORDER BY rank",
        con, params=(date_str,)).to_dict("records")

    # 招投标与政策
    bid_rows = pd.read_sql_query(
        "SELECT * FROM bid_results WHERE trade_date=? ORDER BY code", con, params=(date_str,)).to_dict("records")
    pol_rows = pd.read_sql_query(
        "SELECT * FROM policy_impacts WHERE trade_date=? ORDER BY policy", con, params=(date_str,)).to_dict("records")

    # 成交额榜 Top 20
    try:
        q = pd.read_sql_query(
            "SELECT code, name, price, pct_chg, amount, turnover, industry, total_mv "
            "FROM daily_quotes WHERE trade_date=? AND market='A' ORDER BY amount DESC LIMIT 20",
            con, params=(date_str,)).to_dict("records")
    except Exception:  # noqa: BLE001
        q = o.get("turnover_leaders", [])

    # ---- 10 万元模拟盘（data/paper_trade*.csv/json） ----
    paper = {"daily": [], "holdings": [], "trades": [], "rules": {}, "strategy": ""}
    try:
        import csv as _csv
        from config import DATA_DIR as _DATA
        pt_path = _DATA / "paper_trade.json"
        if pt_path.exists():
            pt = json.loads(pt_path.read_text(encoding="utf-8"))
            paper["strategy"] = pt.get("strategy", "")
            paper["init_date"] = pt.get("init_date")
            paper["capital"] = pt.get("capital")
            paper["cash"] = pt.get("cash")
            paper["rules"] = pt.get("rules", {})
        for fn, key in (("paper_trade_daily.csv", "daily"),
                        ("paper_trade_holdings.csv", "holdings"),
                        ("paper_trade_trades.csv", "trades")):
            p = _DATA / fn
            if not p.exists():
                continue
            with p.open(encoding="utf-8-sig", newline="") as f:
                rows = list(_csv.DictReader(f))
            if key == "holdings":
                rows = [r for r in rows if r.get("trade_date") == date_str]
            paper[key] = rows
    except Exception:  # noqa: BLE001
        pass

    # ---- 明日 10 只 · 模拟参考（候选池：当日中标/预中标公告 + 政策映射；剔除涨停/ST/高价） ----
    picks = []
    try:
        bids_today = pd.read_sql_query(
            "SELECT code, name, bid_type, title, amount_text, pct_chg FROM bid_results WHERE trade_date=?",
            con, params=(date_str,))
        dq = pd.read_sql_query(
            "SELECT code, name, price, pct_chg, amount FROM daily_quotes WHERE trade_date=? AND market='A'",
            con, params=(date_str,))
        dq_map = {str(r["code"]).zfill(6): r for r in dq.to_dict("records")}
        pol_names = set()
        try:
            import re as _re
            pol = pd.read_sql_query(
                "SELECT stock_reaction FROM policy_impacts WHERE trade_date=?", con, params=(date_str,))
            for txt in pol["stock_reaction"].astype(str).tolist():
                for nm in _re.findall(r"([\u4e00-\u9fa5A-Za-z0-9\-\*]{2,12})\(", txt):
                    pol_names.add(nm)
        except Exception:  # noqa: BLE001
            pass
        cand = {}
        for r in bids_today.to_dict("records"):
            code = str(r["code"]).zfill(6)
            q = dq_map.get(code)
            if q is None:
                continue
            cand[code] = {"code": code, "name": str(r.get("name") or q["name"]),
                          "bid_type": str(r.get("bid_type") or ""), "title": str(r.get("title") or ""),
                          "price": float(q["price"] or 0), "pct_chg": float(q["pct_chg"] or 0)}
        for code, q in dq_map.items():
            if code in cand:
                continue
            if str(q.get("name") or "") in pol_names:
                cand[code] = {"code": code, "name": str(q["name"]), "bid_type": "", "title": "政策映射",
                              "price": float(q["price"] or 0), "pct_chg": float(q["pct_chg"] or 0)}
        for c in cand.values():
            code, name, price, pctv = c["code"], c["name"], c["price"], c["pct_chg"]
            if not (price > 0) or price * 100 > 12000:
                continue
            if "ST" in name or "退" in name or name.startswith("N") or name.startswith("C"):
                continue
            limit = 19.8 if (code.startswith("30") or code.startswith("68")) else (
                29.8 if (code[:1] in ("8", "4") or code.startswith("92")) else 9.8)
            if pctv >= limit or pctv < 0:   # 剔除涨停/接近涨停与下跌
                continue
            score, tags = 0.0, []
            if c["bid_type"]:
                score += 3; tags.append(c["bid_type"])
                if "中标" in c["bid_type"]:
                    score += 0.5
            if name in pol_names:
                score += 2; tags.append("政策映射")
            if 0 < pctv < 5:
                score += 1; tags.append("温和上涨")
            picks.append({
                "code": code, "name": name, "price": round(price, 2),
                "pct_chg": round(pctv, 2),
                "reason_cat": c["bid_type"] or "政策映射",
                "confidence": "高" if c["bid_type"] else "中",
                "reason": (c["title"] or c["bid_type"] or "政策映射")[:160],
                "score": round(score, 2), "tags": tags,
                "buy_low": round(price * 0.97, 2), "buy_high": round(price * 1.00, 2),
                "stop": round(price * 0.93, 2), "target": round(price * 1.06, 2),
            })
        picks.sort(key=lambda x: (-x["score"], -x["pct_chg"]))
        picks = picks[:10]
    except Exception:  # noqa: BLE001
        picks = []

    return _clean({
        "date": date_str,
        "generated_at": now_str(),
        "sources": sources,
        "paper": paper,
        "picks": picks,
        "overview": {**o, "turnover_leaders": q},
        "dividends": {
            "records": div.get("records", []),
            "period_map": div.get("period_map", []),
            "narrative": div.get("narrative", ""),
            "announced": ann_rows,
            "monthly": div_monthly,
        },
        "predictions": {
            "rows": pred_rows,
            "backtest": pred.get("backtest", {}),
            "total": pred.get("total", len(pred_rows)),
            "pending": pred.get("pending", 0),
            "resolved": pred.get("resolved", 0),
            "hit_rate": pred.get("hit_rate"),
            "normal_rate": pred.get("normal_rate"),
            "mae_days": pred.get("mae_days"),
            "new_count": pred.get("new_count", 0),
            "by_confidence": pred.get("by_confidence", {}),
            "narrative": pred.get("narrative", ""),
        },
        "top": {"rows": top_rows, "narrative": top.get("narrative", "")},
        "policy": {
            "bids": bid_rows,
            "policies": pol_rows,
            "narrative": extra.get("narrative", ""),
            "news_count": extra.get("news_count", 0),
            "cctv_count": extra.get("cctv_count", 0),
        },
    })


TEMPLATE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>每日股票个人知识库 · 投研工作台</title>
<script src="vendor/echarts.min.js"></script>
<style>
:root{
  --bg:#f4f6fa; --surface:#ffffff; --surface-2:#f8fafc; --line:#e4e9f2; --line-2:#eef2f7;
  --text:#162034; --muted:#66748c; --faint:#94a3b8;
  --brand:#2563eb; --brand-soft:#eaf1ff; --nav:#0f172a; --nav-2:#1e293b; --nav-text:#cbd5e1;
  --up:#d92d20; --up-soft:#fef2f2; --down:#16a34a; --down-soft:#f0fdf4;
  --amber:#d97706; --amber-soft:#fffbeb; --purple:#7c3aed; --purple-soft:#f5f3ff;
  --shadow:0 1px 2px rgba(15,23,42,.04),0 4px 16px rgba(15,23,42,.04);
  --r:10px;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;height:100%}
body{background:var(--bg);color:var(--text);font:13px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;-webkit-font-smoothing:antialiased}
.num{font-variant-numeric:tabular-nums;font-feature-settings:"tnum"}
.up{color:var(--up)} .down{color:var(--down)} .flat{color:var(--muted)}
button,input,select{font:inherit;color:inherit}
button{cursor:pointer}
a{color:var(--brand);text-decoration:none} a:hover{text-decoration:underline}
.app{display:flex;min-height:100vh}
/* ---------- Sidebar ---------- */
.side{width:228px;flex:0 0 228px;background:var(--nav);color:var(--nav-text);display:flex;flex-direction:column;position:sticky;top:0;height:100vh;z-index:20}
.brand{padding:20px 18px 16px;border-bottom:1px solid rgba(255,255,255,.07)}
.brand .logo{display:flex;align-items:center;gap:10px}
.brand .mark{width:32px;height:32px;border-radius:8px;background:linear-gradient(135deg,#3b82f6,#1d4ed8);display:grid;place-items:center;color:#fff;font-weight:800;font-size:15px;letter-spacing:-.5px}
.brand h1{margin:0;font-size:15px;color:#fff;font-weight:700;letter-spacing:.2px}
.brand .sub{font-size:11px;color:#7b8aa3;margin-top:2px}
.date-pill{margin-top:14px;display:inline-flex;align-items:center;gap:7px;background:rgba(59,130,246,.14);border:1px solid rgba(59,130,246,.28);color:#bfdbfe;border-radius:999px;padding:4px 11px;font-size:11px}
.dot{width:6px;height:6px;border-radius:50%;background:#34d399;box-shadow:0 0 0 3px rgba(52,211,153,.18)}
.nav{padding:14px 10px;flex:1;overflow:auto}
.nav-label{font-size:10px;letter-spacing:1.2px;text-transform:uppercase;color:#64748b;padding:8px 10px 6px}
.nav a{display:flex;align-items:center;gap:10px;padding:10px 12px;border-radius:8px;color:var(--nav-text);margin-bottom:3px;font-size:13px;transition:.15s;border:1px solid transparent}
.nav a:hover{background:rgba(255,255,255,.06);text-decoration:none;color:#fff}
.nav a.active{background:var(--brand);color:#fff;font-weight:600;box-shadow:0 4px 14px rgba(37,99,235,.35)}
.nav .ico{width:17px;height:17px;flex:0 0 17px;opacity:.9}
.nav .badge{margin-left:auto;font-size:10px;padding:1px 6px;border-radius:999px;background:rgba(255,255,255,.12);color:#e2e8f0}
.nav a.active .badge{background:rgba(255,255,255,.22)}
.side-foot{padding:12px 16px 16px;border-top:1px solid rgba(255,255,255,.07);font-size:10.5px;color:#64748b;line-height:1.65}
.side-foot b{color:#94a3b8;font-weight:600}
/* ---------- Main ---------- */
.main{flex:1;min-width:0;display:flex;flex-direction:column}
.topbar{height:60px;background:var(--surface);border-bottom:1px solid var(--line);display:flex;align-items:center;gap:14px;padding:0 24px;position:sticky;top:0;z-index:15}
.crumb{font-size:12px;color:var(--muted)} .crumb b{color:var(--text);font-size:14px;font-weight:700}
.topbar .spacer{flex:1}
.search{position:relative;width:260px}
.search input{width:100%;height:34px;border:1px solid var(--line);border-radius:8px;padding:0 12px 0 32px;background:var(--surface-2);font-size:12.5px;outline:none}
.search input:focus{border-color:var(--brand);background:#fff;box-shadow:0 0 0 3px var(--brand-soft)}
.search svg{position:absolute;left:10px;top:9px;color:var(--faint)}
.btn{height:34px;padding:0 12px;border:1px solid var(--line);background:#fff;border-radius:8px;font-size:12px;color:var(--text);display:inline-flex;align-items:center;gap:6px;white-space:nowrap}
.btn:hover{border-color:#cbd5e1;background:var(--surface-2)}
.btn.primary{background:var(--brand);color:#fff;border-color:var(--brand)}
.btn.primary:hover{background:#1d4ed8}
.content{padding:22px 24px 40px;max-width:1560px;width:100%;margin:0 auto}
.view{display:none} .view.active{display:block;animation:fade .18s ease}
@keyframes fade{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}
.vhead{display:flex;align-items:flex-end;gap:14px;margin-bottom:16px;flex-wrap:wrap}
.vhead h2{margin:0;font-size:20px;font-weight:700;letter-spacing:-.3px}
.vhead p{margin:2px 0 0;color:var(--muted);font-size:12.5px}
.tag{display:inline-flex;align-items:center;gap:5px;border-radius:6px;padding:3px 8px;font-size:11px;font-weight:600;background:var(--brand-soft);color:var(--brand)}
.tag.gray{background:#f1f5f9;color:var(--muted)}
.tag.green{background:var(--down-soft);color:var(--down)}
.tag.red{background:var(--up-soft);color:var(--up)}
.tag.amber{background:var(--amber-soft);color:var(--amber)}
.tag.purple{background:var(--purple-soft);color:var(--purple)}
/* ---------- Cards ---------- */
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(178px,1fr));gap:12px;margin-bottom:16px}
.kpi{background:var(--surface);border:1px solid var(--line);border-radius:var(--r);padding:14px 16px;box-shadow:var(--shadow);position:relative;overflow:hidden}
.kpi::before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--brand)}
.kpi.r::before{background:var(--up)} .kpi.g::before{background:var(--down)} .kpi.a::before{background:var(--amber)} .kpi.p::before{background:var(--purple)}
.kpi .t{font-size:11.5px;color:var(--muted);display:flex;align-items:center;justify-content:space-between}
.kpi .v{font-size:24px;font-weight:750;letter-spacing:-.6px;margin:6px 0 2px;line-height:1.15}
.kpi .m{font-size:11px;color:var(--faint)}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-bottom:16px}
.grid3{display:grid;grid-template-columns:1.15fr 1fr 1fr;gap:14px;margin-bottom:16px}
@media(max-width:1080px){.grid2,.grid3{grid-template-columns:1fr}}
.card{background:var(--surface);border:1px solid var(--line);border-radius:var(--r);box-shadow:var(--shadow);overflow:hidden;margin-bottom:14px}
.card-h{padding:13px 16px;border-bottom:1px solid var(--line-2);display:flex;align-items:center;gap:10px}
.card-h h3{margin:0;font-size:13.5px;font-weight:700}
.card-h .spacer{flex:1}
.card-h .hint{font-size:11px;color:var(--faint)}
.card-b{padding:14px 16px}
/* ---------- Charts ---------- */
.breadth{height:14px;border-radius:7px;overflow:hidden;display:flex;background:#eef2f7;margin:10px 0 14px}
.breadth i{display:block;height:100%}
.legend{display:flex;gap:16px;flex-wrap:wrap;font-size:11.5px;color:var(--muted)}
.legend span{display:inline-flex;align-items:center;gap:6px}
.legend i{width:8px;height:8px;border-radius:2px;display:inline-block}
.bar-row{display:grid;grid-template-columns:76px 1fr 62px;align-items:center;gap:8px;margin:7px 0;font-size:11.5px}
.bar-track{height:9px;border-radius:5px;background:#f1f5f9;position:relative;overflow:hidden}
.bar-fill{position:absolute;top:0;bottom:0;border-radius:5px}
.bar-mid{position:absolute;left:50%;top:0;bottom:0;width:1px;background:#cbd5e1}
.bar-val{text-align:right;font-weight:600}
.mini-bars{display:flex;align-items:flex-end;gap:5px;height:110px;padding-top:10px}
.mini-col{flex:1;display:flex;flex-direction:column;align-items:center;gap:4px;min-width:0}
.mini-col .bar{width:100%;max-width:26px;background:var(--brand);border-radius:3px 3px 0 0;min-height:2px}
.mini-col span{font-size:9px;color:var(--faint);white-space:nowrap;overflow:hidden}
/* ---------- Table ---------- */
.tools{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:10px 16px;border-bottom:1px solid var(--line-2);background:var(--surface-2)}
.tools select,.tools input{height:30px;border:1px solid var(--line);border-radius:7px;padding:0 9px;background:#fff;font-size:12px;outline:none}
.tools input:focus,.tools select:focus{border-color:var(--brand)}
.tools .spacer{flex:1}
.tools .count{font-size:11.5px;color:var(--muted)}
.tbl-wrap{overflow:auto;max-height:620px}
table{width:100%;border-collapse:collapse;font-size:12px}
th{position:sticky;top:0;background:#f8fafc;z-index:2;text-align:left;font-weight:650;color:var(--muted);padding:9px 12px;border-bottom:1px solid var(--line);white-space:nowrap;font-size:11.5px}
th.sortable{cursor:pointer;user-select:none} th.sortable:hover{color:var(--brand)}
th .arrow{opacity:.35;margin-left:3px;font-size:9px} th.sorted .arrow{opacity:1;color:var(--brand)}
td{padding:9px 12px;border-bottom:1px solid var(--line-2);vertical-align:top}
tbody tr:hover{background:#f8fbff}
tbody tr.clickable{cursor:pointer}
td.clip{max-width:340px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
code.mono{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;background:#f1f5f9;padding:1px 5px;border-radius:4px;font-size:11px;color:#334155}
.pager{display:flex;align-items:center;justify-content:flex-end;gap:8px;padding:10px 16px;font-size:11.5px;color:var(--muted)}
.pager button{border:1px solid var(--line);background:#fff;border-radius:6px;padding:3px 9px;font-size:11.5px}
.pager button:disabled{opacity:.4;cursor:default}
/* ---------- Subtabs & notes ---------- */
.subtabs{display:flex;gap:4px;border-bottom:1px solid var(--line);padding:0 16px;background:var(--surface-2);overflow:auto}
.subtab{padding:10px 13px;border:none;background:none;color:var(--muted);font-size:12.5px;border-bottom:2px solid transparent;white-space:nowrap}
.subtab.active{color:var(--brand);font-weight:650;border-bottom-color:var(--brand)}
.note{background:var(--brand-soft);border:1px solid #dbeafe;border-radius:8px;padding:10px 13px;font-size:12px;color:#1e40af;line-height:1.65}
.note.gray{background:var(--surface-2);border-color:var(--line);color:var(--muted)}
.kv{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.kv .box{background:var(--surface-2);border:1px solid var(--line-2);border-radius:8px;padding:10px 12px}
.kv .box .k{font-size:11px;color:var(--muted)} .kv .box .v{font-size:16px;font-weight:700;margin-top:3px}
/* ---------- Lists / policy cards ---------- */
.pol-card{border:1px solid var(--line);border-radius:9px;padding:14px 16px;margin-bottom:10px;background:#fff}
.pol-card:hover{border-color:#cbd5e1;box-shadow:var(--shadow)}
.pol-head{display:flex;align-items:center;gap:9px;flex-wrap:wrap;margin-bottom:7px}
.pol-head h4{margin:0;font-size:14px;font-weight:700}
.pol-grid{display:grid;grid-template-columns:1fr 1fr;gap:8px 18px;font-size:12px;margin-top:8px}
@media(max-width:860px){.pol-grid{grid-template-columns:1fr}}
.pol-grid .k{color:var(--faint);font-size:11px;margin-right:6px}
.excerpt{background:var(--surface-2);border-left:3px solid #cbd5e1;padding:8px 11px;border-radius:0 6px 6px 0;color:var(--muted);font-size:11.5px;margin-top:9px;line-height:1.65}
.quick{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:10px}
.quick .q{background:var(--surface-2);border:1px solid var(--line-2);border-radius:8px;padding:11px 13px;cursor:pointer;transition:.15s}
.quick .q:hover{border-color:var(--brand);background:#f8fbff}
.quick .q .qt{font-size:12px;font-weight:700;margin-bottom:4px}
.quick .q .qd{font-size:11.5px;color:var(--muted)}
/* ---------- Drawer ---------- */
.mask{position:fixed;inset:0;background:rgba(15,23,42,.42);z-index:40;display:none}
.mask.show{display:block}
.drawer{position:fixed;right:0;top:0;bottom:0;width:min(540px,94vw);background:#fff;z-index:41;transform:translateX(100%);transition:transform .22s ease;display:flex;flex-direction:column;box-shadow:-10px 0 40px rgba(15,23,42,.16)}
.drawer.show{transform:none}
.drawer-h{padding:16px 20px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:10px}
.drawer-h h3{margin:0;font-size:16px;flex:1}
.drawer-b{padding:16px 20px;overflow:auto;flex:1}
.ev{border:1px solid var(--line-2);border-left:3px solid var(--brand);border-radius:0 7px 7px 0;padding:9px 11px;margin-bottom:8px;font-size:12px;line-height:1.6}
.ev .src{font-size:10.5px;color:var(--faint);margin-top:4px}
.empty{padding:28px;text-align:center;color:var(--faint);font-size:12px}
.toast{position:fixed;bottom:22px;left:50%;transform:translateX(-50%) translateY(20px);background:var(--nav);color:#fff;padding:9px 16px;border-radius:8px;font-size:12px;opacity:0;transition:.2s;z-index:60;pointer-events:none}
.toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
@media(max-width:820px){.side{width:64px;flex-basis:64px}.brand h1,.brand .sub,.brand .date-pill,.nav-label,.nav .tx,.nav .badge,.side-foot{display:none}.brand{padding:16px 10px}.nav a{justify-content:center;padding:11px}.topbar{padding:0 12px}.content{padding:14px}.search{width:150px}}
</style>
</head>
<body>
<div class="app">
  <aside class="side">
    <div class="brand">
      <div class="logo"><div class="mark">投研</div><div><h1>每日投研工作台</h1><div class="sub">Stock Daily Knowledge Base</div></div></div>
      <div class="date-pill"><span class="dot"></span><span id="sideDate">—</span> · 沪深A股</div>
    </div>
    <nav class="nav" id="nav">
      <div class="nav-label">工作区</div>
      <a href="#overview" data-view="overview" class="active"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg><span class="tx">总览驾驶舱</span></a>
      <a href="#market" data-view="market"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 17l6-6 4 4 8-8"/><path d="M17 7h4v4"/></svg><span class="tx">标的概况</span></a>
      <a href="#dividend" data-view="dividend"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="5" width="18" height="16" rx="2"/><path d="M8 3v4M16 3v4M3 10h18"/></svg><span class="tx">分红日历</span><span class="badge" id="badgeDiv">0</span></a>
      <a href="#prediction" data-view="prediction"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg><span class="tx">预测核验</span><span class="badge" id="badgePred">0</span></a>
      <a href="#top100" data-view="top100"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 19h16M7 16V9m5 7V5m5 11v-5"/></svg><span class="tx">涨幅前100</span><span class="badge">100</span></a>
      <a href="#policy" data-view="policy"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 5h16v14H4z"/><path d="M8 9h8M8 13h8M8 17h5"/></svg><span class="tx">招投标与政策</span><span class="badge" id="badgePol">0</span></a>
      <a href="#paper" data-view="paper"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2v20M17 5H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6"/></svg><span class="tx">10万模拟盘</span><span class="badge" id="badgePaper">--</span></a>
      <a href="#picks" data-view="picks"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2l3 6 6 1-4.5 4.3 1 6.2L12 16.8 6.5 19.5l1-6.2L3 9l6-1z"/></svg><span class="tx">明日10只</span><span class="badge" id="badgePicks">10</span></a>
      <div class="nav-label" style="margin-top:10px">数据出口</div>
      <a href="__REPORT_LINK__" target="_blank"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/></svg><span class="tx">当日完整日报</span></a>
      <a href="__INDEX_LINK__" target="_blank"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/></svg><span class="tx">历史日报索引</span></a>
    </nav>
    <div class="side-foot">
      <div><b>数据源</b> GitHub 开源库 akshare</div>
      <div><b>范围</b> 沪深A股（60/00/30/68）</div>
      <div id="sideGen">—</div>
      <div style="margin-top:6px;color:#475569">公开数据量化整理，不构成投资建议</div>
    </div>
  </aside>
  <div class="main">
    <header class="topbar">
      <div class="crumb">个人知识库 / <b id="crumbTitle">总览驾驶舱</b></div>
      <div class="spacer"></div>
      <div class="search"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7"/><path d="M21 21l-4-4"/></svg><input id="globalSearch" placeholder="搜索代码 / 名称 / 关键词…"></div>
      <button class="btn" id="btnExport">导出当前表 CSV</button>
      <button class="btn primary" id="btnReport">查看日报</button>
    </header>
    <main class="content">
      <section class="view active" id="v-overview"></section>
      <section class="view" id="v-market"></section>
      <section class="view" id="v-dividend"></section>
      <section class="view" id="v-prediction"></section>
      <section class="view" id="v-top100"></section>
      <section class="view" id="v-policy"></section>
      <section class="view" id="v-paper"></section>
      <section class="view" id="v-picks"></section>
    </main>
  </div>
</div>
<div class="mask" id="mask"></div>
<div class="drawer" id="drawer"><div class="drawer-h"><h3 id="drawerTitle">详情</h3><button class="btn" id="drawerClose">关闭</button></div><div class="drawer-b" id="drawerBody"></div></div>
<div class="toast" id="toast"></div>
<script>
const D = __DATA__;
const $ = (s, r=document) => r.querySelector(s);
const esc = v => String(v == null ? '-' : v).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const num = (v, d=0) => v == null || isNaN(+v) ? '-' : (+v).toLocaleString('zh-CN',{minimumFractionDigits:d,maximumFractionDigits:d});
const pct = (v, d=2) => v == null || isNaN(+v) ? '-' : ((+v>0?'+':'') + (+v).toFixed(d) + '%');
const cls = v => +v > 0 ? 'up' : (+v < 0 ? 'down' : 'flat');
const short = (s, n=90) => { s = String(s||'-'); return s.length > n ? s.slice(0,n)+'…' : s; };
const TITLES = {overview:'总览驾驶舱',market:'标的概况',dividend:'分红日历',prediction:'预测核验',top100:'涨幅前100',policy:'招投标与政策',paper:'10万模拟盘',picks:'明日10只'};
const state = {view:'overview', search:'', exportRows:[], exportCols:[], exportName:'export'};
/* 图表基于 GitHub 开源 Apache ECharts 5.5.1（本地 vendor/，离线可用，红涨绿跌） */
const CHART = {};
const UP='#d92d20', DOWN='#16a34a', BLUE='#2563eb', MUTED='#94a3b8';
function chart(id, option){
  const el=document.getElementById(id); if(!el) return;
  if(!window.echarts){ el.innerHTML='<div class="empty">本地 ECharts 未加载</div>'; return; }
  const c=CHART[id]||echarts.init(el); CHART[id]=c;
  c.setOption(option, true);
}
window.addEventListener('resize',()=>Object.values(CHART).forEach(c=>c.resize()));
function toast(msg){ const t=$('#toast'); t.textContent=msg; t.classList.add('show'); clearTimeout(t._t); t._t=setTimeout(()=>t.classList.remove('show'),1800); }

/* 通用表格：支持排序、筛选、分页、CSV 导出、行点击 */
function makeTable(el, cols, rows, opts={}){
  opts = Object.assign({pageSize:25, sortKey:null, sortDir:-1, click:null, empty:'暂无数据'}, opts);
  let filtered = rows.slice(), sortKey=opts.sortKey, sortDir=opts.sortDir, page=1;
  const id = el.id || 'tbl';
  const wrap = document.createElement('div'); wrap.className='card'; el.appendChild(wrap);
  const tools = document.createElement('div'); tools.className='tools';
  tools.innerHTML = `<span class="count" data-role="count"></span><span class="spacer"></span>`;
  if(opts.filters) opts.filters.forEach(f=>{
    const sel=document.createElement('select'); sel.dataset.filter=f.key;
    sel.innerHTML=`<option value="">${esc(f.label)}：全部</option>`+f.options.map(o=>`<option value="${esc(o)}">${esc(o)}</option>`).join('');
    sel.onchange=()=>{page=1;render()}; tools.insertBefore(sel, tools.querySelector('.spacer'));
  });
  if(opts.search!==false){
    const inp=document.createElement('input'); inp.type='search'; inp.placeholder='表内筛选…'; inp.style.width='160px';
    inp.oninput=()=>{opts._q=inp.value.trim();page=1;render()}; tools.insertBefore(inp, tools.querySelector('.spacer'));
  }
  const exp=document.createElement('button'); exp.className='btn'; exp.textContent='导出 CSV';
  exp.onclick=()=>exportCsv(cols, filtered, (opts.name||id)+'_'+D.date); tools.appendChild(exp);
  wrap.appendChild(tools);
  const tw=document.createElement('div'); tw.className='tbl-wrap'; wrap.appendChild(tw);
  const pager=document.createElement('div'); pager.className='pager'; wrap.appendChild(pager);
  function render(){
    const q=(opts._q||state.search||'').toLowerCase();
    filtered = rows.filter(r=>!q || cols.some(c=>String(r[c.key]==null?'':r[c.key]).toLowerCase().includes(q))
      || (opts.filters||[]).some(f=>String(r[f.key]==null?'':r[f.key]).toLowerCase().includes(q)));
    (opts.filters||[]).forEach(f=>{
      const v=tools.querySelector(`select[data-filter="${f.key}"]`).value;
      if(v) filtered=filtered.filter(r=>String(r[f.key])===v);
    });
    if(sortKey){
      const c=cols.find(x=>x.key===sortKey)||{};
      filtered.sort((a,b)=>{
        let x=a[sortKey], y=b[sortKey];
        if(c.num){ x=parseFloat(x); y=parseFloat(y); if(isNaN(x))x=-1e18; if(isNaN(y))y=-1e18; return (x-y)*sortDir; }
        return String(x==null?'':x).localeCompare(String(y==null?'':y),'zh-CN')*sortDir;
      });
    }
    const ps=opts.pageSize, total=filtered.length, pages=Math.max(1,Math.ceil(total/ps));
    page=Math.min(page,pages);
    const slice=filtered.slice((page-1)*ps,page*ps);
    tools.querySelector('[data-role="count"]').textContent=`共 ${total} 条 · 第 ${page}/${pages} 页`;
    let h='<table><thead><tr>'+cols.map(c=>`<th class="${c.sort!==false?'sortable':''} ${sortKey===c.key?'sorted':''}" data-k="${esc(c.key)}">${esc(c.title)}${c.sort!==false?`<span class="arrow">${sortKey===c.key?(sortDir===1?'▲':'▼'):'↕'}</span>`:''}</th>`).join('')+'</tr></thead><tbody>';
    if(!slice.length) h+=`<tr><td colspan="${cols.length}"><div class="empty">${esc(opts.empty)}</div></td></tr>`;
    slice.forEach((r,idx)=>{
      h+='<tr'+(opts.click?' class="clickable" data-i="'+((page-1)*ps+idx)+'"':'')+'>'+cols.map(c=>{
        let v = c.render ? c.render(r) : esc(r[c.key]);
        return `<td class="${c.clip?'clip':''} ${c.cls?'num '+cls(r[c.key]):''}">${v}</td>`;
      }).join('')+'</tr>';
    });
    tw.innerHTML=h+'</tbody></table>';
    tw.querySelectorAll('th.sortable').forEach(th=>th.onclick=()=>{
      const k=th.dataset.k; if(sortKey===k) sortDir*=-1; else {sortKey=k;sortDir=-1;} render();
    });
    if(opts.click) tw.querySelectorAll('tr.clickable').forEach(tr=>tr.onclick=()=>opts.click(filtered[+tr.dataset.i]));
    pager.innerHTML=`<button ${page<=1?'disabled':''} data-p="prev">上一页</button><span>每页 ${ps} 条</span><button ${page>=pages?'disabled':''} data-p="next">下一页</button>`;
    pager.querySelector('[data-p="prev"]').onclick=()=>{page--;render()};
    pager.querySelector('[data-p="next"]').onclick=()=>{page++;render()};
    state.exportRows=filtered; state.exportCols=cols; state.exportName=(opts.name||id)+'_'+D.date;
  }
  render(); return {render, getRows:()=>filtered};
}
function exportCsv(cols, rows, name){
  const q=v=>'"'+String(v==null?'':v).replace(/"/g,'""')+'"';
  const csv='\ufeff'+[cols.map(c=>q(c.title)).join(','),...rows.map(r=>cols.map(c=>q(r[c.key])).join(','))].join('\r\n');
  const a=document.createElement('a'); a.href=URL.createObjectURL(new Blob([csv],{type:'text/csv;charset=utf-8'}));
  a.download=name+'.csv'; a.click(); URL.revokeObjectURL(a.href); toast('已导出 '+rows.length+' 条记录');
}
function openDrawer(title, html){ $('#drawerTitle').textContent=title; $('#drawerBody').innerHTML=html; $('#mask').classList.add('show'); $('#drawer').classList.add('show'); }
function closeDrawer(){ $('#mask').classList.remove('show'); $('#drawer').classList.remove('show'); }
$('#mask').onclick=closeDrawer; $('#drawerClose').onclick=closeDrawer;
$('#btnExport').onclick=()=>exportCsv(state.exportCols,state.exportRows,state.exportName);
$('#btnReport').onclick=()=>window.open('__REPORT_LINK__','_blank');
$('#globalSearch').oninput=e=>{state.search=e.target.value.trim(); renderView();};

/* ---------- 1. 总览驾驶舱 ---------- */
function renderOverview(){
  const o=D.overview, p=D.predictions, dv=D.dividends, po=D.policy;
  const el=$('#v-overview');
  const breadth = o.total ? `<div id="chBreadth" style="height:158px"></div>
    <div class="legend"><span><i style="background:var(--up)"></i>上涨 ${num(o.up)}</span><span><i style="background:#cbd5e1"></i>平盘 ${num(o.flat)}</span><span><i style="background:var(--down)"></i>下跌 ${num(o.down)}</span></div>` : '';
  const sectors=(o.sectors||[]).slice().sort((a,b)=>b.pct_chg-a.pct_chg);
  el.innerHTML=`
  <div class="vhead"><div><h2>总览驾驶舱</h2><p>${esc(o.narrative)}</p></div><span class="tag">交易日 ${esc(D.date)}</span></div>
  <div class="kpis">
    <div class="kpi"><div class="t">覆盖标的 <span class="tag gray">沪深A股</span></div><div class="v num">${num(o.total)}</div><div class="m">上涨占比 ${num(o.breadth,1)}% · 中位 ${pct(o.median_pct)}</div></div>
    <div class="kpi r"><div class="t">上涨 / 下跌</div><div class="v num"><span class="up">${num(o.up)}</span> <span style="color:var(--faint);font-size:16px">/</span> <span class="down">${num(o.down)}</span></div><div class="m">平均涨跌幅 <b class="${cls(o.mean_pct)}">${pct(o.mean_pct)}</b></div></div>
    <div class="kpi"><div class="t">合计成交额</div><div class="v num">¥${num(o.amount_yi,1)}<span style="font-size:13px;font-weight:500"> 亿</span></div><div class="m">涨停 ${num(o.limit_up)} · 跌停 ${num(o.limit_down)}</div></div>
    <div class="kpi a"><div class="t">当日除权除息</div><div class="v num">${num(dv.records.length)}<span style="font-size:13px;font-weight:500"> 只</span></div><div class="m">未来30天已公告 ${num(dv.announced.length)} 条</div></div>
    <div class="kpi p"><div class="t">冻结分红预测</div><div class="v num">${num(p.total)}</div><div class="m">回测 ±7天命中率 ${p.backtest&&p.backtest.hit_rate!=null?p.backtest.hit_rate+'%':'—'}</div></div>
  </div>
  <div class="grid3">
    <div class="card"><div class="card-h"><h3>市场宽度与涨跌分布</h3><span class="spacer"></span><span class="hint">全市场 ${num(o.total)} 只</span></div><div class="card-b">${breadth}<div class="note gray" style="margin-top:12px">${esc(o.narrative.split('。').slice(-2).join('。'))}</div></div></div>
    <div class="card"><div class="card-h"><h3>行业板块涨跌 · Top 8</h3><span class="spacer"></span><span class="hint">红涨绿跌</span></div><div class="card-b"><div id="chSectors" style="height:228px"></div></div></div>
    <div class="card"><div class="card-h"><h3>市值分层均涨幅</h3><span class="spacer"></span><span class="hint">四分位</span></div><div class="card-b"><div id="chMv" style="height:228px"></div></div></div>
  </div>
  <div class="grid2">
    <div class="card"><div class="card-h"><h3>今日分红与明日除息</h3><span class="spacer"></span><button class="btn" data-go="dividend">进入分红日历 →</button></div><div class="card-b">
      ${dv.records.map(r=>`<div style="display:flex;gap:9px;align-items:center;padding:6px 0;border-bottom:1px solid var(--line-2)"><code class="mono">${esc(r.code)}</code><b>${esc(r.name)}</b><span class="tag amber">${esc(short(r.cash_text||r.report_period,26))}</span><span class="spacer" style="flex:1"></span><span class="hint">历史 ${r.history_years} 年</span></div>`).join('')||'<div class="empty">当日无除权除息</div>'}
      <div style="margin-top:10px" class="note">未来 30 天已公告除息 <b>${dv.announced.length}</b> 条，下一交易日：${dv.announced.slice(0,3).map(r=>`${esc(r.ex_date)} ${esc(r.code)} ${esc(r.name)}`).join('；')||'暂无'}</div>
    </div></div>
    <div class="card"><div class="card-h"><h3>招投标与中央政策速览</h3><span class="spacer"></span><button class="btn" data-go="policy">查看政策影响 →</button></div><div class="card-b">
      <div class="kv" style="margin-bottom:10px"><div class="box"><div class="k">中标 / 预中标公告</div><div class="v num">${po.bids.length} 条</div></div><div class="box"><div class="k">中央新闻采集</div><div class="v num">${po.news_count} 条</div></div><div class="box"><div class="k">原文命中政策议题</div><div class="v num">${po.policies.length} 项</div></div></div>
      ${po.policies.slice(0,4).map(r=>`<div style="padding:6px 0;border-bottom:1px solid var(--line-2);font-size:12px"><b>${esc(r.policy)}</b> <span class="tag gray">${esc(r.law)}</span><div style="color:var(--muted);font-size:11.5px;margin-top:2px">${esc(r.impact)}</div></div>`).join('')}
    </div></div>
  </div>
  <div class="card"><div class="card-h"><h3>快捷入口</h3></div><div class="card-b"><div class="quick">
    <div class="q" data-go="market"><div class="qt">标的概况与行业榜单 →</div><div class="qd">指数、板块、市值分层、成交额榜 Top20</div></div>
    <div class="q" data-go="top100"><div class="qt">涨幅前 100 与证据核查 →</div><div class="qd">逐股归因、公告原文链接、证据抽屉</div></div>
    <div class="q" data-go="prediction"><div class="qt">预测冻结与正确率核验 →</div><div class="qd">${p.total} 条冻结预测 · 2024/2025 同规则回测</div></div>
    <div class="q" data-go="policy"><div class="qt">招投标结果与政策影响 →</div><div class="qd">中标公告 + 中央新闻对应法规与行业反应</div></div>
  </div></div></div>`;
  el.querySelectorAll('[data-go]').forEach(x=>x.onclick=()=>location.hash=x.dataset.go);
  chart('chBreadth', {
    tooltip:{trigger:'item',formatter:p=>`${p.name}：${num(p.value)} 只（${(p.value/Math.max(1,o.total)*100).toFixed(1)}%）`},
    series:[{type:'pie',radius:['58%','80%'],center:['50%','50%'],avoidLabelOverlap:true,
      itemStyle:{borderColor:'#fff',borderWidth:2},
      label:{show:true,formatter:'{b}\n{d}%',fontSize:10,color:'#66748c'},
      data:[{value:o.up,name:'上涨',itemStyle:{color:UP}},{value:o.flat,name:'平盘',itemStyle:{color:'#cbd5e1'}},{value:o.down,name:'下跌',itemStyle:{color:DOWN}}]}]
  });
  chart('chSectors', {
    tooltip:{trigger:'axis',axisPointer:{type:'shadow'},valueFormatter:v=>pct(v)},
    grid:{left:72,right:52,top:8,bottom:8},
    xAxis:{type:'value',axisLabel:{fontSize:10,color:'#94a3b8'},splitLine:{lineStyle:{color:'#eef2f7'}}},
    yAxis:{type:'category',data:sectors.map(s=>s.sector).reverse(),axisLabel:{fontSize:10.5,color:'#475569'},axisLine:{show:false},axisTick:{show:false}},
    series:[{type:'bar',barWidth:12,data:sectors.map(s=>({value:s.pct_chg,itemStyle:{color:s.pct_chg>=0?UP:DOWN,borderRadius:3}})).reverse(),
      label:{show:true,position:'right',fontSize:10,formatter:p=>pct(p.value),color:'#475569'}}]
  });
  const mvGroups=o.mv_groups||[];
  chart('chMv', {
    tooltip:{trigger:'axis',axisPointer:{type:'shadow'},valueFormatter:v=>pct(v)},
    grid:{left:42,right:20,top:20,bottom:28},
    xAxis:{type:'category',data:mvGroups.map(g=>g.group),axisLabel:{fontSize:10.5,color:'#475569'},axisLine:{lineStyle:{color:'#e4e9f2'}}},
    yAxis:{type:'value',axisLabel:{fontSize:10,color:'#94a3b8',formatter:'{value}%'},splitLine:{lineStyle:{color:'#eef2f7'}}},
    series:[{type:'bar',barWidth:'42%',data:mvGroups.map(g=>({value:g.mean_pct,itemStyle:{color:g.mean_pct>=0?UP:DOWN,borderRadius:[3,3,0,0]}})),
      label:{show:true,position:'top',fontSize:10,formatter:p=>pct(p.value),color:'#475569'}}]
  });
}

/* ---------- 2. 标的概况 ---------- */
function renderMarket(){
  const o=D.overview, el=$('#v-market');
  el.innerHTML=`<div class="vhead"><div><h2>标的概况</h2><p>${esc(o.narrative)}</p></div><span class="tag">${esc(D.date)}</span></div>
  <div class="kpis">
    <div class="kpi"><div class="t">覆盖标的</div><div class="v num">${num(o.total)}</div><div class="m">上涨占比 ${num(o.breadth,1)}%</div></div>
    <div class="kpi r"><div class="t">平均 / 中位涨跌幅</div><div class="v num ${cls(o.mean_pct)}">${pct(o.mean_pct)}</div><div class="m">中位数 ${pct(o.median_pct)}</div></div>
    <div class="kpi"><div class="t">合计成交额</div><div class="v num">¥${num(o.amount_yi,1)} 亿</div><div class="m">沪深A股合计</div></div>
    <div class="kpi r"><div class="t">涨停 / 跌停</div><div class="v num"><span class="up">${num(o.limit_up)}</span> / <span class="down">${num(o.limit_down)}</span></div><div class="m">主板±10% 创科±20% ST±5%</div></div>
  </div><div id="mkIdx"></div><div id="mkSec"></div><div id="mkTurn"></div>`;
  makeTable($('#mkIdx'), [
    {key:'code',title:'指数代码'},{key:'name',title:'指数名称'},
    {key:'price',title:'最新点位',num:true,render:r=>num(r.price,2)},
    {key:'pct_chg',title:'涨跌幅',num:true,cls:true,render:r=>`<b class="${cls(r.pct_chg)}">${pct(r.pct_chg)}</b>`},
    {key:'amount',title:'成交额',num:true,render:r=>r.amount==null?'-':num(+r.amount/1e8,1)+' 亿'},
  ], o.indices||[], {name:'指数快照', pageSize:20, empty:'指数数据暂缺'});
  makeTable($('#mkSec'), [
    {key:'sector',title:'行业板块'},
    {key:'pct_chg',title:'涨跌幅',num:true,cls:true,render:r=>`<b class="${cls(r.pct_chg)}">${pct(r.pct_chg)}</b>`},
    ...Object.keys((o.sectors||[])[0]||{}).filter(k=>!['sector','pct_chg'].includes(k)&&/涨|家|额|领/.test(k)).map(k=>({key:k,title:k}))
  ], o.sectors||[], {name:'行业板块', pageSize:20, sortKey:'pct_chg', sortDir:-1});
  makeTable($('#mkTurn'), [
    {key:'code',title:'代码',render:r=>`<code class="mono">${esc(r.code)}</code>`},
    {key:'name',title:'名称'},
    {key:'industry',title:'行业'},
    {key:'price',title:'现价',num:true,render:r=>num(r.price,2)},
    {key:'pct_chg',title:'涨跌幅',num:true,cls:true,render:r=>`<b class="${cls(r.pct_chg)}">${pct(r.pct_chg)}</b>`},
    {key:'amount',title:'成交额',num:true,render:r=>num(+r.amount/1e8,2)+' 亿'},
    {key:'turnover',title:'换手率',num:true,render:r=>r.turnover==null?'-':num(r.turnover,2)+'%'},
    {key:'total_mv',title:'总市值',num:true,render:r=>r.total_mv==null?'-':num(+r.total_mv/1e8,1)+' 亿'},
  ], o.turnover_leaders||[], {name:'成交额榜Top20', pageSize:20, sortKey:'amount', sortDir:-1});
}

/* ---------- 3. 分红日历 ---------- */
function renderDividend(){
  const dv=D.dividends, el=$('#v-dividend');
  el.innerHTML=`<div class="vhead"><div><h2>分红日历与历年对应</h2><p>${esc(dv.narrative)}</p></div><span class="tag amber">当日 ${dv.records.length} 只除息</span></div>
  <div class="subtabs" id="divTabs">
    <button class="subtab active" data-t="today">当日除息与历年对应</button>
    <button class="subtab" data-t="ann">未来 30 天已公告</button>
    <button class="subtab" data-t="pred">预测除息时间表</button>
    <button class="subtab" data-t="period">历史报告期对应关系</button>
  </div>
  <div id="divPane"></div>`;
  const panes = {
    today(){
      const p=$('#divPane'); p.innerHTML='<div id="dvToday"></div><div id="dvMap"></div>';
      makeTable($('#dvToday'), [
        {key:'code',title:'代码',render:r=>`<code class="mono">${esc(r.code)}</code>`},
        {key:'name',title:'名称'},
        {key:'report_period',title:'报告期'},
        {key:'cash_text',title:'分红/送转方案'},
        {key:'ann_date',title:'预案公告日'},
        {key:'history_years',title:'历史分红年数',num:true},
        {key:'last_year_ex_date',title:'上次除息日'},
        {key:'median_ann_to_ex_days',title:'公告→除息中位(天)',num:true},
        {key:'source',title:'来源'},
      ], dv.records||[], {name:'当日除息', pageSize:25, click:r=>{
        openDrawer(`${r.code} ${r.name} · 历年分红对应`,
          `<div class="kv"><div class="box"><div class="k">当日方案</div><div class="v" style="font-size:13px">${esc(r.cash_text||'-')}</div></div><div class="box"><div class="k">报告期</div><div class="v" style="font-size:13px">${esc(r.report_period||'-')}</div></div><div class="box"><div class="k">历史覆盖</div><div class="v">${r.history_years||0} 年</div></div></div>
           <h4 style="margin:16px 0 8px">历年除权除息记录</h4>`+
          ((r.history||[]).length ? (r.history||[]).map(h=>`<div class="ev"><b>${esc(h.ex_date||'-')}</b> · ${esc(h.report_period||'-')} · ${esc(h.cash_text||'-')}<div class="src">来源：${esc(h.source||'-')}</div></div>`).join('') : '<div class="empty">暂无历史对应记录</div>'));
      }});
      makeTable($('#dvMap'), [
        {key:'period_type',title:'分红类型'},{key:'count',title:'历史样本数',num:true},
        {key:'top_months',title:'集中除息月份'},{key:'median_lag_days',title:'公告→除息中位(天)',num:true}
      ], dv.period_map||[], {name:'报告期对应总览', pageSize:20, sortKey:'count', sortDir:-1});
    },
    ann(){
      $('#divPane').innerHTML='<div class="note" style="margin-bottom:12px">以交易所/上市公司已公告的除权除息日为准；A股除权除息在除息日开盘前生效，现金到账时点以公告为准。</div><div id="dvAnn"></div>';
      makeTable($('#dvAnn'), [
        {key:'ex_date',title:'除息日'},
        {key:'countdown',title:'倒计时(天)',num:true,render:r=>r.countdown===0?'<span class="tag red">今日</span>':num(r.countdown)},
        {key:'code',title:'代码',render:r=>`<code class="mono">${esc(r.code)}</code>`},
        {key:'name',title:'名称'},
        {key:'cash_text',title:'分红/送转方案'},
        {key:'report_period',title:'报告期'},
        {key:'ann_date',title:'公告日'},
        {key:'source',title:'来源'},
      ], dv.announced||[], {name:'未来30天已公告除息', pageSize:50, sortKey:'ex_date', sortDir:1});
    },
    pred(){
      $('#divPane').innerHTML='<div id="dvPredTable"></div>';
      makeTable($('#dvPredTable'), [
        {key:'predicted_ex_date',title:'预测除息日'},
        {key:'code',title:'代码',render:r=>`<code class="mono">${esc(r.code)}</code>`},
        {key:'name',title:'名称'},
        {key:'confidence',title:'置信度',render:r=>`<span class="tag ${r.confidence==='高'?'green':(r.confidence==='中'?'amber':'gray')}">${esc(r.confidence)}</span>`},
        {key:'hist_std_days',title:'历史标准差(天)',num:true},
        {key:'history_dates',title:'历史除息日',render:r=>`<span title="${esc(r.history_dates)}">${esc(short(r.history_dates,48))}</span>`},
        {key:'status',title:'状态',render:r=>`<span class="tag ${r.status==='pending'?'gray':'green'}">${esc(r.status)}</span>`},
        {key:'basis',title:'预测依据',clip:true},
      ], D.predictions.rows||[], {name:'预测除息时间表', pageSize:50, sortKey:'predicted_ex_date', sortDir:1,
        filters:[{key:'confidence',label:'置信度',options:['高','中','低']},{key:'status',label:'状态',options:['pending','hit','normal','miss','resolved']}]});
    },
    period(){
      const m=dv.monthly||[];
      $('#divPane').innerHTML=`<div class="card"><div class="card-h"><h3>近 3 年 A 股除权除息月度分布</h3><span class="spacer"></span><span class="hint">总数 ${num(m.reduce((s,x)=>s+x.cnt,0))} 条</span></div><div class="card-b">
        <div id="chMonthly" style="height:220px"></div>
      </div></div><div id="dvPm"></div>`;
      chart('chMonthly', {
        tooltip:{trigger:'axis',axisPointer:{type:'shadow'},valueFormatter:v=>num(v)+' 条'},
        grid:{left:46,right:16,top:16,bottom:36},
        xAxis:{type:'category',data:m.map(x=>x.ym),axisLabel:{fontSize:10,color:'#94a3b8',rotate:45},axisLine:{lineStyle:{color:'#e4e9f2'}}},
        yAxis:{type:'value',axisLabel:{fontSize:10,color:'#94a3b8'},splitLine:{lineStyle:{color:'#eef2f7'}}},
        series:[{type:'bar',barMaxWidth:26,data:m.map(x=>x.cnt),itemStyle:{color:BLUE,borderRadius:[3,3,0,0]}}]
      });
      makeTable($('#dvPm'), [
        {key:'period_type',title:'分红类型'},{key:'count',title:'历史样本数',num:true},
        {key:'top_months',title:'集中除息月份'},{key:'median_lag_days',title:'公告→除息中位(天)',num:true}
      ], dv.period_map||[], {name:'报告期对应关系', pageSize:20});
    }
  };
  let cur='today';
  const setTab=t=>{cur=t;$('#divTabs').querySelectorAll('.subtab').forEach(b=>b.classList.toggle('active',b.dataset.t===t));panes[t]();};
  $('#divTabs').querySelectorAll('.subtab').forEach(b=>b.onclick=()=>setTab(b.dataset.t));
  setTab('today');
}

/* ---------- 4. 预测核验 ---------- */
function renderPrediction(){
  const p=D.predictions, bt=p.backtest||{}, el=$('#v-prediction');
  el.innerHTML=`<div class="vhead"><div><h2>分红预测与正确率核验</h2><p>${esc(p.narrative)}</p></div><span class="tag purple">首次冻结 · 不回改</span></div>
  <div class="kpis">
    <div class="kpi p"><div class="t">累计冻结预测</div><div class="v num">${num(p.total)}</div><div class="m">本次新增 ${num(p.new_count)} 条</div></div>
    <div class="kpi"><div class="t">待核验 / 已到期</div><div class="v num">${num(p.pending)} / ${num(p.resolved)}</div><div class="m">每日按真实除息记录核验</div></div>
    <div class="kpi a"><div class="t">回测 ±7天命中率</div><div class="v num">${bt.hit_rate!=null?bt.hit_rate+'%':'—'}</div><div class="m">2024/2025 同规则 ${num(bt.total)} 样本</div></div>
    <div class="kpi g"><div class="t">回测 ±3天正常率</div><div class="v num">${bt.normal_rate!=null?bt.normal_rate+'%':'—'}</div><div class="m">命中样本平均偏差 ${bt.mae_days!=null?bt.mae_days+' 天':'—'}</div></div>
  </div>
  <div class="grid2">
    <div class="card"><div class="card-h"><h3>同规则历史回测（无未来函数）</h3></div><div class="card-b"><div class="note gray">按「最近除息日月日顺延 + 工作日顺延」预测下一除息日，仅用预测时点之前的历史记录；±7天记为命中，±3天记为正常。未内置法定节假日日历，假期前后可能产生 1~3 天偏差，核验时如实记录。</div>
      <div id="chBacktest" style="height:170px;margin-top:6px"></div><div id="btTbl" style="margin-top:10px"></div></div></div>
    <div class="card"><div class="card-h"><h3>核验判定口径</h3></div><div class="card-b">
      <div class="ev"><b>正常</b>：实际除息日与预测日偏差 ≤ ±3 天</div>
      <div class="ev"><b>命中</b>：偏差 ≤ ±7 天（计为命中率分子）</div>
      <div class="ev"><b>偏差/未发生</b>：偏差 &gt; 7 天，或核验窗口内未除息，如实记录不回改</div>
      <div class="note" style="margin-top:10px">线上预测首次生成即写入冻结表，之后每个交易日只做核验与统计，不重新训练、不改历史预测，保证正确率可审计。</div>
    </div></div>
  </div>
  <div id="predTbl"></div>`;
  makeTable($('#btTbl'), [
    {key:'year',title:'年份'},{key:'candidates',title:'样本数',num:true},
    {key:'hit',title:'命中(±7天)',num:true},{key:'hit_rate',title:'命中率',num:true,render:r=>r.hit_rate!=null?r.hit_rate+'%':'-'},
    {key:'normal_rate',title:'正常率(±3天)',num:true,render:r=>r.normal_rate!=null?r.normal_rate+'%':'-'}
  ], bt.years||[], {name:'回测分年', pageSize:10, search:false});
  const by=(bt.years||[]);
  chart('chBacktest', {
    tooltip:{trigger:'axis',axisPointer:{type:'shadow'},valueFormatter:v=>v+'%'},
    legend:{data:['±7天命中率','±3天正常率'],top:0,textStyle:{fontSize:10.5,color:'#66748c'}},
    grid:{left:40,right:14,top:32,bottom:24},
    xAxis:{type:'category',data:by.map(x=>x.year+'年'),axisLabel:{fontSize:10.5,color:'#475569'}},
    yAxis:{type:'value',max:100,axisLabel:{fontSize:10,color:'#94a3b8',formatter:'{value}%'},splitLine:{lineStyle:{color:'#eef2f7'}}},
    series:[
      {name:'±7天命中率',type:'bar',barMaxWidth:34,data:by.map(x=>x.hit_rate),itemStyle:{color:BLUE,borderRadius:[3,3,0,0]},label:{show:true,position:'top',fontSize:10,formatter:p=>p.value==null?'-':p.value+'%'}},
      {name:'±3天正常率',type:'bar',barMaxWidth:34,data:by.map(x=>x.normal_rate),itemStyle:{color:'#d97706',borderRadius:[3,3,0,0]},label:{show:true,position:'top',fontSize:10,formatter:p=>p.value==null?'-':p.value+'%'}}
    ]
  });
  makeTable($('#predTbl'), [
    {key:'predicted_ex_date',title:'预测除息日'},
    {key:'code',title:'代码',render:r=>`<code class="mono">${esc(r.code)}</code>`},
    {key:'name',title:'名称'},
    {key:'confidence',title:'置信度',render:r=>`<span class="tag ${r.confidence==='高'?'green':(r.confidence==='中'?'amber':'gray')}">${esc(r.confidence)}</span>`},
    {key:'hist_std_days',title:'标准差(天)',num:true},
    {key:'status',title:'状态',render:r=>`<span class="tag ${r.status==='pending'?'gray':'green'}">${esc(r.status)}</span>`},
    {key:'actual_ex_date',title:'实际除息日'},
    {key:'delta_days',title:'偏差(天)',num:true,cls:true},
    {key:'result',title:'判定'},
    {key:'basis',title:'预测依据',clip:true},
  ], p.rows||[], {name:'预测冻结清单', pageSize:50, sortKey:'predicted_ex_date', sortDir:1,
    filters:[{key:'confidence',label:'置信度',options:['高','中','低']},{key:'status',label:'状态',options:['pending','hit','normal','miss']}],
    click:r=>openDrawer(`${r.code} ${r.name} · 预测依据`,
      `<div class="kv"><div class="box"><div class="k">预测除息日</div><div class="v">${esc(r.predicted_ex_date)}</div></div><div class="box"><div class="k">置信度</div><div class="v">${esc(r.confidence)}</div></div><div class="box"><div class="k">历史标准差</div><div class="v">${esc(r.hist_std_days)} 天</div></div><div class="box"><div class="k">冻结日期</div><div class="v" style="font-size:13px">${esc(r.created_date)}</div></div></div>
       <h4 style="margin:14px 0 6px">预测依据</h4><div class="note">${esc(r.basis)}</div>
       <h4 style="margin:14px 0 6px">历史除息日</h4><div class="ev">${esc(r.history_dates)}</div>
       <h4 style="margin:14px 0 6px">核验结果</h4><div class="ev">状态：${esc(r.status)}｜实际：${esc(r.actual_ex_date||'待到期')}｜偏差：${esc(r.delta_days==null?'-':r.delta_days+' 天')}｜判定：${esc(r.result||'-')}</div>`)});
}

/* ---------- 5. 涨幅前 100 ---------- */
function renderTop100(){
  const t=D.top, el=$('#v-top100');
  const cats=[...new Set((t.rows||[]).map(r=>r.reason_cat))];
  const known=(t.rows||[]).filter(r=>r.reason_cat!=='未识别明确催化（量价/市场情绪）').length;
  el.innerHTML=`<div class="vhead"><div><h2>当日涨幅前 100 名与上涨归因</h2><p>${esc(t.narrative)}</p></div><span class="tag red">可追溯硬证据 ${known}/100</span></div>
  <div id="topTbl"></div>`;
  makeTable($('#topTbl'), [
    {key:'rank',title:'排名',num:true},
    {key:'code',title:'代码',render:r=>`<code class="mono">${esc(r.code)}</code>`},
    {key:'name',title:'名称'},
    {key:'industry',title:'行业'},
    {key:'pct_chg',title:'涨跌幅',num:true,cls:true,render:r=>`<b class="${cls(r.pct_chg)}">${pct(r.pct_chg)}</b>`},
    {key:'price',title:'现价',num:true,render:r=>num(r.price,2)},
    {key:'amount',title:'成交额',num:true,render:r=>num(+r.amount/1e8,2)+' 亿'},
    {key:'reason_cat',title:'归因分类',render:r=>`<span class="tag ${r.confidence==='高'?'red':(r.confidence==='中'?'amber':'gray')}">${esc(short(r.reason_cat,14))}</span>`},
    {key:'confidence',title:'置信度'},
    {key:'reason',title:'证据摘要',clip:true},
  ], t.rows||[], {name:'涨幅前100', pageSize:50, sortKey:'rank', sortDir:1,
    filters:[{key:'reason_cat',label:'归因分类',options:cats},{key:'confidence',label:'置信度',options:['高','中','低']}],
    click:r=>{
      const evs=String(r.evidence||'').split(' | ').filter(Boolean);
      openDrawer(`#${r.rank} ${r.code} ${r.name} · 归因证据`,
        `<div class="kv" style="margin-bottom:14px"><div class="box"><div class="k">涨跌幅</div><div class="v num ${cls(r.pct_chg)}">${pct(r.pct_chg)}</div></div><div class="box"><div class="k">成交额</div><div class="v num">¥${num(+r.amount/1e8,2)} 亿</div></div><div class="box"><div class="k">归因分类</div><div class="v" style="font-size:13px">${esc(r.reason_cat)}</div></div><div class="box"><div class="k">置信度</div><div class="v">${esc(r.confidence)}</div></div></div>
         <h4 style="margin:0 0 8px">逐条可追溯证据（${evs.length} 条）</h4>`+
        evs.map((e,i)=>`<div class="ev"><b>${i+1}.</b> ${esc(e)}</div>`).join('')+
        `<div class="note gray" style="margin-top:12px">来源：${esc(r.source)}｜口径：仅汇总公开数据，不臆造上涨原因。</div>`);
    }});
}

/* ---------- 6. 招投标与政策 ---------- */
function renderPolicy(){
  const po=D.policy, el=$('#v-policy');
  el.innerHTML=`<div class="vhead"><div><h2>招投标结果与中央新闻政策法规影响</h2><p>${esc(po.narrative)}</p></div><span class="tag">${po.bids.length} 条中标 · ${po.policies.length} 项政策</span></div>
  <div class="card"><div class="card-h"><h3>5.1 当日招投标结果（中标 / 预中标）</h3><span class="spacer"></span><span class="hint">金额未披露的以公告正文为准</span></div><div id="bidTbl"></div></div>
  <div class="card"><div class="card-h"><h3>5.2 中央新闻 → 对应政策/法规 → 行业与个股影响</h3><span class="spacer"></span><span class="hint">央视《新闻联播》${po.cctv_count} 条 · 政策快讯 ${po.news_count} 条</span></div>
    <div class="tools"><input id="polSearch" placeholder="搜索政策 / 法规 / 行业…" style="width:220px"><span class="spacer"></span><span class="count" id="polCount"></span></div>
    <div class="card-b" id="polCards"></div></div>`;
  makeTable($('#bidTbl'), [
    {key:'code',title:'代码',render:r=>`<code class="mono">${esc(r.code)}</code>`},
    {key:'name',title:'名称'},
    {key:'bid_type',title:'类型',render:r=>`<span class="tag ${String(r.bid_type).includes('预')?'amber':'green'}">${esc(r.bid_type)}</span>`},
    {key:'title',title:'公告标题',clip:true},
    {key:'amount_text',title:'金额口径'},
    {key:'industry',title:'行业'},
    {key:'pct_chg',title:'当日涨幅',num:true,cls:true,render:r=>`<b class="${cls(r.pct_chg)}">${pct(r.pct_chg)}</b>`},
    {key:'url',title:'原文',render:r=>r.url?`<a href="${esc(r.url)}" target="_blank" rel="noopener">公告链接 ↗</a>`:'-'},
  ], po.bids||[], {name:'招投标结果', pageSize:25, sortKey:'code', sortDir:1});
  const drawPol=()=>{
    const q=($('#polSearch').value||'').trim().toLowerCase();
    const rows=(po.policies||[]).filter(r=>!q||JSON.stringify(r).toLowerCase().includes(q));
    $('#polCount').textContent=`命中 ${rows.length} / ${(po.policies||[]).length} 项`;
    $('#polCards').innerHTML=rows.map(r=>`<div class="pol-card">
      <div class="pol-head"><h4>${esc(r.policy)}</h4><span class="tag purple">${esc(r.law)}</span><span class="tag gray">${esc(r.authority)}</span><span class="tag ${r.direction&&r.direction.includes('结构性')?'amber':'gray'}">${esc(r.direction)}</span><span class="spacer" style="flex:1"></span><span class="hint">${esc(r.source)}</span></div>
      <div style="font-size:12px"><b>影响逻辑：</b>${esc(r.impact)}</div>
      <div class="pol-grid">
        <div><span class="k">对应行业</span>${esc(r.industries)}</div>
        <div><span class="k">板块反应</span>${esc(r.sector_reaction)}</div>
        <div style="grid-column:1/-1"><span class="k">涨幅前100个股响应</span>${esc(r.stock_reaction)}</div>
      </div>
      <div class="excerpt"><b>中央新闻原文摘录：</b>${esc(short(r.excerpt,320))}</div>
    </div>`).join('')||'<div class="empty">未命中政策议题</div>';
  };
  $('#polSearch').oninput=drawPol; drawPol();
}

/* ---------- 7. 10万模拟盘 ---------- */
function renderPaper(){
  const P = D.paper || {};
  const daily = P.daily || [];
  const hs = P.holdings || [];
  const el = $('#v-paper');
  if(!daily.length){
    el.innerHTML = '<div class="vhead"><div><h2>10 万模拟盘</h2><p>暂无模拟盘数据</p></div></div>';
    return;
  }
  const last = daily[daily.length-1];
  const posRows = hs.map(h=>{
    const pnl = +h.pnl||0;
    return `<tr><td><code class="mono">${esc(h.code)}</code> <b>${esc(h.name)}</b></td><td><span class="tag ${h.group==='A'?'red':(h.group==='B'?'amber':'purple')}">${esc(h.group)}组</span></td><td class="num">${num(h.shares,0)}</td><td class="num">${num(h.cost_price,2)}</td><td class="num">${num(h.price,2)}</td><td class="num">${num(h.market_value,0)}</td><td class="num ${cls(pnl)}">${pnl>=0?'+':''}${num(pnl,0)}</td><td class="num ${cls(h.pnl_pct)}">${pct(h.pnl_pct)}</td></tr>`;
  }).join('');
  el.innerHTML=`
  <div class="vhead"><div><h2>10 万模拟盘</h2><p>${esc(P.strategy||'知识库高置信信号等权组合')} · 建仓日 ${esc(P.init_date||'')}</p></div><span class="tag">最新 ${esc(last.trade_date||'')}</span></div>
  <div class="kpis">
    <div class="kpi"><div class="t">总资产</div><div class="v num">¥${num(last.total_asset,2)}</div><div class="m">本金 ¥${num(P.capital||100000,0)}</div></div>
    <div class="kpi r"><div class="t">累计盈亏</div><div class="v num ${cls(last.cum_pnl)}">${(+last.cum_pnl>=0?'+':'')}¥${num(last.cum_pnl,2)}</div><div class="m">累计 ${pct(last.cum_pct)}</div></div>
    <div class="kpi"><div class="t">当日盈亏</div><div class="v num ${cls(last.daily_pnl)}">${(+last.daily_pnl>=0?'+':'')}¥${num(last.daily_pnl,2)}</div><div class="m">当日 ${pct(last.daily_pct)} · 基准 ${pct(last.benchmark_pct)}</div></div>
    <div class="kpi a"><div class="t">超额收益</div><div class="v num ${cls(last.excess_pct)}">${pct(last.excess_pct)}</div><div class="m">相对沪深A股等权</div></div>
    <div class="kpi p"><div class="t">最大回撤</div><div class="v num">${num(last.max_drawdown_pct,2)}%</div><div class="m">现金 ${num(last.cash,2)} · 交易日 ${daily.length} 天</div></div>
  </div>
  <div class="card"><div class="card-h"><h3>净值走势</h3><span class="spacer"></span><span class="hint">总资产 vs 沪深A股等权基准（起点 100）</span></div><div class="card-b"><div id="chPaper" style="height:240px"></div></div></div>
  <div class="card" style="margin-top:12px"><div class="card-h"><h3>当日持仓（${esc(last.trade_date||'')}）</h3><span class="spacer"></span><span class="hint">信号组：A 涨停/连板 · B 事件/中标 · C 政策映射</span></div>
    <div class="tbl-wrap"><table><thead><tr><th>股票</th><th>信号组</th><th class="num">股数</th><th class="num">成本</th><th class="num">现价</th><th class="num">市值</th><th class="num">浮动盈亏</th><th class="num">盈亏%</th></tr></thead><tbody>${posRows||'<tr><td colspan="8"><div class="empty">当前空仓</div></td></tr>'}</tbody></table></div>
  </div>
  <div class="card" style="margin-top:12px"><div class="card-h"><h3>每日核算</h3></div>
    <div class="tbl-wrap"><table><thead><tr><th>日期</th><th class="num">总资产</th><th class="num">当日盈亏</th><th class="num">当日%</th><th class="num">累计%</th><th class="num">基准%</th><th class="num">超额%</th><th class="num">最大回撤%</th></tr></thead><tbody>
    ${daily.slice().reverse().map(r=>`<tr><td>${esc(r.trade_date)}</td><td class="num">${num(r.total_asset,2)}</td><td class="num ${cls(r.daily_pnl)}">${(+r.daily_pnl>=0?'+':'')}${num(r.daily_pnl,2)}</td><td class="num ${cls(r.daily_pct)}">${pct(r.daily_pct)}</td><td class="num ${cls(r.cum_pct)}">${pct(r.cum_pct)}</td><td class="num">${pct(r.benchmark_pct)}</td><td class="num ${cls(r.excess_pct)}">${pct(r.excess_pct)}</td><td class="num">${num(r.max_drawdown_pct,2)}</td></tr>`).join('')}
    </tbody></table></div>
  </div>
  <div class="note gray" style="margin-top:12px">模拟盘按知识库信号建仓，以当日收盘价模拟成交（涨停收盘价买入存在实盘买不到的风险），佣金万2.5（最低5元）+ 过户费0.001% + 卖出印花税0.05%；T+1、100 股整数倍。规则不回改、不人工择优替换。仅为模拟与复盘，不构成投资建议。</div>`;
  const labels = daily.map(r=>r.trade_date);
  let b = 100; const bench = [];
  daily.forEach(r=>{ b = b * (1 + (+r.benchmark_pct||0)/100); bench.push(+b.toFixed(2)); });
  chart('chPaper', {
    tooltip:{trigger:'axis'},
    legend:{top:0,textStyle:{fontSize:11,color:'#66748c'}},
    grid:{left:52,right:20,top:30,bottom:26},
    xAxis:{type:'category',data:labels,axisLabel:{fontSize:10.5,color:'#475569'},axisLine:{lineStyle:{color:'#e4e9f2'}}},
    yAxis:{type:'value',scale:true,axisLabel:{fontSize:10,color:'#94a3b8'},splitLine:{lineStyle:{color:'#eef2f7'}}},
    series:[
      {name:'总资产',type:'line',smooth:true,symbolSize:6,data:daily.map(r=>+r.total_asset),lineStyle:{width:2.5,color:BLUE},itemStyle:{color:BLUE},label:{show:true,fontSize:10,formatter:p=>num(p.value,0),color:'#2563eb'}},
      {name:'沪深A股等权(起点100)',type:'line',smooth:true,symbolSize:4,data:bench,lineStyle:{width:2,type:'dashed',color:'#94a3b8'},itemStyle:{color:'#94a3b8'}}
    ]
  });
}

/* ---------- 8. 明日10只（模拟参考） ---------- */
function renderPicks(){
  const rows = D.picks || [];
  const el = $('#v-picks');
  const hd = `<div class="vhead"><div><h2>明日 10 只 · 模拟参考</h2><p>候选 = 当日中标/预中标公告 + 政策映射个股；已剔除涨停/接近涨停与当日下跌；打分取前 10，不做人工挑选；价位为机械回踩区间，非涨跌预测</p></div><span class="tag">${esc(D.date)}</span></div>`;
  if(!rows.length){ el.innerHTML = hd + '<div class="card"><div class="empty">今日无符合条件的候选</div></div>'; return; }
  el.innerHTML = hd + `
  <div class="note">评分 = 中标/预中标 +3（其中「中标」类 +0.5）、政策映射 +2、温和上涨（0~5%）+1（满分 4.5）；已剔除：涨停/接近涨停（主板≥9.8%、创业/科创≥19.8%、北交所≥29.8%）、当日下跌、ST/退市、N/C 新股、100 股成本超 1.2 万。<b>买入参考</b>为次日回踩区间（收盘 ×0.97~1.00，高开超 1% 不追），<b>止损</b> ×0.93，<b>目标</b> ×1.06，均为机械价位，<b>不构成任何投资建议</b>。</div>
  <div class="card" style="margin-top:12px"><div class="card-h"><h3>候选清单（按评分排序，取前 10）</h3><span class="spacer"></span><span class="hint">红涨绿跌</span></div>
  <div class="tbl-wrap"><table><thead><tr><th>#</th><th>股票</th><th class="num">收盘</th><th class="num">当日涨幅</th><th>打分</th><th>信号标签</th><th>归因</th><th class="num">买入参考（回踩）</th><th class="num">止损</th><th class="num">目标</th></tr></thead><tbody>
  ${rows.map((r,i)=>`<tr><td>${i+1}</td><td><code class="mono">${esc(r.code)}</code> <b>${esc(r.name)}</b></td><td class="num">${num(r.price,2)}</td><td class="num ${cls(r.pct_chg)}">${pct(r.pct_chg)}</td><td><b>${num(r.score,1)}</b></td><td>${(r.tags||[]).map(t=>`<span class="tag ${t.includes('中标')?'green':(t.includes('政策')?'purple':(t.includes('事件')?'amber':'gray'))}">${esc(t)}</span>`).join(' ')||'<span class="tag gray">量价</span>'}</td><td class="clip" title="${esc(r.reason||'')}">${esc(r.reason||r.reason_cat||'-')}</td><td class="num">${num(r.buy_low,2)}~${num(r.buy_high,2)}</td><td class="num">${num(r.stop,2)}</td><td class="num">${num(r.target,2)}</td></tr>`).join('')}
  </tbody></table></div></div>`;
}

function renderView(){
  const v=location.hash.replace('#','')||'overview';
  state.view=TITLES[v]?v:'overview';
  document.querySelectorAll('.view').forEach(x=>x.classList.toggle('active',x.id==='v-'+state.view));
  document.querySelectorAll('#nav a[data-view]').forEach(a=>a.classList.toggle('active',a.dataset.view===state.view));
  $('#crumbTitle').textContent=TITLES[state.view];
  ({overview:renderOverview,market:renderMarket,dividend:renderDividend,
    prediction:renderPrediction,top100:renderTop100,policy:renderPolicy,paper:renderPaper,picks:renderPicks})[state.view]();
  setTimeout(()=>Object.values(CHART).forEach(c=>c.resize()),80);
}
window.addEventListener('hashchange',()=>{state.search='';$('#globalSearch').value='';renderView()});
$('#sideDate').textContent=D.date;
$('#sideGen').textContent='生成：'+D.generated_at;
$('#badgeDiv').textContent=D.dividends.records.length;
$('#badgePred').textContent=D.predictions.total;
$('#badgePol').textContent=D.policy.policies.length;
$('#btnReport').onclick=()=>window.open('__REPORT_LINK__','_blank');
renderView();
</script>
</body>
</html>
"""


def build_workbench(con, date_str: str, ov: dict, div: dict, pred: dict,
                    top: dict, extra: dict, sources: list[str]) -> Path:
    """生成单文件交互工作台 HTML，并返回路径。"""
    payload = collect_payload(con, date_str, ov, div, pred, top, extra, sources)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    ensure_echarts_vendor()
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html_text = (TEMPLATE
                 .replace("__DATA__", data_json)
                 .replace("__REPORT_LINK__", f"{date_str}.html")
                 .replace("__INDEX_LINK__", "history.html"))
    WORKBENCH_PATH.write_text(html_text, encoding="utf-8")
    return WORKBENCH_PATH
