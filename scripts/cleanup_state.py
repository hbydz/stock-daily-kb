#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性清洗：对 data/*.csv 知识库状态文件按业务键去重（保留最新 updated_at 的行）。

背景：--no-sqlite 模式（GitHub Actions）下，ex_date 为空的分红方案行
（如「股东大会决议通过」）以 NULL 主键反复 upsert，CSV 状态会随运行次数累积重复。
db.export_state_csvs / db.load_state_csvs 已加入同样的去重逻辑，本脚本处理历史存量。

用法：
  python scripts/cleanup_state.py --dry-run   # 只统计不写文件
  python scripts/cleanup_state.py             # 去重并写回
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import pandas as pd  # noqa: E402
import db  # noqa: E402


def main():
    dry = "--dry-run" in sys.argv
    total_removed = 0
    for filename in db._DEDUPE_KEYS:
        path = ROOT / "data" / filename
        if not path.exists():
            continue
        raw = pd.read_csv(path, dtype=str)
        ded = db.dedupe_state_df(filename, raw)
        removed = len(raw) - len(ded)
        total_removed += removed
        print(f"{filename:22s} {len(raw):6d} -> {len(ded):6d}  (-{removed})")
        if not dry and removed:
            ded.to_csv(path, index=False, encoding="utf-8")
    print(("DRY-RUN 共可删除重复行: " if dry else "已清理重复行: ") + str(total_removed))


if __name__ == "__main__":
    main()
