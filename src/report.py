"""生成个人知识库日报：Markdown（沉淀到资料库）+ HTML（本地/GitHub 阅读）+ 索引页。"""
import html
import math
from pathlib import Path

from config import REPORT_DIR, now_str, PREDICTION_NORMAL_DAYS, PREDICTION_WINDOW_DAYS


def _esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


def _pct(v, digits=2) -> str:
    try:
        f = float(v)
        if math.isnan(f):
            return "-"
        return f"{f:+.{digits}f}%"
    except Exception:  # noqa: BLE001
        return "-"


def _cls(v) -> str:
    try:
        f = float(v)
        if math.isnan(f):
            return "flat"
        return "up" if f > 0 else ("down" if f < 0 else "flat")
    except Exception:  # noqa: BLE001
        return "flat"


def _md_table(headers: list[str], rows: list[list]) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    for row in rows:
        out.append("| " + " | ".join(str(x).replace("|", "／").replace("\n", " ") for x in row) + " |")
    return "\n".join(out)


def _extra_html(extra: dict) -> str:
    bid_rows = "".join(
        f"""<tr><td class="mono">{_esc(r['code'])}</td><td>{_esc(r['name'])}</td>
        <td>{_esc(r['bid_type'])}</td><td>{_esc(r['amount_text'])}</td><td>{_esc(r['industry'])}</td>
        <td class="{_cls(r['pct_chg'])}">{_pct(r['pct_chg'])}</td>
        <td class="small">{_esc(r['title'])}</td>
        <td>{f"<a href='{_esc(r['url'])}' target='_blank'>原文</a>" if r['url'] else '-'}</td></tr>"""
        for r in extra.get("bid_records", [])
    ) or "<tr><td colspan='8'>当日暂无招投标结果类公告</td></tr>"
    pol_rows = "".join(
        f"""<tr><td>{_esc(r['policy'])}</td><td>{_esc(r['law'])}</td><td>{_esc(r['authority'])}</td>
        <td>{_esc(r['direction'])}</td><td>{_esc(r['industries'])}</td><td class="small">{_esc(r['impact'])}</td>
        <td class="small">{_esc(r['sector_reaction'])}</td><td class="small">{_esc(r['stock_reaction'])}</td>
        <td>{_esc(r['source'])}</td><td class="small">{_esc(r['excerpt'][:160])}</td></tr>"""
        for r in extra.get("policy_records", [])
    ) or "<tr><td colspan='10'>当日中央新闻未命中预设政策/法规关键词</td></tr>"
    return f"""<h2>五、招投标结果与中央新闻对应政策/法规影响</h2>
<p class="src">{_esc(extra['narrative'])}</p>
<h3>5.1 当日招投标结果（上市公司公告）</h3>
<div class="scroll"><table><thead><tr><th>代码</th><th>名称</th><th>类型</th><th>金额</th><th>所属行业</th>
<th>当日涨跌</th><th>公告标题</th><th>原文</th></tr></thead><tbody>{bid_rows}</tbody></table></div>
<h3>5.2 中央新闻对应政策/法规与行业影响</h3>
<div class="scroll"><table><thead><tr><th>政策议题</th><th>对应法规/文件</th><th>机构</th><th>影响方向</th>
<th>关联行业</th><th>影响逻辑</th><th>板块当日表现</th><th>涨幅前100响应</th><th>来源</th><th>原文摘录</th>
</tr></thead><tbody>{pol_rows}</tbody></table></div>"""


def build_markdown(date_str: str, ov: dict, div: dict, pred: dict, top: dict,
                   notices_count: int, sources: list[str], extra: dict | None = None) -> str:
    lines = [f"# 每日股票个人知识库 · {date_str}", "",
             f"> 生成时间：{now_str()}（北京时间）｜范围：沪深A股｜数据源：GitHub 开源库 akshare", ""]
    lines.append("## TL;DR 结论速览")
    lines.append("")
    for m in ("A",):
        o = ov.get(m, {})
        if o.get("available"):
            lines.append(f"- **沪深A股**：覆盖 {o['total']:,} 只，上涨占比 {o['breadth']:.1f}%，"
                         f"平均 {_pct(o['mean_pct'])}，成交 {o['amount_yi']:,.1f} 亿元，涨停 {o['limit_up']} 只。")
    lines.append(f"- **当日分红**：{div['narrative']}")
    lines.append(f"- **预测核验**：{pred['narrative']}")
    lines.append(f"- **涨幅前100归因**：{top['narrative']}")
    if extra:
        lines.append(f"- **招投标与政策影响**：{extra['narrative']}")
    lines.append("")

    lines.append("## 一、上市公司标的概况")
    lines.append("")
    for m in ("A",):
        o = ov.get(m, {})
        if not o.get("available"):
            lines.append("### 沪深A股：数据源暂不可用，本日不生成推断。")
            continue
        lines.append("### 沪深A股")
        lines.append("")
        lines.append(o["narrative"])
        lines.append("")
        if o["indices"]:
            lines.append("**主要指数**（来源：新浪指数快照，时点：" + date_str + "）")
            lines.append("")
            lines.append(_md_table(["指数", "点位", "涨跌幅"], [
                [r["name"], _esc(r.get("price", "-")), _pct(r.get("pct_chg"))] for r in o["indices"]]))
            lines.append("")
        if o["sectors"]:
            lines.append("**行业板块领涨前 8**（来源：东财/新浪行业板块，" + date_str + "）")
            lines.append("")
            lines.append(_md_table(["板块", "涨跌幅", "来源"], [
                [r["sector"], _pct(r.get("pct_chg")), r.get("source", "")] for r in o["sectors"]]))
            lines.append("")
        if o["mv_groups"]:
            lines.append("**市值分层表现**")
            lines.append("")
            lines.append(_md_table(["分层", "标的数", "平均涨跌幅"], [
                [g["group"], g["count"], _pct(g["mean_pct"])] for g in o["mv_groups"]]))
            lines.append("")
        lines.append("**成交额前 10**")
        lines.append("")
        lines.append(_md_table(["代码", "名称", "涨跌幅", "成交额(亿)"], [
            [r["code"], r["name"], _pct(r.get("pct_chg")),
             f"{float(r.get('amount') or 0)/1e8:.2f}"] for r in o["turnover_leaders"]]))
        lines.append("")

    lines.append("## 二、当日分红统计与历年分红日期对应关系")
    lines.append("")
    lines.append(div["narrative"])
    lines.append("")
    lines.append("> 口径：以「除权除息日」为当日实际分红标的；每只标的列出往年除权日与对应报告期，"
                 "并统计「预案公告日 → 除权除息日」中位间隔。来源：百度股市通分红日历 + 东方财富分红送配（akshare）。")
    lines.append("")
    rows = []
    for r in div["records"]:
        hist = "；".join([f"{h['year']}:{h['ex_dates']}({h['periods']})" for h in r["history"][:5]]) or "历史库暂无记录"
        rows.append([r["market"], r["code"], r["name"], r["cash"], r["report_period"],
                     str(r["median_ann_to_ex_days"] or "-"), hist])
    lines.append(_md_table(["市场", "代码", "名称", "分红(每10股/每股)", "报告期/除权日", "公告→除息中位天数", "历年分红日期对应关系"], rows))
    lines.append("")
    if div["period_map"]:
        lines.append("**报告期类型 → 除权除息月份分布（全市场统计）**")
        lines.append("")
        lines.append(_md_table(["分红类型", "样本次数", "集中月份", "公告→除息中位天数"], [
            [p["period_type"], p["count"], p["top_months"], p["median_lag_days"] or "-"] for p in div["period_map"]]))
        lines.append("")

    lines.append("## 三、去年分红、今年未分红：预测日期与正确率核验")
    lines.append("")
    lines.append(pred["narrative"])
    lines.append("")
    lines.append(f"> 判定规则：预测首次生成即冻结保存；预测日 ±{PREDICTION_WINDOW_DAYS} 天内出现真实除权除息日 = 命中，"
                 f"其中 ±{PREDICTION_NORMAL_DAYS} 天 = 正常，±4~{PREDICTION_WINDOW_DAYS} 天 = 轻微偏差，超窗未派息 = 未命中(异常)。")
    lines.append("")
    lines.append(_md_table(["指标", "数值"], [
        ["累计冻结预测", pred["total"]], ["本次新增预测", pred["new_count"]],
        ["今日核验条数", pred["evaluated_today"]], ["待核验", pred["pending"]],
        ["已到核验窗口", pred["resolved"]], ["命中数", pred["hit"]],
        ["命中率(±7天)", f"{pred['hit_rate']}%" if pred["hit_rate"] is not None else "-"],
        ["正常率(±3天)", f"{pred['normal_rate']}%" if pred["normal_rate"] is not None else "-"],
        ["平均绝对偏差", f"{pred['mae_days']} 天" if pred["mae_days"] is not None else "-"],
    ]))
    lines.append("")
    bt = pred.get("backtest", {})
    if bt.get("years"):
        lines.append("**同规则历史回测（无未来函数，用于即时评估预测方法准确率）**")
        lines.append("")
        lines.append(_md_table(["预测年度", "候选数", "命中数(±7天)", "命中率", "正常数(±3天)", "正常率", "命中样本平均绝对偏差"], [
            [b["year"], b["candidates"], b["hit"],
             f"{b['hit_rate']}%" if b["hit_rate"] is not None else "-", b["normal"],
             f"{b['normal_rate']}%" if b["normal_rate"] is not None else "-",
             f"{b['mae_days']} 天" if b["mae_days"] is not None else "-"] for b in bt["years"]]))
        lines.append("")
    if pred["by_confidence"]:
        lines.append("**按预测置信度分组**")
        lines.append("")
        lines.append(_md_table(["置信度", "已核验", "命中率", "正常率"], [
            [b["confidence"], b["total"], f"{b['hit_rate']}%", f"{b['normal_rate']}%"] for b in pred["by_confidence"]]))
        lines.append("")
    if pred["recent_results"]:
        lines.append("**最近核验明细（最新 15 条）**")
        lines.append("")
        lines.append(_md_table(["市场", "代码", "名称", "预测除息日", "实际除息日", "偏差(天)", "判定"], [
            [r["market"], r["code"], r["name"], r["predicted_ex_date"], r["actual_ex_date"] or "-",
             str(r["delta_days"] if r["delta_days"] is not None else "-"), r["result"]]
            for r in pred["recent_results"]]))
        lines.append("")
    if pred["upcoming"]:
        lines.append("**未来 30 条待核验预测**")
        lines.append("")
        lines.append(_md_table(["市场", "代码", "名称", "预测除息日", "置信度", "依据"], [
            [r["market"], r["code"], r["name"], r["predicted_ex_date"], r["confidence"], r["basis"]]
            for r in pred["upcoming"]]))
        lines.append("")

    for m in ("A",):
        rows_m = top.get(m, [])
        lines.append("## 四、当日涨幅前 100 名及上涨原因 · 沪深A股")
        lines.append("")
        lines.append(f"> 共 {len(rows_m)} 只；归因依据：当日公告（{notices_count} 条）、涨停池/强势股池、龙虎榜、量价特征，"
                     "无明确证据时标注「未识别明确催化」，不臆造原因。")
        lines.append("")
        lines.append(_md_table(["#", "代码", "名称", "涨跌幅", "归因分类", "置信度", "证据摘要"], [
            [r["rank"], r["code"], r["name"], _pct(r["pct_chg"]),
             r["reason_cat"], r["confidence"], r["reason"]] for r in rows_m]))
        lines.append("")

    if extra:
        lines.append("## 五、招投标结果与中央新闻对应政策/法规影响")
        lines.append("")
        lines.append(extra["narrative"])
        lines.append("")
        lines.append("### 5.1 当日招投标结果（上市公司公告）")
        lines.append("")
        lines.append("> 口径：筛选东财当日公告中标题含「中标/预中标/中选/招标结果/成交结果/重大合同/采购合同/框架协议」的沪深A股标的；"
                     "金额仅在标题明示时摘录，其余标注以公告正文为准，不臆造金额。")
        lines.append("")
        bid_rows = [[r["code"], r["name"], r["bid_type"], r["amount_text"], r["industry"],
                     _pct(r["pct_chg"]), r["title"], r["url"]] for r in extra["bid_records"]]
        lines.append(_md_table(["代码", "名称", "类型", "金额", "所属行业", "当日涨跌", "公告标题", "原文链接"], bid_rows or [["-", "当日暂无招投标结果类公告", "-", "-", "-", "-", "-", "-"]]))
        lines.append("")
        lines.append("### 5.2 中央新闻对应政策/法规与行业影响")
        lines.append("")
        lines.append("> 口径：以央视《新闻联播》全文为主，辅以财联社电报与东财财经政策；仅在原文命中政策/法规关键词时输出，"
                     "并核对当日行业板块与涨幅前100个股的实际响应。影响方向为规则化推断，非投资建议。")
        lines.append("")
        pol_rows = [[r["policy"], r["law"], r["authority"], r["direction"], r["industries"],
                     r["impact"], r["sector_reaction"], r["stock_reaction"], r["source"], r["excerpt"][:140]]
                    for r in extra["policy_records"]]
        lines.append(_md_table(["政策议题", "对应法规/文件", "机构", "影响方向", "关联行业", "影响逻辑", "板块当日表现", "涨幅前100响应", "来源", "原文摘录"],
                               pol_rows or [["当日中央新闻未命中预设政策/法规关键词", "-", "-", "-", "-", "-", "-", "-", "-", "-"]]))
        lines.append("")

    lines.append("## 数据来源与免责声明")
    lines.append("")
    lines.append("数据源：" + "；".join(sources) + "。所有行情与分红数据均来自公开接口，时点为 " + date_str + "。")
    lines.append("")
    lines.append("**免责声明**：以上内容基于公开数据和量化分析，仅供参考，不构成投资建议。市场有风险，投资需谨慎。"
                 "任何投资决策应结合个人风险承受能力、资金状况和投资目标独立判断，必要时咨询持牌专业机构。过往表现不预示未来收益。")
    return "\n".join(lines)


def build_html(date_str: str, ov: dict, div: dict, pred: dict, top: dict, sources: list[str],
               extra: dict | None = None) -> str:
    cards = []
    for m in ("A",):
        o = ov.get(m, {})
        if not o.get("available"):
            continue
        cards.append(f"""<div class="card">
          <div class="card-t">沪深A股标的概况</div>
          <div class="kpi"><span class="{_cls(o['mean_pct'])}">{_pct(o['mean_pct'])}</span><small>平均涨跌幅</small></div>
          <div class="meta">覆盖 {o['total']:,} 只 · 上涨 {o['breadth']:.1f}% · 涨/跌 {o['up']}/{o['down']} · 成交 {o['amount_yi']:,.1f} 亿元</div>
        </div>""")
    cards.append(f"""<div class="card">
      <div class="card-t">当日分红（除权除息）</div>
      <div class="kpi"><span>{div['a_count']}</span><small>只标的</small></div>
      <div class="meta">沪深A股 {div['a_count']} · 可关联历史 {sum(1 for r in div['records'] if r['history_years']>0)} 只</div>
    </div>""")
    cards.append(f"""<div class="card">
      <div class="card-t">分红预测核验</div>
      <div class="kpi"><span>{'%.1f%%' % pred['hit_rate'] if pred['hit_rate'] is not None else '-'}</span><small>命中率(±{PREDICTION_WINDOW_DAYS}天)</small></div>
      <div class="meta">累计 {pred['total']} 条 · 已核验 {pred['resolved']} · 待核验 {pred['pending']} · 正常率 {'%.1f%%' % pred['normal_rate'] if pred['normal_rate'] is not None else '-'}</div>
    </div>""")
    if extra:
        cards.append(f"""<div class="card">
          <div class="card-t">招投标结果 / 政策法规</div>
          <div class="kpi"><span>{extra['bid_count']} / {extra['policy_count']}</span><small>中标公告 / 政策议题</small></div>
          <div class="meta">中央新闻 {extra['news_count']} 条（联播 {extra['cctv_count']} 条）</div>
        </div>""")

    # 行业板块横向条形图（纯 CSS，离线可用，无 JS 语法风险）
    sec_html = ""
    oa = ov.get("A", {})
    if oa.get("sectors"):
        mx = max(abs(float(s.get("pct_chg") or 0)) for s in oa["sectors"]) or 1
        bars = []
        for s in oa["sectors"]:
            v = float(s.get("pct_chg") or 0)
            w = abs(v) / mx * 100
            bars.append(f"""<div class="bar-row"><span class="bar-name">{_esc(s['sector'])}</span>
              <span class="bar-track"><span class="bar-fill {_cls(v)}" style="width:{w:.1f}%"></span></span>
              <span class="bar-val {_cls(v)}">{_pct(v)}</span></div>""")
        sec_html = f"<h2>行业板块涨跌（{date_str}）</h2><div class='bars'>{''.join(bars)}</div><p class='src'>来源：{_esc(oa['sectors'][0].get('source',''))}</p>"

    # 分红日历表
    div_rows = "".join(f"""<tr><td>{_esc(r['market'])}</td><td class="mono">{_esc(r['code'])}</td>
      <td>{_esc(r['name'])}</td><td>{_esc(r['cash'])}</td><td>{_esc(r['report_period'])}</td>
      <td>{_esc(r['median_ann_to_ex_days'] or '-')}</td>
      <td class="small">{_esc('；'.join(f"{h['year']}:{h['ex_dates']}" for h in r['history'][:5]) or '历史库暂无记录')}</td></tr>"""
      for r in div["records"])

    bt = pred.get("backtest", {})
    bt_html = ""
    if bt.get("years"):
        bt_rows = "".join(f"""<tr><td>{b['year']}</td><td>{b['candidates']}</td><td>{b['hit']}</td>
          <td>{'%.1f%%' % b['hit_rate'] if b['hit_rate'] is not None else '-'}</td>
          <td>{b['normal']}</td><td>{'%.1f%%' % b['normal_rate'] if b['normal_rate'] is not None else '-'}</td>
          <td>{b['mae_days'] if b['mae_days'] is not None else '-'} 天</td></tr>""" for b in bt["years"])
        bt_html = f"""<h3>同规则历史回测（无未来函数）</h3><div class="scroll"><table>
          <thead><tr><th>预测年度</th><th>候选数</th><th>命中(±7天)</th><th>命中率</th><th>正常(±3天)</th><th>正常率</th><th>平均绝对偏差</th></tr></thead>
          <tbody>{bt_rows}</tbody></table></div>"""

    pred_rows = "".join(f"""<tr><td>{_esc(r['market'])}</td><td class="mono">{_esc(r['code'])}</td>
      <td>{_esc(r['name'])}</td><td>{_esc(r['predicted_ex_date'])}</td>
      <td>{_esc(r['actual_ex_date'] or '-')}</td><td>{_esc(r['delta_days'] if r['delta_days'] is not None else '-')}</td>
      <td><span class="tag {'ok' if r['result'] in ('正常','轻微偏差') else 'bad'}">{_esc(r['result'])}</span></td></tr>"""
      for r in pred["recent_results"])

    def top_table(m: str, title: str) -> str:
        rows = "".join(f"""<tr><td>{r['rank']}</td><td class="mono">{_esc(r['code'])}</td>
          <td>{_esc(r['name'])}</td><td class="{_cls(r['pct_chg'])}">{_pct(r['pct_chg'])}</td>
          <td>{_esc(r['reason_cat'])}</td><td>{_esc(r['confidence'])}</td>
          <td class="small">{_esc(r['reason'])}</td></tr>""" for r in top.get(m, []))
        return f"""<details><summary>{title}（前 {len(top.get(m, []))} 名，点击展开）</summary>
          <div class="scroll"><table><thead><tr><th>#</th><th>代码</th><th>名称</th><th>涨跌幅</th>
          <th>归因分类</th><th>置信度</th><th>证据摘要</th></tr></thead><tbody>{rows}</tbody></table></div></details>"""

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>每日股票个人知识库 · {date_str}</title>
<style>
:root{{--bg:#f7f8fa;--fg:#1f2329;--muted:#646a73;--line:#e5e6eb;--card:#fff;--up:#d93025;--down:#1a9d5b;--accent:#1d5fd0}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}}
.wrap{{max-width:1180px;margin:0 auto;padding:28px 20px 60px}}
h1{{font-size:26px;margin:0 0 6px}}h2{{font-size:18px;margin:28px 0 12px;border-left:4px solid var(--accent);padding-left:10px}}
.sub{{color:var(--muted);margin-bottom:20px}}.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px}}
.card-t{{color:var(--muted);font-size:13px}}.kpi{{font-size:30px;font-weight:700;margin:6px 0 4px}}
.kpi small{{font-size:12px;font-weight:400;color:var(--muted);margin-left:8px}}.meta{{color:var(--muted);font-size:12px}}
.up{{color:var(--up)}}.down{{color:var(--down)}}.flat{{color:var(--muted)}}
.narr{{background:#eef4ff;border:1px solid #d6e4ff;border-radius:8px;padding:12px 14px;margin:14px 0}}
.bars{{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px}}
.bar-row{{display:flex;align-items:center;gap:10px;margin:6px 0}}.bar-name{{width:110px;flex-shrink:0}}
.bar-track{{flex:1;height:12px;background:#f0f1f3;border-radius:6px;overflow:hidden}}.bar-fill{{display:block;height:100%;border-radius:6px}}
.bar-fill.up{{background:var(--up)}}.bar-fill.down{{background:var(--down)}}.bar-val{{width:66px;text-align:right;font-variant-numeric:tabular-nums}}
.scroll{{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:8px}}
table{{width:100%;border-collapse:collapse;font-size:13px}}th,td{{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}}
th{{background:#f2f4f7;color:var(--muted);font-weight:600;position:sticky;top:0}}td.small{{white-space:normal;min-width:260px;color:#4e5969}}
.mono{{font-family:Consolas,monospace}}.tag{{padding:2px 8px;border-radius:10px;font-size:12px}}.tag.ok{{background:#e6f7ee;color:#0f8a4d}}.tag.bad{{background:#fdecec;color:#c9302c}}
details{{background:var(--card);border:1px solid var(--line);border-radius:8px;margin:10px 0}}summary{{cursor:pointer;padding:12px 14px;font-weight:600}}
.src{{color:var(--muted);font-size:12px}}.disc{{margin-top:28px;padding:14px;background:#fffbe6;border:1px solid #ffe58f;border-radius:8px;font-size:12px;color:#6b4e00}}
a{{color:var(--accent)}}</style></head><body><div class="wrap">
<h1>每日股票个人知识库 · {date_str}</h1>
<div class="sub">生成时间：{now_str()}（北京时间）｜范围：沪深A股｜数据源：GitHub 开源库 akshare</div>
<div class="cards">{''.join(cards)}</div>
<div class="narr"><b>今日结论</b><br>{_esc(div['narrative'])}<br>{_esc(pred['narrative'])}<br>{_esc(top['narrative'])}{('<br>' + _esc(extra['narrative'])) if extra else ''}</div>
{sec_html}
<h2>一、上市公司标的概况</h2>
{''.join(f"<div class='narr'><b>沪深A股</b>：{_esc(ov[m]['narrative'])}</div>" for m in ('A',) if ov.get(m,{}).get('available'))}
<h2>二、当日分红统计与历年分红日期对应关系</h2>
<p class="src">{_esc(div['narrative'])}｜口径：除权除息日；来源：百度股市通分红日历 + 东方财富分红送配</p>
<div class="scroll"><table><thead><tr><th>市场</th><th>代码</th><th>名称</th><th>分红</th><th>报告期/除权日</th><th>公告→除息中位天数</th><th>历年分红日期对应关系</th></tr></thead><tbody>{div_rows}</tbody></table></div>
<h2>三、去年分红、今年未分红：预测与正确率核验</h2>
<p class="src">{_esc(pred['narrative'])}｜判定窗口 ±{PREDICTION_WINDOW_DAYS} 天，正常 ±{PREDICTION_NORMAL_DAYS} 天；预测首次冻结不回改</p>
{bt_html}
<div class="scroll"><table><thead><tr><th>市场</th><th>代码</th><th>名称</th><th>预测除息日</th><th>实际除息日</th><th>偏差(天)</th><th>判定</th></tr></thead><tbody>{pred_rows}</tbody></table></div>
<h2>四、当日涨幅前 100 名及上涨原因</h2>
{top_table('A', '沪深A股涨幅前 100')}
{_extra_html(extra) if extra else ''}
<div class="disc"><b>数据来源</b>：{_esc('；'.join(sources))}。<br>
<b>免责声明</b>：以上内容基于公开数据和量化分析，仅供参考，不构成投资建议。市场有风险，投资需谨慎。任何投资决策应结合个人风险承受能力、资金状况和投资目标独立判断，必要时咨询持牌专业机构。过往表现不预示未来收益。</div>
</div></body></html>"""


def build_index() -> None:
    reports = sorted(REPORT_DIR.glob("????-??-??.html"), reverse=True)
    rows = "".join(
        f"<tr><td><a href='{p.name}'>{p.stem}</a></td><td><a href='{p.stem}.md'>Markdown 版</a></td></tr>"
        for p in reports
    )
    content = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><title>股票个人知识库索引</title>
<style>body{{font:14px/1.6 -apple-system,"PingFang SC",sans-serif;background:#f7f8fa;color:#1f2329;max-width:760px;margin:40px auto;padding:0 20px}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e5e6eb}}th,td{{padding:10px 14px;border-bottom:1px solid #e5e6eb;text-align:left}}
a{{color:#1d5fd0;text-decoration:none}}a:hover{{text-decoration:underline}}</style></head>
<body><h1>每日股票个人知识库 · 历史日报索引</h1>
<p><a href="paper_trade.html" style="font-weight:700">→ 10万元模拟投资 · 每日核算与亏损归因</a> ｜ <a href="workbench.html">→ 交互式投研工作台</a> ｜ 共 {len(reports)} 份日报</p>
<table><thead><tr><th>日期（HTML）</th><th>Markdown</th></tr></thead><tbody>{rows}</tbody></table></body></html>"""
    (REPORT_DIR / "index.html").write_text(content, encoding="utf-8")
