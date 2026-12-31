# 每日股票个人知识库（stock-daily-kb）

基于 GitHub 开源项目 **akfamily/akshare** 的每日自动化投研知识库：仅覆盖 **沪深A股**，每天自动生成可检索日报，并把预测与核验结果沉淀为结构化历史。

## 五项核心产出

| 模块 | 内容 | 数据来源（akshare 封装） |
|---|---|---|
| 1. 标的概况 | 涨跌家数、广度、涨跌停、成交额、主要指数、行业板块、市值分层 | 腾讯行情 `stock_zh_a_spot_tx`、新浪指数、东财/新浪行业板块 |
| 2. 每日分红 | 当日除权除息标的（沪深A股）、每只标的往年分红日期与报告期对应、公告→除息中位间隔 | 百度股市通分红日历 `stock_calendar_dividend_baidu`、东财分红送配 `stock_fhps_em` |
| 3. 分红预测与核验 | 去年分红、今年尚未分红标的的除息日预测；**首次生成即冻结不回改**；每日核验并统计命中率/正常率/平均偏差 | 历史分红库 + 每日分红日历 |
| 4. 涨幅前100归因 | 沪深A股涨幅前100；给出「证据摘要 + 归因分类 + 置信度」，无证据明确标注「未识别明确催化」 | 东财公告 `stock_notice_report`、涨停池/强势股池、龙虎榜、个股新闻、全球快讯、腾讯/新浪量价 |
| 5. 招投标结果与政策/法规影响 | 当日上市公司中标/预中标/重大合同公告（含原文链接与金额摘录）；中央新闻对应政策/法规议题，映射到受影响行业板块与涨幅前100个股响应 | 东财公告大全、央视《新闻联播》`alternative_news_cctv`、财联社电报 `stock_news_global_cls`、东财财经政策 `stock_news_cjzc_em` |

> 所有数字与归因均来自公开接口，不编造数据、不臆造上涨原因；无数据覆盖时明确标注边界。

## 交互式投研工作台

`reports/workbench.html` 是每日自动刷新的单页工作台，双击即可离线打开（无需服务器、无需 npm、零 LLM 调用）：

- 左侧导航 6 个视图：总览驾驶舱、标的概况、分红日历、预测核验、涨幅前100、招投标与政策
- KPI 指标卡 + ECharts 交互图表（市场宽度环形图、行业板块涨跌、市值分层、分红月度分布、回测命中率）
- 全表支持关键词筛选、分类下拉、列排序、分页、CSV 导出；涨幅前 100 与当日分红可点开右侧抽屉查看逐条证据与原文链接
- 红涨绿跌（A股习惯），¥ 计价，窄屏自动折叠侧栏

**GitHub 开源方案选型**（对照多个同类项目后的取舍）：

| 方向 | 代表仓库 | 结论 |
|---|---|---|
| 数据层 | `akfamily/akshare` | ✅ 已在用，继续作为唯一数据源 |
| 图表/UI 组件 | `apache/echarts` 5.5.1（Apache-2.0） | ✅ 采用，本地化到 `vendor/echarts.min.js`，离线零 CDN；参考 `runify-dev/agent-sandbox` 的 `/build-dashboard` 布局范式（KPI + 图表 + 筛选 + 排序明细表 + 内嵌 JSON）与 `yuzhaopeng-up/fintech-h5-demos` 的零依赖单页思路 |
| 全栈投研工作台 | `simonlin1212/Vibe-Research`、`ArvinLovegood/go-stock`、`deancyl/alphaplus` | ⏸ 暂不整包引入：体量大（Node/Go/Electron/Wails 栈、百 MB 安装包），且会推翻现有 5 项分析与历史预测资产；可作为后续扩展参考 |

### 工作台入口与刷新
`python src/run_daily.py` 在生成日报的同时自动重建 `reports/workbench.html`；`reports/index.html` 顶部也有直达链接。

## 预测与核验口径

- 候选：上一年有除权除息、当年截至今日尚未除权除息、且仍在活跃上市清单中的标的。
- 方法：以最近一次除权除息日的月日为基准顺延至目标年度，仅按工作日顺延（未扣法定节假日）；该规则在 2024/2025 历史回测中命中率优于报告期间隔法。
- 冻结：以 `(market, code, target_year)` 唯一键首次写入 `predictions`，此后**绝不回改预测日期**，保证正确率可审计。
- 判定：预测日 ±7 天内出现真实除息日 = **命中**；其中 ±3 天 = **正常**；4~7 天 = **轻微偏差**；超窗未派息 = **未命中（异常）**。
- 置信度：近 5 年除息日序贯标准偏差 ≤7 天 = 高，≤20 天 = 中，其余 = 低。

## 目录结构

```
stock-daily-kb/
  src/
    config.py      路径、市场范围、判定参数
    db.py          SQLite 知识库 + CSV 状态导入导出
    fetch.py       akshare 多源取数与降级
    analysis.py    五项分析引擎
    report.py      Markdown / HTML / 索引页生成
    workbench.py   交互式投研工作台生成器（内嵌 JSON + 本地 ECharts）
    paper_trade.py 10万元知识库信号模拟盘（建仓/每日核算/持久化/亏损归因/HTML报告）
    run_daily.py   每日主入口
    deep_deliverables.py  逐股证据核查 / 预测核验Excel / 分红时间表Excel + HTML总览
  vendor/
    echarts.min.js Apache ECharts 5.5.1（GitHub 开源，离线图表库）
  data/
    kb.sqlite3     本地全量知识库（gitignore）
    dividends.csv / predictions.csv / daily_summary.csv / top_movers.csv / bid_results.csv / policy_impacts.csv  # GitHub 持久化状态
    paper_trade.json / paper_trade_daily.csv / paper_trade_holdings.csv / paper_trade_trades.csv / paper_trade_attribution.json
    cache/industry_map.csv
  reports/
    YYYY-MM-DD.md / YYYY-MM-DD.html / index.html / workbench.html / paper_trade.html / paper_trade.md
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
python src/deep_deliverables.py         # 生成逐股证据核查、预测核验、分红时间表 Excel 与 HTML 总览
```

## 10 万元模拟投资 · 每日核算与亏损归因

- **每天自动核算**：`run_daily.py` 在生成日报后自动调用 `paper_trade.settle(date_str, quotes)`，按知识库当日行情结算现金、持仓市值、当日/累计盈亏、最大回撤与基准超额；结果追加到 `data/paper_trade_daily.csv` 与 `data/paper_trade_holdings.csv`，并刷新 `reports/paper_trade.html`（每天看这个页面即可）与 `reports/paper_trade.md`。
- **每天查看入口**：`reports/paper_trade.html`；也可从 `reports/index.html` 顶部链接进入。
- **建仓规则（固定、不回改）**：从当日知识库 `top_movers.csv` / `bid_results.csv` / `policy_impacts.csv` 提取三组信号——A 高置信「涨停/连板资金驱动」前 6；B 公司事件催化 1 + 中标公告涨幅最高 1；C 政策议题映射提及频次前 2；剔除 ST 与 100 股成本超 12,000 元标的；每只目标 10,000 元按 100 股整手向下取整，剩余留现金。费用假设：买入佣金 max(0.025%, 5 元)+过户费 0.001%，卖出另加印花税 0.05%。
- **亏损归因**：建仓日自动运行 `paper_trade.run_attribution()`，用真实历史日线计算持仓篮子 60 日压力测试（β、波动率、相关性、上下行捕获、最大回撤）、涨停追高次日效应与知识库信息兑现率，结果保存在 `data/paper_trade_attribution.json` 并展示在报告中。
- **手动命令**：`python src/paper_trade.py --init 2026-12-28 --attribute 2026-12-28`（重建建仓与归因）、`python src/paper_trade.py --settle YYYY-MM-DD`（单日核算）。
- **参考的 GitHub 开源方案**：[wubingle-crypto/ashare-quant-toolkit](https://github.com/wubingle-crypto/ashare-quant-toolkit)（账户/持仓/交易/净值 + 日终结算 + HTML 研报）、[Zhaolong666520/a-share-quant-lab](https://github.com/Zhaolong666520/a-share-quant-lab)（整手/费用/现金逐日对账与拒绝未来函数）、[akfamily/AKQuant](https://github.com/akfamily/akquant)（A 股费用与基准对比）、[zhiaozhou/Brinson-Attribution](https://github.com/zhiaozhou/Brinson-Attribution)（收益贡献拆解）。

## Windows 开机自启 + 每日定时

双击运行 `scripts/setup_windows_task.bat`，会：
1. 把 `launch_daily.bat` 复制到当前用户的「启动」文件夹（开机自动跑一次）；
2. 注册 Windows 计划任务 `StockDailyKB`，每天 16:35 收盘后运行；
3. 两处均使用 `data/last_run_date.txt` 做「每日只跑一次」保护，不会重复入库。

注销开机自启：删除 `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\StockDailyKB.bat`；删除定时任务：`schtasks /Delete /TN StockDailyKB /F`。

## GitHub 仓库与 Actions（已上线）

- 仓库：https://github.com/hbydz/stock-daily-kb
- 在线工作台（GitHub Pages，来源 main 分支 `/docs`）：https://hbydz.github.io/stock-daily-kb/
- 每个交易日北京时间 16:30（UTC 08:30）由 GitHub Actions 运行 `python src/run_daily.py --no-sqlite`，自动提交 `data/*.csv`、`data/*.json`、`reports/**`，并把 `reports/` 用 rsync 同步到 `docs/` 后发布
- `push` 到 main 或手动 `workflow_dispatch` 也会触发一次运行
- 数据整理：`python scripts/cleanup_state.py --dry-run` 可检查状态 CSV 的业务键重复；`db.export_state_csvs` / `db.load_state_csvs` 已内置去重（保留最新 `updated_at` 行）

## 数据覆盖边界

- 仅覆盖沪深A股（代码 60/00/30/68 开头），不含港股、北交所与 B 股；分红历史按报告期全量拉取，覆盖完整。
- 预测仅做工作日顺延，未内置交易所节假日日历，法定假期前后可能产生 1~3 天偏差，核验模块会如实记录。

---

**免责声明**：以上内容基于公开数据和量化分析，仅供参考，不构成投资建议。市场有风险，投资需谨慎。任何投资决策应结合个人风险承受能力、资金状况和投资目标独立判断，必要时咨询持牌专业机构。过往表现不预示未来收益。
