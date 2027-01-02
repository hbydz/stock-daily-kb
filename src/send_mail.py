#!/usr/bin/env python3
"""每日投研日报邮件推送（零第三方依赖，供 GitHub Actions 云端调用）。

环境变量：
  MAIL_TO            收件人，默认 yuancz@agent.qq.com（逗号分隔可多人）
  SMTP_HOST          SMTP 主机，默认 smtp.qq.com
  SMTP_PORT          SMTP 端口，默认 465（465 用 SSL，其余用 STARTTLS）
  SMTP_USER          发件邮箱账号
  SMTP_PASS          发件邮箱密码 / 授权码（也兼容 QQ_MAIL_AUTH_CODE）
  SMTP_FROM          发件显示地址，默认同 SMTP_USER
"""
import argparse
import csv
import datetime
import html
import os
import re
import smtplib
import ssl
import sys
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TO = "yuancz@agent.qq.com"
WORKBENCH_URL = "https://hbydz.github.io/stock-daily-kb/"
HISTORY_URL = "https://hbydz.github.io/stock-daily-kb/history.html"


def bj_today():
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d")


def read_csv(path):
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def num(v, digits=2, suffix="", sign=True):
    try:
        fmt = f"{float(v):+.{digits}f}" if sign else f"{float(v):.{digits}f}"
        return fmt + suffix
    except (TypeError, ValueError):
        return "-"


def parse_tldr(md_text):
    """提取 TL;DR 结论速览下的要点。"""
    lines = md_text.splitlines()
    out = []
    in_tldr = False
    for line in lines:
        if line.startswith("## TL;DR"):
            in_tldr = True
            continue
        if in_tldr and line.startswith("## "):
            break
        if in_tldr and line.startswith("- "):
            out.append(line[2:].strip())
    return out


def md_bold_to_html(s):
    """仅转换 TL;DR 里的 **加粗**，其余做 HTML 转义。"""
    parts = re.split(r"(\*\*[^*]+\*\*)", html.escape(s))
    return "".join(
        f"<strong>{p[2:-2]}</strong>" if p.startswith("**") and p.endswith("**") else p
        for p in parts
    )


def build_html(date, md_text, summary_row, paper_row):
    tldr = parse_tldr(md_text)
    kpis = []
    if summary_row:
        up_pct = 0
        try:
            total = float(summary_row.get("total_count") or 0)
            up = float(summary_row.get("up_count") or 0)
            up_pct = up / total * 100 if total else 0
        except (TypeError, ValueError):
            pass
        kpis = [
            ("覆盖标的", f"{int(float(summary_row.get('total_count') or 0)):,} 只", ""),
            ("上涨占比", f"{up_pct:.1f}%", ""),
            ("平均涨跌", num(summary_row.get("mean_pct"), 2, "%"), ""),
            ("成交额", num(float(summary_row["total_amount"]) / 10000 if summary_row.get("total_amount") else None, 1, " 万亿", sign=False), ""),
            ("涨停 / 跌停", f"{summary_row.get('limit_up_count', '-')} / {summary_row.get('limit_down_count', '-')}", ""),
            ("领涨行业", html.escape(summary_row.get("top_industry") or "-"), ""),
        ]

    kpi_cells = [
        f'<td style="padding:4px;"><div style="background:#f6f8fb;border:1px solid #e6eaf0;border-radius:8px;'
        f'padding:10px 12px;"><div style="font-size:11px;color:#6b7280;">{label}</div>'
        f'<div style="font-size:16px;font-weight:700;color:#111827;margin-top:3px;">{val}</div></div></td>'
        for label, val, _ in kpis
    ]
    kpi_table = (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0">'
        + "".join(
            '<tr>' + "".join(kpi_cells[i:i + 3]) + '</tr>'
            for i in range(0, len(kpi_cells), 3)
        )
        + '</table>'
    ) if kpis else ""

    tldr_html = "".join(
        f'<li style="margin:0 0 9px 0;line-height:1.65;color:#374151;font-size:14px;">{md_bold_to_html(item)}</li>'
        for item in tldr
    )

    paper_html = ""
    if paper_row:
        paper_html = (
            '<div style="margin-top:20px;background:#fff7ed;border:1px solid #fed7aa;border-radius:10px;padding:14px 16px;">'
            '<div style="font-size:14px;font-weight:700;color:#9a3412;">10 万元模拟盘 · 最新核算</div>'
            '<div style="margin-top:8px;font-size:13px;color:#7c2d12;line-height:1.8;">'
            f'核算日 {html.escape(paper_row.get("trade_date", "-"))} ｜ '
            f'总资产 <strong>¥{num(paper_row.get("total_asset"), 2)}</strong> ｜ '
            f'累计收益 <strong>{num(paper_row.get("cum_pct"), 2, "%")}</strong>（{num(paper_row.get("cum_pnl"), 2)} 元）｜ '
            f'基准 {num(paper_row.get("benchmark_pct"), 2, "%")} ｜ '
            f'超额 {num(paper_row.get("excess_pct"), 2, "%")} ｜ '
            f'最大回撤 {num(paper_row.get("max_drawdown_pct"), 2, "%")}'
            '</div></div>'
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:16px;background:#eef2f7;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif;">
<div style="max-width:680px;margin:0 auto;background:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e5e7eb;">
  <div style="background:#0f172a;padding:20px 22px;">
    <div style="font-size:12px;color:#94a3b8;letter-spacing:1px;">每日投研知识库 · 自动日报</div>
    <div style="font-size:21px;font-weight:700;color:#ffffff;margin-top:6px;">沪深A股日报 · {html.escape(date)}</div>
    <div style="font-size:12px;color:#cbd5e1;margin-top:6px;">数据来自 GitHub Actions 云端自动采集与归因，非投资建议</div>
  </div>
  <div style="padding:18px 20px 22px 20px;">
    <div style="font-size:14px;font-weight:700;color:#0f172a;margin-bottom:8px;">市场速览</div>
    {kpi_table}
    <div style="font-size:14px;font-weight:700;color:#0f172a;margin:20px 0 10px 0;">今日结论速览（TL;DR）</div>
    <ul style="margin:0;padding-left:20px;">{tldr_html}</ul>
    {paper_html}
    <div style="margin-top:22px;text-align:center;">
      <a href="{WORKBENCH_URL}" style="display:inline-block;background:#1d4ed8;color:#ffffff;text-decoration:none;font-size:14px;font-weight:600;padding:11px 26px;border-radius:8px;">打开交互式投研工作台</a>
      <div style="margin-top:10px;font-size:12px;color:#6b7280;">
        <a href="{HISTORY_URL}" style="color:#2563eb;text-decoration:none;">历史日报索引</a> · 完整日报见附件
      </div>
    </div>
    <div style="margin-top:20px;padding-top:14px;border-top:1px solid #e5e7eb;font-size:11px;color:#9ca3af;line-height:1.7;">
      本邮件由每日投研知识库自动生成，内容严格来自本地数据文件与公开可信数据源，仅供研究参考，不构成任何投资建议。市场有风险，决策需独立判断。
    </div>
  </div>
</div>
</body></html>"""


def build_plain(date, md_text):
    tldr = parse_tldr(md_text)
    return (
        f"沪深A股日报 · {date}\n\n"
        + "\n".join("- " + item for item in tldr)
        + f"\n\n交互式工作台：{WORKBENCH_URL}\n"
        + "仅供参考，不构成投资建议。\n"
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=bj_today(), help="日报日期 YYYY-MM-DD，默认北京时间当天")
    ap.add_argument("--to", default=os.getenv("MAIL_TO", DEFAULT_TO))
    ap.add_argument("--dry-run", action="store_true", help="只生成邮件正文，不发送")
    args = ap.parse_args()

    date = args.date
    md_path = ROOT / "reports" / f"{date}.md"
    if not md_path.exists():
        print(f"[mail] 未找到当日日报 {md_path}，跳过发送")
        return 0
    md_text = md_path.read_text(encoding="utf-8")

    summary_rows = [r for r in read_csv(ROOT / "data" / "daily_summary.csv") if r.get("trade_date") == date]
    summary_row = summary_rows[0] if summary_rows else None
    paper_rows = [r for r in read_csv(ROOT / "data" / "paper_trade_daily.csv") if r.get("trade_date") == date]
    paper_row = paper_rows[-1] if paper_rows else None

    html_body = build_html(date, md_text, summary_row, paper_row)
    plain_body = build_plain(date, md_text)
    subject = f"【每日投研日报】{date} · 沪深A股速览"

    if args.dry_run:
        out = ROOT / "reports" / f"mail_preview_{date}.html"
        out.write_text(html_body, encoding="utf-8")
        print(f"[mail] dry-run 预览已写入 {out}")
        return 0

    user = os.getenv("SMTP_USER", "")
    password = os.getenv("SMTP_PASS") or os.getenv("QQ_MAIL_AUTH_CODE", "")
    if not (user and password):
        print("[mail] 未配置 SMTP_USER / SMTP_PASS，云端邮件发送跳过（不影响日报生成）")
        return 0

    host = os.getenv("SMTP_HOST", "smtp.qq.com")
    port = int(os.getenv("SMTP_PORT", "465"))
    sender = os.getenv("SMTP_FROM", user)

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = args.to
    msg.set_content(plain_body, charset="utf-8")
    msg.add_alternative(html_body, subtype="html", charset="utf-8")

    for path in (md_path, ROOT / "reports" / f"top100_{date}.md"):
        if path.exists():
            msg.add_attachment(
                path.read_bytes(), maintype="text", subtype="markdown; charset=utf-8", filename=path.name
            )

    recipients = [x.strip() for x in args.to.split(",") if x.strip()]
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=30) as s:
            s.login(user, password)
            s.send_message(msg, to_addrs=recipients)
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(user, password)
            s.send_message(msg, to_addrs=recipients)

    print(f"[mail] 已发送日报邮件 -> {args.to}（{len(recipients)} 位收件人，附件 {len(msg.get_payload()) - 1} 个）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
