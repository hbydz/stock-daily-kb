# 每日股票个人知识库（stock-daily-kb）

基于 GitHub 开源项目 **akfamily/akshare** 的每日自动化投研知识库：覆盖 **沪深A股 + 港股**，每天自动生成可检索日报，并把预测与核验结果沉淀为结构化历史。

## 四项核心产出

| 模块 | 内容 | 数据来源（akshare 封装） |
|---|---|---|
| 1. 标的概况 | 涨跌家数、广度、涨跌停、成交额、主要指数、行业板块、市值分层 | 腾讯行情 `stock_zh_a_spot_tx`、新浪港股 `stock_hk_spot_sina`、新浪指数、东财/新浪行业板块 |
| 2. 每日分红 | 当日除权除息/除净标的（A股+港股）、每只标的往年分红日期与报告期对应、公告→除息中位间隔 | 百度股市通分红日历 `stock_calendar_dividend_baidu`、东财分红送配 `stock_fhps_em`、港股派息 `stock_hk_dividend_payout_em` |
| 3. 分红预测与核验 | 去年分红、今年尚未分红标的的除息日预测；**首次生成即冻结不回改**；每日核验并统计命中率/正常率/平均偏差 | 历史分红库 + 每日分红日历 |
| 4. 涨幅前100归因 | A股、港股各取涨幅前100；给出「证据摘要 + 归因分类 + 置信度」，无证据明确标注「未识别明确催化」 | 东财公告 `stock_notice_report`、涨停池/强势股池、龙虎榜、个股新闻、全球快讯、腾讯/新浪量价 |

> 所有数字与归因均来自公开接口，不编造数据、不臆造上涨原因；无数据覆盖时明确标注边界。

## 预测与核验口径

- 候选：上一年有除权除息、当年截至今日尚未除权除息、且仍在活跃上市清单中的标的。
- 方法：按同一分红类型（年报/中报/三季报/港股年度或中期），取历史「报告期末 → 除权除息日」间隔的中位数，推算目标年度日期，仅按工作日顺延（未扣法定节假日）。
- 冻结：以 `(market, code, target_year)` 唯一键首次写入 `predictions`，此后**绝不回改预测日期**，保证正确率可审计。
- 判定：预测日 ±7 天内出现真实除息日 = **命中**；其中 ±3 天 = **正常**；4~7 天 = **轻微偏差**；超窗未派息 = **未命中（异常）**。
- 置信度：历史间隔标准偏差 ≤7 天 = 高，≤20 天 = 中，其余 = 低（至少 2 次同类型历史样本才生成预测）。

## 目录结构

```
stock-daily-kb/
  src/
    config.py      路径、市场范围、判定参数
    db.py          SQLite 知识库 + CSV 状态导入导出
    fetch.py       akshare 多源取数与降级
    analysis.py    四项分析引擎
    report.py      Markdown / HTML / 索引页生成
    run_daily.py   每日主入口
  data/
    kb.sqlite3     本地全量知识库（gitignore）
    dividends.csv / predictions.csv / daily_summary.csv / top_movers.csv  # GitHub 持久化状态
    cache/industry_map.csv
  reports/
    YYYY-MM-DD.md / YYYY-MM-DD.html / index.html
  scripts/
    launch_daily.bat          启动器（内置每日只跑一次保护）
    setup_windows_task.bat    安装开机自启 + 每日 16:35 定时任务
  .github/workflows/daily.yml GitHub Actions 每日 16:30（北京时间）运行并回写仓库
```

## 运行

```bash
pip install -r requirements.txt
python src/run_daily.py                 # 正常运行
python src/run_daily.py --once-per-day  # 开机自启/定时任务（当天已跑则跳过）
python src/run_daily.py --force         # 强制重跑
python src/run_daily.py --no-sqlite     # GitHub Actions 模式（仅用 CSV 状态）
```

## Windows 开机自启 + 每日定时

双击运行 `scripts/setup_windows_task.bat`，会：
1. 把 `launch_daily.bat` 复制到当前用户的「启动」文件夹（开机自动跑一次）；
2. 注册 Windows 计划任务 `StockDailyKB`，每天 16:35 收盘后运行；
3. 两处均使用 `data/last_run_date.txt` 做「每日只跑一次」保护，不会重复入库。

注销开机自启：删除 `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\StockDailyKB.bat`；删除定时任务：`schtasks /Delete /TN StockDailyKB /F`。

## GitHub 仓库与 Actions

1. 在 GitHub 新建空仓库（例如 `stock-daily-kb`）。
2. 本地执行：
   ```bash
   git init
   git add .
   git commit -m "init: daily stock knowledge base"
   git branch -M main
   git remote add origin https://github.com/<你的用户名>/stock-daily-kb.git
   git push -u origin main
   ```
3. 推送后 Actions 工作流自动生效：每个交易日北京时间 16:30 运行，自动把 `data/*.csv` 与 `reports/**` 提交回仓库；也支持在 Actions 页面手动 `Run workflow`。

> 鉴权：GitHub 网页端推送可使用 Personal Access Token（repo 权限）；Actions 使用仓库自带 `GITHUB_TOKEN`，无需额外配置密钥。

## 数据覆盖边界

- A股分红历史按报告期全量拉取，覆盖完整；港股逐股派息历史按成交额前 N 只 + 每日日历增量回补，小市值港股覆盖随时间累积。
- 港股无涨跌停、无 A 股意义上的龙虎榜与逐股公告接口，归因以量价、跳空、全球快讯为主，已在报告中标注。
- 预测仅做工作日顺延，未内置交易所节假日日历，法定假期前后可能产生 1~3 天偏差，核验模块会如实记录。

---

**免责声明**：以上内容基于公开数据和量化分析，仅供参考，不构成投资建议。市场有风险，投资需谨慎。任何投资决策应结合个人风险承受能力、资金状况和投资目标独立判断，必要时咨询持牌专业机构。过往表现不预示未来收益。
