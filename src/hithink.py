#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同花顺金融数据（fuyao.aicubes.cn）轻量客户端。

环境变量：HITHINK_FINANCE_API_KEY（也可写入本地 .env，已 gitignore）
文档：https://github.com/Hithink-Tech-Org/Financial-API

用法：
  python src/hithink.py snapshot 600519.SH
  python src/hithink.py limit-up 2026-12-31
  python src/hithink.py ladder
"""
from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = "https://fuyao.aicubes.cn"
BJ = timezone(timedelta(hours=8))


def _load_env():
    key = os.environ.get("HITHINK_FINANCE_API_KEY")
    if key:
        return key
    env = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if os.path.exists(env):
        for line in open(env, encoding="utf-8"):
            if line.startswith("HITHINK_FINANCE_API_KEY="):
                return line.split("=", 1)[1].strip()
    return ""


def available() -> bool:
    return bool(_load_env())


def get(path: str, params: dict | None = None):
    key = _load_env()
    if not key:
        raise RuntimeError("HITHINK_FINANCE_API_KEY 未配置")
    url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"X-api-key": key, "User-Agent": "stock-daily-kb/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    if data.get("code") != 0:
        raise RuntimeError(f"Hithink API error code={data.get('code')} {data.get('message')}")
    return data.get("data") or {}


def snapshot(thscodes: str):
    return get("/api/a-share/prices/snapshot", {"thscodes": thscodes})


def limit_up_pool(date_str: str, page: int = 1, size: int = 100):
    """date_str: YYYY-MM-DD（返回该交易日涨停/连板池，含涨停原因 limit_up_reason）"""
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=BJ)
    date_ms = int(dt.timestamp() * 1000)
    return get("/api/a-share/special-data/limit-up-pool", {"date_ms": date_ms, "page": page, "size": size})


def limit_up_ladder():
    return get("/api/a-share/special-data/limit-up-ladder")


def _main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "snapshot" and len(sys.argv) > 2:
        print(json.dumps(snapshot(sys.argv[2]), ensure_ascii=False, indent=1)[:1500])
    elif cmd == "limit-up" and len(sys.argv) > 2:
        d = limit_up_pool(sys.argv[2], size=int(sys.argv[3]) if len(sys.argv) > 3 else 5)
        print("total", (d.get("pagination") or {}).get("total"))
        for it in (d.get("item") or [])[:10]:
            print(it.get("ticker"), it.get("name"), it.get("continue_day_text"), "|", it.get("limit_up_reason"))
    elif cmd == "ladder":
        d = limit_up_ladder()
        print("dates", (d.get("window") or {}).get("date_list", [])[:3], "keys", list(d.keys()))
    else:
        print(__doc__)


if __name__ == "__main__":
    _main()
