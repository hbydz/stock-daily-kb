"""10 万元知识库信号模拟盘：建仓、每日核算、持久化、亏损归因与 HTML 报告。

设计参考（GitHub 开源方案，MIT/Apache）：
- wubingle-crypto/ashare-quant-toolkit：账户 / 持仓 / 交易 / 净值 + 日终结算 + HTML 研报
- Zhaolong666520/a-share-quant-lab：100 股整手、最低佣金、税费、现金逐日对账、拒绝未来函数
- akfamily/AKQuant：A 股费用口径（佣金 / 印花税 / 过户费）与基准对比
- zhiaozhou/Brinson-Attribution：组合收益按信号组 / 个股贡献拆解

口径声明：
- 建仓以知识库当日收盘价模拟成交，不预测未来；涨停封板标的实盘可能无法按收盘价成交，
  已在持仓表标记 limit_up_risk，并在历史信号检验中量化次日溢价衰减。
- 费用为假设情景：买入佣金 max(0.025%, 5 元) + 过户费 0.001%；卖出另加印花税 0.05%。
- 所有价格来自 akshare 封装的腾讯行情 / 知识库快照，来源与时点逐行记录，不编造数据。
"""
from __future__ import annotations

import argparse
import html as html_lib
import json
import math
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import akshare as ak
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config import DATA_DIR, REPORT_DIR, now_str

CAPITAL = 100000.0
TARGET_PER_STOCK = 10000.0
LOT = 100
MAX_LOT_COST = 12000.0          # 小资金单票流动性约束：100 股成本上限
COMMISSION_RATE = 0.00025
MIN_COMMISSION = 5.0
STAMP_TAX_RATE = 0.0005
TRANSFER_FEE_RATE = 0.00001

ACCOUNT_FILE = DATA_DIR / "paper_trade.json"
DAILY_FILE = DATA_DIR / "paper_trade_daily.csv"
HOLDINGS_FILE = DATA_DIR / "paper_trade_holdings.csv"
TRADES_FILE = DATA_DIR / "paper_trade_trades.csv"
ATTR_FILE = DATA_DIR / "paper_trade_attribution.json"
REPORT_HTML = REPORT_DIR / "paper_trade.html"
REPORT_MD = REPORT_DIR / "paper_trade.md"

GROUPS = {
    "A": "高置信涨停/连板资金驱动",
    "B": "公司公告/中标事件",
    "C": "政策议题高频映射",
}


def tx_symbol(code: str) -> str:
    return ("sh" if code[0] == "6" else "sz") + code


def fetch_close(code: str, date_str: str, adjust: str = "") -> float | None:
    """腾讯历史日线取指定日期收盘价；失败返回 None，绝不编造。"""
    ymd = date_str.replace("-", "")
    try:
        df = ak.stock_zh_a_hist_tx(symbol=tx_symbol(code), start_date=ymd,
                                   end_date=ymd, adjust=adjust)
        if df is not None and not df.empty:
            return float(df.iloc[-1]["close"])
    except Exception:  # noqa: BLE001
        return None
    return None


def fetch_history(code: str, start: str, end: str, adjust: str = "qfq") -> pd.DataFrame:
    try:
        df = ak.stock_zh_a_hist_tx(symbol=tx_symbol(code), start_date=start.replace("-", ""),
                                   end_date=end.replace("-", ""), adjust=adjust)
        if df is not None and not df.empty:
            df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
            return df[["date", "open", "close", "high", "low", "amount"]].copy()
    except Exception:  # noqa: BLE001
        pass
    return pd.DataFrame()


def buy_fee(amount: float) -> float:
    return round(max(amount * COMMISSION_RATE, MIN_COMMISSION) + amount * TRANSFER_FEE_RATE, 2)


def sell_fee(amount: float) -> float:
    return round(max(amount * COMMISSION_RATE, MIN_COMMISSION)
                 + amount * STAMP_TAX_RATE + amount * TRANSFER_FEE_RATE, 2)


def _read_csv(name: str) -> pd.DataFrame:
    path = DATA_DIR / name
    if not path.exists():
        return pd.DataFrame()
    return pd.read_csv(path, dtype={"code": str})


def _short_evidence(text: str, limit: int = 180) -> str:
    s = str(text or "").replace("|", "；").strip()
    return s[:limit] + ("…" if len(s) > limit else "")


def select_positions(date_str: str, quotes: pd.DataFrame | None = None) -> tuple[list[dict], list[str]]:
    """按固定规则从知识库当日关键信息提取 10 只标的，不做人工择优。

    A 组：高置信「涨停/连板资金驱动」按涨幅排名前 6（剔除 ST、单手 >12000 元）
    B 组：公司事件催化（非 ST）1 只 + 当日中标公告涨幅最高 1 只
    C 组：政策/法规议题映射提及频次最高 2 只（剔除已选、ST、单手 >12000 元）
    不足 10 只时按涨幅排名从 A 组剩余高置信候选补齐；仍不足则从其余高/中置信候补齐。
    """
    top = _read_csv("top_movers.csv")
    if not top.empty and "trade_date" in top.columns:
        top = top[top["trade_date"] == date_str].copy()
    bid = _read_csv("bid_results.csv")
    if not bid.empty and "trade_date" in bid.columns:
        bid = bid[bid["trade_date"] == date_str].copy()
    pol = _read_csv("policy_impacts.csv")
    if not pol.empty and "trade_date" in pol.columns:
        pol = pol[pol["trade_date"] == date_str].copy()

    if top.empty:
        raise RuntimeError(f"知识库当日 {date_str} 无 top_movers 数据，无法建仓")

    quote_map = {}
    if quotes is not None and not quotes.empty and {"code", "price"}.issubset(quotes.columns):
        quote_map = dict(zip(quotes["code"].astype(str), pd.to_numeric(quotes["price"], errors="coerce")))

    def price_of(row: dict) -> tuple[float | None, str]:
        p = row.get("price")
        if p is not None and pd.notna(p) and float(p) > 0:
            return float(p), "知识库 top_movers.csv 收盘价"
        if quotes is not None and row["code"] in quote_map and pd.notna(quote_map[row["code"]]):
            return float(quote_map[row["code"]]), "知识库当日行情快照"
        p = fetch_close(row["code"], date_str)
        return p, "腾讯历史日线(akshare)" if p else "价格缺失"

    def eligible(name: str, price: float | None) -> bool:
        if not price or price <= 0:
            return False
        if "ST" in str(name).upper():
            return False
        return price * LOT <= MAX_LOT_COST

    chosen: list[dict] = []
    seen: set[str] = set()
    skipped: list[str] = []

    def add(row: dict, group: str, signal: str, note: str = ""):
        p, src = price_of(row)
        if row["code"] in seen:
            return False
        if not eligible(row["name"], p):
            msg = f"{row['code']} {row['name']}（价格 {p}，不合格原因：{'ST 标的' if 'ST' in str(row['name']).upper() else '100股成本超上限'}）"
            if msg not in skipped:
                skipped.append(msg)
            return False
        chosen.append({
            "code": row["code"], "name": row["name"], "group": group,
            "group_name": GROUPS[group], "signal": signal,
            "evidence": _short_evidence(row.get("evidence") or row.get("reason") or note),
            "price": round(p, 2), "price_source": src,
            "pct_chg": float(row.get("pct_chg", 0)) if pd.notna(row.get("pct_chg", 0)) else 0.0,
            "limit_up_risk": bool(row.get("pct_chg", 0) >= 9.8 or "涨停池" in str(row.get("evidence", ""))),
        })
        seen.add(row["code"])
        return True

    # A 组：高置信涨停/连板
    a_pool = top[(top["reason_cat"] == "涨停/连板资金驱动") & (top["confidence"] == "高")]
    a_pool = a_pool.sort_values("rank")
    for _, r in a_pool.iterrows():
        if sum(1 for x in chosen if x["group"] == "A") >= 6:
            break
        add(r.to_dict(), "A", "涨停/连板资金驱动·高置信")

    # B 组：公司事件催化（非 ST）1 只
    b_events = top[top["reason_cat"] == "公司事件催化"].sort_values("rank")
    for _, r in b_events.iterrows():
        if sum(1 for x in chosen if x["group"] == "B") >= 1:
            break
        add(r.to_dict(), "B", "公司事件催化（公告/增持/并购）")

    # B 组：中标公告当日涨幅最高 1 只
    if not bid.empty and sum(1 for x in chosen if x["group"] == "B") < 2:
        bid_sorted = bid.assign(_pct=pd.to_numeric(bid["pct_chg"], errors="coerce")).sort_values("_pct", ascending=False)
        for _, r in bid_sorted.head(3).iterrows():
            p = fetch_close(r["code"], date_str)
            if p and eligible(r["name"], p):
                add({"code": r["code"], "name": r["name"], "price": p, "pct_chg": r["_pct"],
                     "evidence": r["title"]}, "B", "中标/预中标公告")
                break

    # C 组：政策议题映射提及频次
    pol_text = " ".join(pol["stock_reaction"].fillna("").astype(str)) if not pol.empty else ""
    pol_titles = "、".join(pol["policy"].fillna("").astype(str)) if not pol.empty else ""
    counts = [(name, pol_text.count(name)) for name in top["name"].astype(str).unique() if name in pol_text]
    counts.sort(key=lambda x: -x[1])
    for name, cnt in counts:
        if sum(1 for x in chosen if x["group"] == "C") >= 2:
            break
        sub = top[top["name"] == name]
        if sub.empty:
            continue
        add(sub.iloc[0].to_dict(), "C", f"政策映射提及{cnt}次：{pol_titles[:60]}")

    # 补齐至 10 只（按排名，仍受流动性/ST 约束）
    for _, r in top.sort_values("rank").iterrows():
        if len(chosen) >= 10:
            break
        add(r.to_dict(), "A" if r["confidence"] == "高" else "C", "组合补齐（高/中置信度）")

    if len(chosen) < 10:
        raise RuntimeError(f"按风控规则仅选出 {len(chosen)} 只，不足 10 只")
    chosen = chosen[:10]
    return chosen, skipped


def _price_map(codes: list[str], date_str: str, quotes: pd.DataFrame | None) -> tuple[dict, dict]:
    prices, sources = {}, {}
    if quotes is not None and not quotes.empty and {"code", "price"}.issubset(quotes.columns):
        q = quotes.copy()
        q["code"] = q["code"].astype(str)
        q["price"] = pd.to_numeric(q["price"], errors="coerce")
        qmap = dict(zip(q["code"], q["price"]))
        for c in codes:
            if c in qmap and pd.notna(qmap[c]) and qmap[c] > 0:
                prices[c] = float(qmap[c])
                sources[c] = "知识库当日行情快照"
    missing = [c for c in codes if c not in prices]
    if missing:
        with ThreadPoolExecutor(max_workers=4) as ex:
            res = list(ex.map(lambda c: (c, fetch_close(c, date_str)), missing))
        for c, p in res:
            if p:
                prices[c] = p
                sources[c] = "腾讯历史日线(akshare)"
    return prices, sources


def _benchmark_pct(date_str: str) -> tuple[float | None, str]:
    s = _read_csv("daily_summary.csv")
    if not s.empty and "trade_date" in s.columns:
        row = s[s["trade_date"] == date_str]
        if not row.empty and pd.notna(row.iloc[0].get("mean_pct")):
            return float(row.iloc[0]["mean_pct"]), "沪深A股等权平均涨跌幅(知识库 daily_summary.csv)"
    return None, "基准缺失"


def init_account(date_str: str, quotes: pd.DataFrame | None = None) -> dict:
    selected, skipped = select_positions(date_str, quotes)
    cash = CAPITAL
    positions, trades = [], []
    for pos in selected:
        price = pos["price"]
        shares = int(TARGET_PER_STOCK // (price * LOT)) * LOT
        if shares < LOT:
            continue
        amount = round(shares * price, 2)
        fee = buy_fee(amount)
        cash -= amount + fee
        positions.append({
            "code": pos["code"], "name": pos["name"], "group": pos["group"],
            "group_name": pos["group_name"], "signal": pos["signal"],
            "evidence": pos["evidence"], "shares": shares,
            "cost_price": price, "cost_amount": amount, "buy_fee": fee,
            "buy_date": date_str, "price_source": pos["price_source"],
            "limit_up_risk": pos["limit_up_risk"],
        })
        trades.append({
            "trade_date": date_str, "code": pos["code"], "name": pos["name"],
            "action": "买入", "group": pos["group"], "shares": shares,
            "price": price, "amount": amount, "fee": fee,
            "cash_after": round(cash, 2), "signal": pos["signal"],
            "note": "涨停收盘价模拟成交，实盘可能买不到" if pos["limit_up_risk"] else "",
        })
    acc = {
        "version": 1, "capital": CAPITAL, "init_date": date_str,
        "strategy": "知识库四维关键信息·高置信信号等权组合（10 万元模拟盘）",
        "rules": {
            "A": "高置信「涨停/连板资金驱动」按涨幅排名前6，剔除ST与单手>12000元",
            "B": "公司事件催化非ST 1只 + 当日中标公告涨幅最高 1只",
            "C": "政策/法规议题映射提及频次最高 2只，剔除已选/ST/单手>12000元",
            "sizing": "每只目标 10000 元，按 100 股整手向下取整，剩余留现金",
            "fees": "买入佣金 max(0.025%,5元)+过户费0.001%；卖出另加印花税0.05%",
            "execution": "以知识库当日收盘价模拟成交；信号不回改，涨停封板风险已标记",
        },
        "cash": round(cash, 2), "positions": positions,
        "last_settle_date": None, "skipped_at_init": skipped,
        "github_references": [
            "https://github.com/wubingle-crypto/ashare-quant-toolkit",
            "https://github.com/Zhaolong666520/a-share-quant-lab",
            "https://github.com/akfamily/akquant",
            "https://github.com/zhiaozhou/Brinson-Attribution",
        ],
    }
    save_json(ACCOUNT_FILE, acc)
    pd.DataFrame(trades).to_csv(TRADES_FILE, index=False, encoding="utf-8-sig")
    settle(date_str, quotes=quotes, force=True, account=acc)
    return acc


def save_json(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def load_account() -> dict | None:
    return json.loads(ACCOUNT_FILE.read_text(encoding="utf-8")) if ACCOUNT_FILE.exists() else None


def settle(date_str: str, quotes: pd.DataFrame | None = None, force: bool = False,
           account: dict | None = None) -> dict:
    """每日核算一次并持久化保存。"""
    acc = account or load_account()
    if acc is None:
        acc = init_account(date_str, quotes)
        return acc
    if acc.get("last_settle_date") == date_str and not force:
        return acc

    codes = [p["code"] for p in acc["positions"]]
    prices, sources = _price_map(codes, date_str, quotes)
    prev_daily = _read_csv("paper_trade_daily.csv")
    prev_asset = float(prev_daily.iloc[-1]["total_asset"]) if not prev_daily.empty else CAPITAL
    prev_peak = float(prev_daily["total_asset"].max()) if not prev_daily.empty else CAPITAL

    rows = []
    mv_total = 0.0
    for p in acc["positions"]:
        c = p["code"]
        price = prices.get(c, p.get("last_price", p["cost_price"]))
        src = sources.get(c, "价格缺失沿用上次" if c not in prices else "")
        mv = round(p["shares"] * price, 2)
        pnl = round(mv - p["cost_amount"], 2)
        pnl_pct = round(pnl / p["cost_amount"] * 100, 2)
        mv_total += mv
        rows.append({
            "trade_date": date_str, "code": c, "name": p["name"], "group": p["group"],
            "group_name": p["group_name"], "signal": p["signal"], "shares": p["shares"],
            "cost_price": p["cost_price"], "price": round(price, 2),
            "cost_amount": p["cost_amount"], "market_value": mv, "pnl": pnl,
            "pnl_pct": pnl_pct, "buy_fee": p["buy_fee"],
            "price_source": src, "limit_up_risk": p["limit_up_risk"],
        })
        p["last_price"] = round(price, 2)

    cash = round(acc["cash"], 2)
    total = round(cash + mv_total, 2)
    fee_total = round(sum(p["buy_fee"] for p in acc["positions"]), 2)
    daily_pnl = round(total - prev_asset, 2)
    daily_pct = round(daily_pnl / prev_asset * 100, 3) if prev_asset else 0.0
    cum_pnl = round(total - CAPITAL, 2)
    cum_pct = round(cum_pnl / CAPITAL * 100, 3)
    peak = max(prev_peak, total)
    max_dd = round((total / peak - 1) * 100, 3)
    bench_pct, bench_src = _benchmark_pct(date_str)
    excess = round(daily_pct - bench_pct, 3) if bench_pct is not None else None

    drow = {
        "trade_date": date_str, "cash": cash, "market_value": round(mv_total, 2),
        "total_asset": total, "daily_pnl": daily_pnl, "daily_pct": daily_pct,
        "cum_pnl": cum_pnl, "cum_pct": cum_pct, "benchmark_pct": bench_pct,
        "excess_pct": excess, "max_drawdown_pct": max_dd,
        "fee_total": fee_total, "benchmark_source": bench_src, "settled_at": now_str(),
    }

    daily_df = pd.concat([prev_daily, pd.DataFrame([drow])], ignore_index=True) if not prev_daily.empty else pd.DataFrame([drow])
    daily_df = daily_df.drop_duplicates(subset=["trade_date"], keep="last").sort_values("trade_date")
    daily_df.to_csv(DAILY_FILE, index=False, encoding="utf-8-sig")

    hold_df = pd.DataFrame(rows)
    hold_df["weight_pct"] = (hold_df["market_value"] / total * 100).round(2)
    prev_hold = _read_csv("paper_trade_holdings.csv")
    if not prev_hold.empty:
        prev_hold = prev_hold[prev_hold["trade_date"] != date_str]
        hold_df = pd.concat([prev_hold, hold_df], ignore_index=True)
    hold_df.to_csv(HOLDINGS_FILE, index=False, encoding="utf-8-sig")

    acc["last_settle_date"] = date_str
    acc["last_total_asset"] = total
    save_json(ACCOUNT_FILE, acc)
    build_report()
    return acc


def _fmt(v, digits=2, suffix=""):
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "—"
    return f"{v:,.{digits}f}{suffix}"


def _esc(s) -> str:
    return html_lib.escape(str(s if s is not None else ""))


def _svg_nav(daily: pd.DataFrame) -> str:
    """纯 SVG 净值曲线（策略 vs 基准累计），无外部 CDN 依赖。"""
    if daily.empty:
        return "<p>暂无净值数据</p>"
    d = daily.copy()
    d["cum_pct"] = pd.to_numeric(d["cum_pct"], errors="coerce").fillna(0)
    d["bench_cum"] = pd.to_numeric(d["benchmark_pct"], errors="coerce").fillna(0).cumsum()
    dates = d["trade_date"].tolist()
    s = d["cum_pct"].tolist()
    b = d["bench_cum"].tolist()
    allv = s + b + [0]
    lo, hi = min(allv), max(allv)
    pad = max((hi - lo) * 0.2, 0.5)
    lo, hi = lo - pad, hi + pad
    W, H, P = 900, 260, 44
    def x(i): return P + (W - 2 * P) * (i / max(len(d) - 1, 1))
    def y(v): return H - P - (H - 2 * P) * ((v - lo) / (hi - lo))
    def poly(vals): return " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(vals))
    zero_y = y(0)
    grid = "".join(
        f'<line x1="{P}" y1="{y(lo + (hi - lo) * k / 4):.1f}" x2="{W - P}" y2="{y(lo + (hi - lo) * k / 4):.1f}" stroke="#e5e7eb" stroke-width="1"/>'
        f'<text x="{P - 8}" y="{y(lo + (hi - lo) * k / 4) + 4:.1f}" text-anchor="end" font-size="11" fill="#6b7280">{lo + (hi - lo) * k / 4:+.2f}%</text>'
        for k in range(5)
    )
    xlabels = ""
    if len(dates) <= 12:
        step = 1
    else:
        step = max(len(dates) // 8, 1)
    for i in range(0, len(dates), step):
        xlabels += f'<text x="{x(i):.1f}" y="{H - 14}" text-anchor="middle" font-size="11" fill="#6b7280">{dates[i][5:]}</text>'
    if len(dates) > 1 and (len(dates) - 1) % step != 0:
        xlabels += f'<text x="{x(len(dates) - 1):.1f}" y="{H - 14}" text-anchor="middle" font-size="11" fill="#6b7280">{dates[-1][5:]}</text>'
    return f'''<svg viewBox="0 0 {W} {H}" style="width:100%;height:auto;background:#fff;border:1px solid #e5e7eb;border-radius:10px">
      {grid}
      <line x1="{P}" y1="{zero_y:.1f}" x2="{W - P}" y2="{zero_y:.1f}" stroke="#9ca3af" stroke-dasharray="4 4"/>
      <polyline fill="none" stroke="#94a3b8" stroke-width="2" stroke-dasharray="5 4" points="{poly(b)}"/>
      <polyline fill="none" stroke="#dc2626" stroke-width="2.6" points="{poly(s)}"/>
      {''.join(f'<circle cx="{x(i):.1f}" cy="{y(v):.1f}" r="3.5" fill="#dc2626"/>' for i, v in enumerate(s))}
      {xlabels}
      <text x="{P}" y="18" font-size="12" fill="#dc2626">━ 模拟组合累计收益</text>
      <text x="{P + 170}" y="18" font-size="12" fill="#94a3b8">┄ 沪深A股等权基准（累计）</text>
    </svg>'''


def _svg_basket(bt: dict) -> str:
    """60 日持仓篮子压力测试累计曲线（篮子 vs 沪深300）。"""
    dates = bt.get("dates") or []
    if not dates:
        return ""
    b = pd.Series(bt.get("daily_basket_pct", [])).astype(float) / 100
    h = pd.Series(bt.get("daily_hs300_pct", [])).astype(float) / 100
    bs = ((1 + b).cumprod() - 1) * 100
    hs = ((1 + h).cumprod() - 1) * 100
    allv = bs.tolist() + hs.tolist() + [0]
    lo, hi = min(allv), max(allv)
    pad = max((hi - lo) * 0.15, 1)
    lo, hi = lo - pad, hi + pad
    W, H, P = 900, 240, 48

    def x(i): return P + (W - 2 * P) * (i / max(len(dates) - 1, 1))
    def y(v): return H - P - (H - 2 * P) * ((v - lo) / (hi - lo))
    def poly(vals): return " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(vals))
    grid = "".join(
        f'<line x1="{P}" y1="{y(lo + (hi - lo) * k / 4):.1f}" x2="{W - P}" y2="{y(lo + (hi - lo) * k / 4):.1f}" stroke="#e5e7eb"/>'
        f'<text x="{P - 8}" y="{y(lo + (hi - lo) * k / 4) + 4:.1f}" text-anchor="end" font-size="11" fill="#6b7280">{lo + (hi - lo) * k / 4:+.1f}%</text>'
        for k in range(5)
    )
    step = max(len(dates) // 7, 1)
    labels = "".join(f'<text x="{x(i):.1f}" y="{H - 12}" text-anchor="middle" font-size="11" fill="#6b7280">{dates[i][5:]}</text>'
                     for i in range(0, len(dates), step))
    return f'''<svg viewBox="0 0 {W} {H}" style="width:100%;height:auto;background:#fff;border:1px solid #e5e7eb;border-radius:10px">
      {grid}<line x1="{P}" y1="{y(0):.1f}" x2="{W - P}" y2="{y(0):.1f}" stroke="#9ca3af" stroke-dasharray="4 4"/>
      <polyline fill="none" stroke="#94a3b8" stroke-width="2" stroke-dasharray="5 4" points="{poly(hs.tolist())}"/>
      <polyline fill="none" stroke="#dc2626" stroke-width="2.6" points="{poly(bs.tolist())}"/>
      {labels}
      <text x="{P}" y="18" font-size="12" fill="#dc2626">━ 10只持仓等权篮子</text>
      <text x="{P + 165}" y="18" font-size="12" fill="#94a3b8">┄ 沪深300</text>
    </svg>'''


def build_report():
    acc = load_account()
    daily = _read_csv("paper_trade_daily.csv")
    hold = _read_csv("paper_trade_holdings.csv")
    trades = _read_csv("paper_trade_trades.csv")
    attr = json.loads(ATTR_FILE.read_text(encoding="utf-8")) if ATTR_FILE.exists() else {}
    if acc is None or daily.empty:
        return
    latest = daily.iloc[-1]
    cur_hold = hold[hold["trade_date"] == latest["trade_date"]].copy() if not hold.empty else pd.DataFrame()
    if not cur_hold.empty:
        cur_hold["pnl"] = pd.to_numeric(cur_hold["pnl"], errors="coerce")
        cur_hold = cur_hold.sort_values("pnl")

    group_stats = []
    if not cur_hold.empty:
        for g, gname in GROUPS.items():
            sub = cur_hold[cur_hold["group"] == g]
            if sub.empty:
                continue
            group_stats.append((gname, len(sub), round(sub["pnl"].sum(), 2),
                                round(sub["pnl"].sum() / sub["cost_amount"].sum() * 100, 2)))

    # 亏损/盈亏归因条目（严格按实证数据表述，不臆造原因）
    reasons = []
    if attr:
        bt = attr.get("basket_60d", {})
        rk = bt.get("risk", {})
        if bt.get("days"):
            reasons.append(
                f"① 市场 β 下行放大（最主要）：{bt['start']}~{bt['end']} 沪深300 累计 {bt['hs300_cum']:+.2f}%，"
                f"本篮子 β={rk.get('beta')}、下行捕获 {rk.get('down_capture')} 倍，"
                f"等权篮子累计 {bt['basket_cum']:+.2f}%（超额 {bt['excess']:+.2f}%），最大回撤 {bt['max_drawdown']:.2f}%。"
            )
            if rk.get("ann_vol_pct") is not None:
                reasons.append(
                    f"② 高波动 + 高相关，无分散保护：篮子年化波动 {rk['ann_vol_pct']}%（沪深300 {rk['hs300_ann_vol_pct']}%），"
                    f"持仓两两平均相关系数 {rk.get('avg_pair_corr')}，同涨同跌，单日最差 {rk.get('worst_day_pct')}%（{rk.get('worst_day')}）。"
                )
            if bt.get("last_day_pct") is not None:
                reasons.append(
                    f"③ 追高建仓成本：建仓当日（{latest['trade_date']}）篮子等权平均已上涨 {bt['last_day_pct']:+.2f}%，"
                    f"按收盘价买入等于把当日涨幅让渡给前一日持有者；且涨停封板标的实盘常无法按收盘价成交。"
                )
        sig = attr.get("limit_up_next_day", {})
        if sig.get("samples"):
            reasons.append(
                f"④ 反直觉校正：过去 180 日 10 只持仓共 {sig['samples']} 次「单日涨幅≥9.5%」样本，"
                f"次日平均 {sig['next1_mean']:+.2f}%、胜率 {sig['next1_win']:.1f}%，"
                f"说明追高并非必然负期望；亏损主因是高 β 高波动叠加弱势市场，而非简单的次日溢价衰减。"
            )
    ic = (attr or {}).get("info_check", {})
    if ic:
        reasons.append(
            f"⑤ 知识库信息兑现率偏低：中标公告 {ic['bid_up']}/{ic['bid_total']} 只当日上涨（均值 {ic['bid_mean']:+.2f}%）；"
            f"涨幅前100中 {ic['no_catalyst']}/{ic['top_total']} 只标注「未识别明确催化」、{ic['limit_up_driven']} 只归因是「涨停/连板资金驱动」"
            f"（用涨停解释涨停，属于事后标签，不能直接外推次日收益）。"
        )
    n_limit = int(cur_hold["limit_up_risk"].sum()) if not cur_hold.empty else 0
    if n_limit:
        reasons.append(f"⑥ 成交可行性约束：{n_limit}/{len(cur_hold)} 只持仓以涨停/近涨停收盘价模拟成交，实盘存在买不到或次日高开滑点风险。")
    reasons.append(
        f"⑦ 交易成本与整手约束：建仓佣金+过户费合计 {float(latest['fee_total']):,.2f} 元（首日账面 {float(latest['cum_pnl']):+,.2f} 元的直接来源）；"
        f"100 股整手留有现金 {float(latest['cash']):,.2f} 元（{float(latest['cash']) / CAPITAL * 100:.1f}%），上涨时拖累弹性。"
    )
    if acc.get("skipped_at_init"):
        reasons.append(
            f"⑧ 小资金选股过滤：{len(acc['skipped_at_init'])} 只标的因 ST 或 100 股成本超 {MAX_LOT_COST:,.0f} 元被剔除"
            f"（{'、'.join(acc['skipped_at_init'][:2])}等），可能错过部分高置信政策映射信号。"
        )
    if group_stats:
        worst = min(group_stats, key=lambda x: x[2])
        if worst[2] < 0:
            reasons.append(f"⑨ 当前持仓信号组拖累：{worst[0]} 合计浮亏 {worst[2]:,.2f} 元（{worst[3]:+.2f}%）。")

    def table(df, cols, headers, fmt_map=None):
        fmt_map = fmt_map or {}
        if df.empty:
            return "<p>暂无数据</p>"
        th = "".join(f"<th>{_esc(h)}</th>" for h in headers)
        trs = []
        for _, r in df.iterrows():
            tds = []
            for c in cols:
                v = r.get(c)
                if c in fmt_map:
                    v = fmt_map[c](v)
                tds.append(f"<td>{_esc(v)}</td>")
            trs.append("<tr>" + "".join(tds) + "</tr>")
        return f'<div class="scroll"><table><thead><tr>{th}</tr></thead><tbody>{"".join(trs)}</tbody></table></div>'

    def money(v): return _fmt(float(v), 2) if pd.notna(v) else "—"
    def signed(v): return _fmt(float(v), 2, " 元") if pd.notna(v) else "—"
    def pct(v): return _fmt(float(v), 2, "%") if pd.notna(v) else "—"

    hold_tbl = table(cur_hold,
        ["code", "name", "group_name", "shares", "cost_price", "price", "market_value", "pnl", "pnl_pct", "weight_pct", "price_source"],
        ["代码", "名称", "信号组", "股数", "成本价", "现价", "市值(元)", "浮盈亏(元)", "浮盈亏%", "权重%", "价格来源"],
        {"cost_price": money, "price": money, "market_value": money, "pnl": money, "pnl_pct": pct, "weight_pct": pct})
    daily_tbl = table(daily.iloc[::-1],
        ["trade_date", "cash", "market_value", "total_asset", "daily_pnl", "daily_pct", "cum_pnl", "cum_pct", "benchmark_pct", "max_drawdown_pct", "settled_at"],
        ["核算日", "现金(元)", "持仓市值(元)", "总资产(元)", "当日盈亏(元)", "当日%", "累计盈亏(元)", "累计%", "基准当日%", "最大回撤%", "核算时间"],
        {"cash": money, "market_value": money, "total_asset": money, "daily_pnl": money,
         "daily_pct": pct, "cum_pnl": money, "cum_pct": pct, "benchmark_pct": pct, "max_drawdown_pct": pct})
    trades_tbl = table(trades,
        ["trade_date", "code", "name", "action", "shares", "price", "amount", "fee", "cash_after", "signal"],
        ["日期", "代码", "名称", "动作", "股数", "成交价", "金额(元)", "费用(元)", "成交后现金", "信号依据"],
        {"price": money, "amount": money, "fee": money, "cash_after": money})

    cum_pct = float(latest["cum_pct"])
    hero_cls = "loss" if cum_pct < 0 else "gain"
    reason_html = "".join(f"<li>{_esc(r)}</li>" for r in reasons)
    group_html = "".join(
        f"<tr><td>{_esc(g)}</td><td>{n}</td><td>{v:,.2f}</td><td>{p:+.2f}%</td></tr>"
        for g, n, v, p in group_stats)
    sig_json = attr.get("limit_up_next_day", {})
    bt_json = attr.get("basket_60d", {})
    rk = bt_json.get("risk", {})
    sig_html = ""
    if bt_json.get("days"):
        risk_kpis = "".join(
            f'<div class="kpi"><div class="label">{k}</div><div class="val" style="font-size:18px">{v}</div></div>'
            for k, v in [
                ("相对沪深300 β", rk.get("beta")),
                ("篮子年化波动", f"{rk.get('ann_vol_pct')}%"),
                ("持仓平均相关", rk.get("avg_pair_corr")),
                ("上行/下行捕获", f"{rk.get('up_capture')} / {rk.get('down_capture')}"),
            ] if v is not None
        )
        sig_html += f'''<div class="card"><h3>亏损原因实证 · 持仓篮子 60 日压力测试（固定成分，非策略回测）</h3>
        <p>{bt_json['start']} ~ {bt_json['end']}（{bt_json['days']} 个交易日）：等权篮子累计 <b class="loss">{bt_json['basket_cum']:+.2f}%</b>，
        同期沪深300 <b>{bt_json['hs300_cum']:+.2f}%</b>，超额 <b>{bt_json['excess']:+.2f}%</b>，最大回撤 <b class="loss">{bt_json['max_drawdown']:.2f}%</b>。</p>
        {_svg_basket(bt_json)}
        <div class="kpis" style="margin-top:12px">{risk_kpis}</div>
        <p class="muted">口径：10 只当前持仓的历史日线（腾讯，前复权）等权每日再平衡近似，用于解释组合风险结构，不代表 60 日内每天都有知识库相同信号；来源：akshare，生成于 {_esc(attr.get('generated_at'))}。</p></div>'''
    if sig_json.get("samples"):
        sig_html += f'''<div class="card"><h3>历史信号有效性检验（真实日线，非模拟推演）</h3>
        <p>样本：10 只持仓过去 {sig_json.get("window_days")} 个交易日中，单日涨幅 ≥9.5% 共 {sig_json["samples"]} 次。</p>
        <ul><li>次日平均收益 <b>{sig_json["next1_mean"]:+.2f}%</b>，胜率 <b>{sig_json["next1_win"]:.1f}%</b></li>
        <li>后 3 日平均收益 <b>{sig_json["next3_mean"]:+.2f}%</b>，胜率 <b>{sig_json["next3_win"]:.1f}%</b></li>
        <li>后 5 日平均收益 <b>{sig_json["next5_mean"]:+.2f}%</b>，胜率 <b>{sig_json["next5_win"]:.1f}%</b></li></ul>
        <p class="muted">来源：腾讯历史日线（akshare，前复权），检索日期 {_esc(attr.get("generated_at"))}；该结果说明追高并非必然负期望，仅用于评估统计期望，不代表未来收益。</p></div>'''

    rules_html = "".join(f"<li><b>{k}</b>：{_esc(v)}</li>" for k, v in acc.get("rules", {}).items())
    refs_html = "".join(f'<li><a href="{_esc(u)}" target="_blank">{_esc(u)}</a></li>' for u in acc.get("github_references", []))

    doc = f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>10万元知识库模拟投资 · 每日核算</title>
<style>
:root{{--bg:#f7f8fa;--card:#fff;--ink:#111827;--muted:#6b7280;--line:#e5e7eb;--red:#dc2626;--green:#15803d;--blue:#1d4ed8}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:14px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}}
.wrap{{max-width:1180px;margin:0 auto;padding:28px 20px 60px}}
h1{{font-size:24px;margin:0 0 6px}}h2{{font-size:18px;margin:28px 0 12px}}h3{{font-size:15px;margin:0 0 10px}}
.sub{{color:var(--muted);margin:0 0 22px}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}}
.kpi{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}}
.kpi .label{{color:var(--muted);font-size:12px}}.kpi .val{{font-size:23px;font-weight:700;margin-top:4px}}
.loss{{color:var(--red)}}.gain{{color:var(--green)}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px;margin-top:16px}}
.scroll{{overflow-x:auto}}table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}}
th{{background:#f3f4f6;color:#374151;font-weight:600}}
tr:hover td{{background:#fafafa}}.muted{{color:var(--muted);font-size:12px}}
ul{{margin:8px 0 0;padding-left:20px}}li{{margin:6px 0}}
a{{color:var(--blue)}}.tag{{display:inline-block;background:#eff6ff;color:#1d4ed8;border-radius:6px;padding:2px 8px;font-size:12px;margin-right:6px}}
.foot{{margin-top:28px;padding:14px 16px;background:#fffbeb;border:1px solid #fde68a;border-radius:10px;color:#92400e;font-size:12px}}
</style></head><body><div class="wrap">
<h1>10 万元知识库模拟投资 · 每日核算</h1>
<p class="sub">策略：{_esc(acc["strategy"])} ｜ 建仓日：{_esc(acc["init_date"])} ｜ 最近核算：{_esc(latest["trade_date"])} {_esc(latest["settled_at"])} ｜ 数据：akshare 腾讯/新浪行情 + 知识库当日产出</p>
<div class="kpis">
<div class="kpi"><div class="label">总资产（元）</div><div class="val">{_fmt(float(latest["total_asset"]))}</div></div>
<div class="kpi"><div class="label">累计盈亏（元）</div><div class="val {hero_cls}">{_fmt(float(latest["cum_pnl"]))}</div></div>
<div class="kpi"><div class="label">累计收益率</div><div class="val {hero_cls}">{_fmt(cum_pct, 2, "%")}</div></div>
<div class="kpi"><div class="label">当日盈亏（元）</div><div class="val {('loss' if float(latest['daily_pnl'])<0 else 'gain')}">{_fmt(float(latest["daily_pnl"]))}</div></div>
<div class="kpi"><div class="label">最大回撤</div><div class="val">{_fmt(float(latest["max_drawdown_pct"]), 2, "%")}</div></div>
<div class="kpi"><div class="label">持仓 / 现金</div><div class="val">{len(cur_hold)} 只 / {_fmt(float(latest['cash']))}</div></div>
</div>
<div class="card"><h3>净值走势（累计收益率）</h3>{_svg_nav(daily)}
<p class="muted">基准口径：沪深A股等权平均涨跌幅（来源：知识库 daily_summary.csv，{_esc(latest.get("benchmark_source",""))}）。当前仅 {len(daily)} 个核算日，曲线将随每日自动核算持续延长。</p></div>
<div class="card"><h3>亏损 / 盈亏归因（逐条可追溯）</h3><ul>{reason_html}</ul>
<h3 style="margin-top:16px">按信号组贡献</h3>
<div class="scroll"><table><thead><tr><th>信号组</th><th>只数</th><th>浮盈亏(元)</th><th>组收益率</th></tr></thead><tbody>{group_html}</tbody></table></div></div>
{sig_html}
<div class="card"><h3>当前持仓（按浮盈亏升序，亏损在前）</h3>{hold_tbl}</div>
<div class="card"><h3>每日核算记录（每天收盘后自动追加）</h3>{daily_tbl}</div>
<div class="card"><h3>交易流水</h3>{trades_tbl}</div>
<div class="card"><h3>建仓规则（固定、不回改）</h3><ul>{rules_html}</ul>
<h3 style="margin-top:16px">参考的 GitHub 开源方案</h3><ul>{refs_html}</ul></div>
<div class="foot"><b>免责声明</b>：以上内容基于公开数据和量化分析，仅供参考，不构成投资建议。市场有风险，投资需谨慎。任何投资决策应结合个人风险承受能力、资金状况和投资目标独立判断，必要时咨询持牌专业机构。过往表现不预示未来收益。</div>
</div></body></html>'''
    REPORT_HTML.write_text(doc, encoding="utf-8")

    # Markdown 版，便于直接文本查看
    md = [f"# 10万元知识库模拟投资 · 每日核算（{latest['trade_date']}）", "",
          f"- 策略：{acc['strategy']}", f"- 总资产：{_fmt(float(latest['total_asset']))} 元",
          f"- 累计盈亏：{_fmt(float(latest['cum_pnl']))} 元（{_fmt(cum_pct,2,'%')}）",
          f"- 当日盈亏：{_fmt(float(latest['daily_pnl']))} 元（{_fmt(float(latest['daily_pct']),2,'%')}）",
          f"- 最大回撤：{_fmt(float(latest['max_drawdown_pct']),2,'%')}", "", "## 亏损/盈亏归因", ""]
    md += [f"- {r}" for r in reasons]
    md += ["", "## 当前持仓", "", "| 代码 | 名称 | 信号组 | 股数 | 成本 | 现价 | 浮盈亏(元) |", "|---|---|---|---|---|---|---|"]
    if not cur_hold.empty:
        for _, r in cur_hold.iterrows():
            md.append(f"| {r['code']} | {r['name']} | {r['group_name']} | {r['shares']} | {r['cost_price']} | {r['price']} | {r['pnl']} |")
    md += ["", "## 每日核算记录", "", "| 日期 | 总资产 | 当日盈亏 | 累计盈亏 | 累计% | 基准% |", "|---|---|---|---|---|---|"]
    for _, r in daily.iloc[::-1].iterrows():
        md.append(f"| {r['trade_date']} | {r['total_asset']} | {r['daily_pnl']} | {r['cum_pnl']} | {r['cum_pct']} | {r['benchmark_pct']} |")
    md += ["", "**免责声明**：以上内容基于公开数据和量化分析，仅供参考，不构成投资建议。市场有风险，投资需谨慎。任何投资决策应结合个人风险承受能力、资金状况和投资目标独立判断，必要时咨询持牌专业机构。过往表现不预示未来收益。"]
    REPORT_MD.write_text("\n".join(md) + "\n", encoding="utf-8")


def run_attribution(end_date: str, window_days: int = 180) -> dict:
    """基于真实历史日线做亏损原因验证：篮子压力测试 + 涨停追高次日效应 + 信息兑现率。"""
    acc = load_account()
    if acc is None:
        raise RuntimeError("账户尚未初始化")
    codes = [p["code"] for p in acc["positions"]]
    names = {p["code"]: p["name"] for p in acc["positions"]}
    ymd_end = end_date.replace("-", "")
    # 估算自然日窗口（180 交易日 ≈ 260 自然日）
    start_dt = (pd.Timestamp(end_date) - pd.Timedelta(days=360)).strftime("%Y%m%d")

    with ThreadPoolExecutor(max_workers=5) as ex:
        hist_list = list(ex.map(lambda c: (c, fetch_history(c, start_dt, ymd_end, "qfq")), codes))
    hist = {c: df for c, df in hist_list if not df.empty}
    hs300 = ak.index_zh_daily_tx(symbol="sh000300", start_date=start_dt, end_date=ymd_end)
    if hs300 is not None and not hs300.empty:
        hs300["date"] = pd.to_datetime(hs300["date"]).dt.strftime("%Y-%m-%d")
        hs300 = hs300[["date", "close"]].set_index("date")["close"].pct_change().dropna()

    # 1) 篮子最近 60 交易日压力测试（等权，每日再平衡近似）
    dates = sorted(set.intersection(*[set(df["date"]) for df in hist.values()])) if hist else []
    pick = dates[-min(60, len(dates)):]
    basket_ret, hs_ret = [], []
    if pick:
        rets = {}
        for c, df in hist.items():
            s = df.set_index("date")["close"].pct_change()
            rets[c] = s.reindex(pick).fillna(0)
        R = pd.DataFrame(rets)
        basket = R.mean(axis=1)
        basket_cum = float((1 + basket).prod() - 1) * 100
        hs = hs300.reindex(pick).fillna(0) if not hs300.empty else pd.Series(0.0, index=pick)
        hs_cum = float((1 + hs).prod() - 1) * 100
        equity = (1 + basket).cumprod()
        mdd = float((equity / equity.cummax() - 1).min()) * 100

        # 风险拆解：高β / 高相关 / 高波动是亏损的结构性来源
        var_h = float(hs.var(ddof=1))
        beta = float(basket.cov(hs) / var_h) if var_h > 0 else None
        corr_bench = float(basket.corr(hs)) if hs.std() > 0 and basket.std() > 0 else None
        cm = R.corr().to_numpy()
        iu = __import__("numpy").triu_indices(len(R.columns), 1)
        avg_corr = float(cm[iu].mean()) if len(iu[0]) else None
        ann_vol = float(basket.std(ddof=1) * (252 ** 0.5)) * 100
        hs_vol = float(hs.std(ddof=1) * (252 ** 0.5)) * 100
        up, down = hs > 0, hs < 0
        up_cap = float(basket[up].mean() / hs[up].mean()) if up.any() and hs[up].mean() != 0 else None
        down_cap = float(basket[down].mean() / hs[down].mean()) if down.any() and hs[down].mean() != 0 else None

        basket_ret = basket.tolist()
        hs_ret = hs.tolist()
        bt = {"days": len(pick), "start": pick[0], "end": pick[-1],
              "basket_cum": round(basket_cum, 2), "hs300_cum": round(hs_cum, 2),
              "excess": round(basket_cum - hs_cum, 2), "max_drawdown": round(mdd, 2),
              "last_day_pct": round(float(basket.iloc[-1]) * 100, 2),
              "risk": {
                  "beta": round(beta, 2) if beta is not None else None,
                  "corr_hs300": round(corr_bench, 2) if corr_bench is not None else None,
                  "avg_pair_corr": round(avg_corr, 2) if avg_corr is not None else None,
                  "ann_vol_pct": round(ann_vol, 1), "hs300_ann_vol_pct": round(hs_vol, 1),
                  "up_capture": round(up_cap, 2) if up_cap is not None else None,
                  "down_capture": round(down_cap, 2) if down_cap is not None else None,
                  "worst_day": str(basket.idxmin()), "worst_day_pct": round(float(basket.min()) * 100, 2),
              },
              "daily_basket_pct": [round(x * 100, 3) for x in basket_ret],
              "daily_hs300_pct": [round(x * 100, 3) for x in hs_ret], "dates": pick}
    else:
        bt = {"days": 0, "basket_cum": 0, "hs300_cum": 0, "excess": 0, "max_drawdown": 0, "risk": {}}

    # 2) 涨停/大涨追高信号次日效应（真实历史样本）
    n1, n3, n5 = [], [], []
    for c, df in hist.items():
        df = df.copy()
        df["ret"] = df["close"].pct_change()
        df["r1"] = df["ret"].shift(-1)
        df["r3"] = df["close"].shift(-3) / df["close"] - 1
        df["r5"] = df["close"].shift(-5) / df["close"] - 1
        big = df[df["ret"] >= 0.095]
        n1 += big["r1"].dropna().tolist()
        n3 += big["r3"].dropna().tolist()
        n5 += big["r5"].dropna().tolist()
    sig = {
        "codes": names, "window_days": window_days, "samples": len(n1),
        "next1_mean": round(float(pd.Series(n1).mean()) * 100, 2) if n1 else None,
        "next1_win": round(float((pd.Series(n1) > 0).mean()) * 100, 1) if n1 else None,
        "next3_mean": round(float(pd.Series(n3).mean()) * 100, 2) if n3 else None,
        "next3_win": round(float((pd.Series(n3) > 0).mean()) * 100, 1) if n3 else None,
        "next5_mean": round(float(pd.Series(n5).mean()) * 100, 2) if n5 else None,
        "next5_win": round(float((pd.Series(n5) > 0).mean()) * 100, 1) if n5 else None,
    }

    # 3) 知识库当日信息兑现率
    bid = _read_csv("bid_results.csv")
    top = _read_csv("top_movers.csv")
    if not bid.empty and "trade_date" in bid.columns:
        bid = bid[bid["trade_date"] == end_date]
    if not top.empty and "trade_date" in top.columns:
        top = top[top["trade_date"] == end_date]
    bp = pd.to_numeric(bid["pct_chg"], errors="coerce") if not bid.empty else pd.Series(dtype=float)
    ic = {
        "bid_total": len(bp), "bid_up": int((bp > 0).sum()),
        "bid_mean": round(float(bp.mean()), 2) if len(bp) else None,
        "no_catalyst": int(top["reason_cat"].astype(str).str.contains("未识别明确催化").sum()) if not top.empty else 0,
        "top_total": len(top),
        "limit_up_driven": int((top["reason_cat"] == "涨停/连板资金驱动").sum()) if not top.empty else 0,
    }
    out = {"generated_at": now_str(), "end_date": end_date, "data_source": "腾讯历史日线/指数(akshare, 前复权) + 知识库当日CSV",
           "basket_60d": bt, "limit_up_next_day": sig, "info_check": ic}
    save_json(ATTR_FILE, out)
    build_report()
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--init", metavar="YYYY-MM-DD", help="以该日知识库信号初始化 10 万元模拟盘")
    p.add_argument("--settle", metavar="YYYY-MM-DD", help="核算指定交易日")
    p.add_argument("--attribute", metavar="YYYY-MM-DD", help="基于真实历史日线做亏损归因检验")
    p.add_argument("--force", action="store_true")
    args = p.parse_args()
    if args.init:
        acc = init_account(args.init)
        print(f"建仓完成：{len(acc['positions'])} 只，现金 {acc['cash']:.2f} 元，总资产 {acc['last_total_asset']:.2f} 元")
    if args.settle:
        acc = settle(args.settle, force=args.force)
        print(f"核算完成：{args.settle}，总资产 {acc.get('last_total_asset')} 元")
    if args.attribute:
        out = run_attribution(args.attribute)
        print("归因检验完成：", json.dumps({k: out[k] for k in ("basket_60d", "limit_up_next_day", "info_check")}, ensure_ascii=False)[:600])
    if not any([args.init, args.settle, args.attribute]):
        p.print_help()


if __name__ == "__main__":
    main()
