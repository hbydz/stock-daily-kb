"""GitHub 开源库 akshare 取数层：多源降级 + 失败不编造。

数据源（均为 GitHub 开源项目 akfamily/akshare 封装的公开接口）：
- 腾讯行情 / 新浪行情：沪深A股、港股快照、指数
- 百度股市通分红日历：当日除权除息（A股+港股）
- 东方财富数据中心：历年分红送配方案、公告、涨停池、龙虎榜、个股新闻、全球快讯
"""
import logging
import time
from datetime import datetime, timedelta
from typing import Callable

import akshare as ak
import pandas as pd

from config import CST, CACHE_DIR, compact_date, today_str

log = logging.getLogger("fetch")


def safe_call(name: str, fn: Callable[[], pd.DataFrame], retries: int = 2) -> pd.DataFrame:
    """调用接口，失败时记录警告并返回空 DataFrame（绝不编造数据）。"""
    for attempt in range(retries + 1):
        try:
            df = fn()
            if df is None or df.empty:
                log.warning("[%s] 返回空数据", name)
                return pd.DataFrame()
            log.info("[%s] 获取 %d 行", name, len(df))
            return df
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] 第 %d 次失败: %s", name, attempt + 1, str(exc)[:200])
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    return pd.DataFrame()


def _num(df: pd.DataFrame, col: str) -> pd.Series:
    return pd.to_numeric(df[col], errors="coerce") if col in df.columns else pd.Series(dtype=float)


def fetch_a_spot() -> pd.DataFrame:
    """沪深A股快照：优先腾讯（快、字段全），降级新浪、东财 push2。"""
    df = safe_call("A股快照-腾讯", ak.stock_zh_a_spot_tx)
    if not df.empty:
        out = pd.DataFrame({
            "code": df["code"].astype(str).str[-6:],
            "name": df["name"].astype(str),
            "price": _num(df, "zxj"),
            "pct_chg": _num(df, "zdf"),
            "amount": _num(df, "turnover") * 1e4,        # 万元 → 元
            "turnover": _num(df, "hsl"),                  # 换手率 %
            "vol_ratio": _num(df, "lb"),
            "amplitude": _num(df, "zf"),
            "total_mv": _num(df, "zsz") * 1e8,            # 亿元 → 元
            "float_mv": _num(df, "ltsz") * 1e8,
            "pe_ttm": _num(df, "pe_ttm"),
            "pb": _num(df, "pn"),
            "pct_5d": _num(df, "zdf_d5"),
            "pct_20d": _num(df, "zdf_d20"),
            "pct_60d": _num(df, "zdf_d60"),
            "pct_ytd": _num(df, "zdf_y"),
            "main_inflow": _num(df, "zljlr") * 1e4,       # 万元 → 元
            "stock_type": df["stock_type"].astype(str) if "stock_type" in df else "",
            "source": "腾讯行情(akshare)",
        })
        # 只保留沪深A股（代码 60/00/30/68 开头），剔除北交所与 B 股
        out = out[out["code"].str.match(r"^(60|00|30|68)\d{4}$")].copy()
        return out

    df = safe_call("A股快照-新浪", ak.stock_zh_a_spot_sina)
    if not df.empty:
        out = pd.DataFrame({
            "code": df["代码"].astype(str).str[-6:],
            "name": df["名称"].astype(str),
            "price": _num(df, "最新价"),
            "pct_chg": _num(df, "涨跌幅"),
            "amount": _num(df, "成交额"),
            "source": "新浪行情(akshare)",
        })
        out = out[out["code"].str.match(r"^(60|00|30|68)\d{4}$")].copy()
        return out

    df = safe_call("A股快照-东财", ak.stock_zh_a_spot_em)
    if not df.empty:
        rename = {
            "代码": "code", "名称": "name", "最新价": "price", "涨跌幅": "pct_chg",
            "成交额": "amount", "换手率": "turnover", "量比": "vol_ratio",
            "振幅": "amplitude", "总市值": "total_mv", "流通市值": "float_mv",
            "市盈率-动态": "pe_ttm", "市净率": "pb",
        }
        out = df.rename(columns=rename).copy()
        out["source"] = "东方财富行情(akshare)"
        return out
    return pd.DataFrame()


def fetch_hk_spot() -> pd.DataFrame:
    """港股快照：优先新浪，降级东财 push2。"""
    df = safe_call("港股快照-新浪", ak.stock_hk_spot_sina)
    if not df.empty:
        out = pd.DataFrame({
            "code": df["代码"].astype(str).str.zfill(5),
            "name": df["中文名称"].astype(str),
            "price": _num(df, "最新价"),
            "pct_chg": _num(df, "涨跌幅"),
            "amount": _num(df, "成交额"),
            "price_prev": _num(df, "昨收"),
            "price_open": _num(df, "今开"),
            "price_high": _num(df, "最高"),
            "price_low": _num(df, "最低"),
            "source": "新浪港股(akshare)",
        })
        return out

    df = safe_call("港股快照-东财", ak.stock_hk_spot_em)
    if not df.empty:
        rename = {
            "代码": "code", "名称": "name", "最新价": "price", "涨跌幅": "pct_chg",
            "成交额": "amount", "换手率": "turnover", "总市值": "total_mv",
        }
        out = df.rename(columns=rename).copy()
        out["code"] = out["code"].astype(str).str.zfill(5)
        out["source"] = "东方财富港股(akshare)"
        return out
    return pd.DataFrame()


def fetch_indices() -> pd.DataFrame:
    """A股与港股主要指数快照。"""
    frames = []
    a = safe_call("A股指数-新浪", ak.index_zh_spot_sina)
    if not a.empty:
        keep = ["sh000001", "sz399001", "sz399006", "sh000688", "sh000300", "sh000905", "sh000852"]
        sub = a[a["代码"].isin(keep)].copy()
        sub["market"] = "A"
        frames.append(sub.rename(columns={"代码": "code", "名称": "name", "最新价": "price", "涨跌幅": "pct_chg", "成交额": "amount"}))
    h = safe_call("港股指数-新浪", ak.index_hk_spot_sina)
    if not h.empty:
        keep_names = ["恒生指数", "恒生科技指数", "国企指数", "恒生综合指数"]
        sub = h[h["名称"].isin(keep_names)].copy()
        sub["market"] = "HK"
        frames.append(sub.rename(columns={"代码": "code", "名称": "name", "最新价": "price", "涨跌幅": "pct_chg"}))
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def fetch_sector_spot() -> pd.DataFrame:
    """行业板块涨跌：东财 push2 优先，降级新浪行业分类。"""
    df = safe_call("行业板块-东财", ak.stock_board_industry_name_em)
    if not df.empty:
        col_map = {"板块名称": "sector", "涨跌幅": "pct_chg", "总市值": "total_mv", "上涨家数": "up_count", "下跌家数": "down_count"}
        out = df.rename(columns={k: v for k, v in col_map.items() if k in df.columns}).copy()
        out["source"] = "东方财富行业板块"
        return out
    df = safe_call("行业板块-新浪", ak.stock_sector_spot)
    if not df.empty:
        out = df.rename(columns={"板块": "sector", "涨跌幅": "pct_chg", "公司家数": "stock_count", "总成交额": "amount"}).copy()
        out["source"] = "新浪行业分类"
        return out
    return pd.DataFrame()


def fetch_industry_map() -> dict[str, str]:
    """代码→所属行业映射（缓存到 data/cache，避免重复请求 push2）。"""
    cache_file = CACHE_DIR / "industry_map.csv"
    mapping: dict[str, str] = {}
    if cache_file.exists():
        try:
            old = pd.read_csv(cache_file, dtype=str)
            mapping = dict(zip(old["code"], old["industry"]))
        except Exception:  # noqa: BLE001
            mapping = {}
    return mapping


def refresh_industry_map_from_pools(date_str: str) -> dict[str, str]:
    """用涨停池/强势股池补充行业映射（push2ex，通常不受 push2 限流影响）。"""
    mapping = fetch_industry_map()
    d = compact_date(date_str)
    for label, fn in (
        ("涨停池", lambda: ak.stock_zt_pool_em(date=d)),
        ("强势股池", lambda: ak.stock_zt_pool_strong_em(date=d)),
    ):
        df = safe_call(label, fn, retries=1)
        if not df.empty and {"代码", "所属行业"}.issubset(df.columns):
            for _, row in df.iterrows():
                code, ind = str(row["代码"]).zfill(6), str(row["所属行业"])
                if ind and ind != "nan":
                    mapping[code] = ind
    if mapping:
        pd.DataFrame({"code": list(mapping.keys()), "industry": list(mapping.values())}).to_csv(
            CACHE_DIR / "industry_map.csv", index=False, encoding="utf-8"
        )
    return mapping


def fetch_daily_dividend_calendar(date_str: str) -> pd.DataFrame:
    """百度股市通当日除权除息日历，覆盖 A 股与港股。"""
    d = compact_date(date_str)
    df = safe_call(f"分红日历-{date_str}", lambda: ak.stock_calendar_dividend_baidu(date=d), retries=1)
    if df.empty:
        return pd.DataFrame()
    out = pd.DataFrame({
        "market": df["交易所"].astype(str).str.upper().map({"SH": "A", "SZ": "A", "HK": "HK", "BJ": "A"}),
        "code": df.apply(lambda r: str(r["股票代码"]).zfill(5 if str(r["交易所"]).upper() == "HK" else 6), axis=1),
        "name": df["股票简称"].astype(str),
        "ex_date": df["除权日"].astype(str),
        "cash_text": df["分红"].fillna("-").astype(str),
        "stock_text": df["送股"].fillna("-").astype(str),
        "transfer_text": df["转增"].fillna("-").astype(str),
        "report_period": df["报告期"].astype(str),
        "source": "百度股市通分红日历(akshare)",
    })
    return out[out["market"].notna()].copy()


def fetch_a_dividend_periods(years_back: int = 7) -> pd.DataFrame:
    """按报告期批量拉取 A 股历年分红送配方案（含预案公告日、除权除息日）。"""
    now = datetime.now(CST)
    periods = []
    for y in range(now.year - years_back, now.year + 1):
        for md in ("0331", "0630", "0930", "1231"):
            period = f"{y}{md}"
            if period > compact_date(today_str()):
                continue
            periods.append(period)
    frames = []
    for period in periods:
        df = safe_call(f"A股分红方案-{period}", lambda p=period: ak.stock_fhps_em(date=p), retries=1)
        if df.empty:
            continue
        sub = pd.DataFrame({
            "market": "A",
            "code": df["代码"].astype(str).str.zfill(6),
            "name": df["名称"].astype(str),
            "report_period": period[:4] + "-" + period[4:6] + "-" + period[6:],
            "ann_date": pd.to_datetime(df["预案公告日"], errors="coerce").dt.strftime("%Y-%m-%d"),
            "ex_date": pd.to_datetime(df["除权除息日"], errors="coerce").dt.strftime("%Y-%m-%d"),
            "cash_per10": _num(df, "现金分红-现金分红比例"),
            "stock_div_per10": _num(df, "送转股份-送转总比例"),
            "progress": df["方案进度"].astype(str) if "方案进度" in df else "",
            "div_yield": _num(df, "现金分红-股息率"),
            "source": "东方财富分红送配(akshare)",
        })
        frames.append(sub)
        time.sleep(0.2)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def fetch_hk_dividend_history(codes: list[str], max_codes: int = 200) -> pd.DataFrame:
    """港股逐股派息历史（除净日、财政年度、分配类型）。控制请求数，避免触发限流。"""
    frames = []
    for code in codes[:max_codes]:
        df = safe_call(f"港股派息-{code}", lambda c=code: ak.stock_hk_dividend_payout_em(symbol=c), retries=0)
        if df.empty or "除净日" not in df.columns:
            continue
        ex = pd.to_datetime(df["除净日"], errors="coerce").dt.strftime("%Y-%m-%d")
        sub = pd.DataFrame({
            "market": "HK",
            "code": str(code).zfill(5),
            "name": "",
            "report_period": df["财政年度"].astype(str),
            "ann_date": pd.to_datetime(df["最新公告日期"], errors="coerce").dt.strftime("%Y-%m-%d"),
            "ex_date": ex,
            "cash_per10": pd.NA,
            "cash_text": df["分红方案"].astype(str),
            "progress": df["分配类型"].astype(str),
            "source": "东方财富港股派息(akshare)",
        })
        frames.append(sub[sub["ex_date"].notna()])
        time.sleep(0.08)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def fetch_notices(date_str: str) -> pd.DataFrame:
    df = safe_call(f"每日公告-{date_str}", lambda: ak.stock_notice_report(symbol="全部", date=compact_date(date_str)), retries=1)
    if df.empty:
        return pd.DataFrame()
    return df.rename(columns={"代码": "code", "名称": "name", "公告标题": "title", "公告类型": "notice_type", "公告日期": "ann_date", "网址": "url"})


def fetch_zt_pool(date_str: str) -> pd.DataFrame:
    return safe_call(f"涨停池-{date_str}", lambda: ak.stock_zt_pool_em(date=compact_date(date_str)), retries=1)


def fetch_strong_pool(date_str: str) -> pd.DataFrame:
    return safe_call(f"强势股池-{date_str}", lambda: ak.stock_zt_pool_strong_em(date=compact_date(date_str)), retries=1)


def fetch_lhb(date_str: str) -> pd.DataFrame:
    d = compact_date(date_str)
    return safe_call(f"龙虎榜-{date_str}", lambda: ak.stock_lhb_detail_em(start_date=d, end_date=d), retries=1)


def fetch_stock_news(code: str) -> pd.DataFrame:
    return safe_call(f"个股新闻-{code}", lambda: ak.stock_news_em(symbol=code), retries=0)


def fetch_global_news() -> pd.DataFrame:
    return safe_call("全球财经快讯", ak.stock_news_global_em, retries=1)


def fetch_kline(code: str, market: str, days: int = 30) -> pd.DataFrame:
    end = compact_date(today_str())
    start = compact_date((datetime.now(CST) - timedelta(days=days * 2)).strftime("%Y-%m-%d"))
    if market == "A":
        return safe_call(f"A股K线-{code}", lambda: ak.stock_zh_a_hist_em(
            symbol=code, period="daily", start_date=start, end_date=end, adjust=""
        ), retries=0)
    return safe_call(f"港股K线-{code}", lambda: ak.stock_hk_hist_em(
        symbol=code, period="daily", start_date=start, end_date=end, adjust=""
    ), retries=0)

