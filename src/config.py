"""全局配置：路径、市场范围、口径参数。"""
from pathlib import Path
from datetime import datetime, timezone, timedelta

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
REPORT_DIR = ROOT / "reports"
LOG_DIR = ROOT / "logs"
CACHE_DIR = DATA_DIR / "cache"
SQLITE_PATH = DATA_DIR / "kb.sqlite3"

for _d in (DATA_DIR, REPORT_DIR, LOG_DIR, CACHE_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# 范围：沪深A股 + 港股（用户确认）
MARKETS = ("A", "HK")
TOP_N = 100

# 分红预测判定口径
PREDICTION_WINDOW_DAYS = 7      # 预测日 ±7 天窗口内出现真实除权除息日 = 命中
PREDICTION_NORMAL_DAYS = 3      # ±3 天 = 正常；±4~7 天 = 轻微偏差；超窗/未派息 = 异常
HISTORY_YEARS = 6               # 回溯 6 年历史分红用于建立对应关系与预测
REPORT_PERIODS_BACK = 8         # 拉取最近 8 个报告期的分红方案

# 归因引擎限制（控制请求量与积分/时间消耗）
NEWS_TOP_N = 15                 # 仅对涨幅前 15 名 A 股抓取个股新闻
KLINE_TOP_N = 20                # 仅对涨幅前 20 名抓取近 30 日 K 线做量价核验

CST = timezone(timedelta(hours=8))


def today_str() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d")


def now_str() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")


def compact_date(d: str) -> str:
    return d.replace("-", "")


def last_trade_date_hint() -> str:
    """给定日期若为周末，回退到周五（仅用于接口参数；真实交易日以行情数据为准）。"""
    dt = datetime.now(CST)
    while dt.weekday() >= 5:
        dt -= timedelta(days=1)
    return dt.strftime("%Y-%m-%d")
