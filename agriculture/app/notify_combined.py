# -*- coding: utf-8 -*-
"""医药+农业合并微信推送（Server酱 / PushDeer）——每天只消耗一条推送额度。

读取两板块的 CI 产物：
- 医药：alert_result.txt（alert/score）+ output.txt（信号全文）
- 农业：alert_result_agri.txt（alert/score/summary）+ output_agri.txt（信号全文）
拼成一条消息发送；医药侧已在 workflow 中移除其独立推送的 PUSH_KEY，本脚本是
唯一的推送出口。未配置密钥或发送失败均不阻断流水线（exit 0）。

用法: python agriculture/app/notify_combined.py   （CI 中在两个 ci_parse 之后）
"""
from __future__ import annotations

import io
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

ALERT_TEXT = {"red": "🔴 行动日", "yellow": "🟡 关注", "silent": "⚪ 常态",
              "error": "⚠️ 数据异常（未产出可信信号，非常态）", "unknown": "❓ 无输出（脚本未运行）",
              "skipped": "本次已有目标日信号，未重跑"}
BASE_URL = "https://ytzmzmq.github.io/financial_analysis"


def push_serverchan(title: str, content: str, key: str) -> bool:
    try:
        url = f"https://sctapi.ftqq.com/{key}.send"
        data = json.dumps({"title": title, "desp": content}).encode()
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except ValueError:
            print(f"  [ServerChan] Failed: non-JSON response: {raw[:200]}")
            return False
        if body.get("code") != 0:
            print(f"  [ServerChan] Failed: code={body.get('code')} msg={body.get('message') or body.get('info')}")
            return False
        return True
    except Exception as e:  # noqa: BLE001
        print(f"  [ServerChan] Failed: {e}")
        return False


def push_pushdeer(title: str, content: str, key: str) -> bool:
    try:
        url = ("https://api2.pushdeer.com/message/push?pushkey=" + urllib.parse.quote(key)
               + "&text=" + urllib.parse.quote(title)
               + "&desp=" + urllib.parse.quote(content))
        with urllib.request.urlopen(url, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except ValueError:
            print(f"  [PushDeer] Failed: non-JSON response: {raw[:200]}")
            return False
        if body.get("code") != 0:
            print(f"  [PushDeer] Failed: code={body.get('code')} msg={body.get('error') or body.get('message')}")
            return False
        return True
    except Exception as e:  # noqa: BLE001
        print(f"  [PushDeer] Failed: {e}")
        return False


def read_fields(path: str) -> dict:
    p = Path.cwd() / path
    if not p.exists():
        return {}
    return dict(
        line.split("=", 1) for line in
        p.read_text(encoding="utf-8", errors="replace").splitlines() if "=" in line
    )


_NOISE_PREFIXES = (
    "[AKShare]",
    "推送标题:",
    "推送已发送",
    "未配置推送渠道",
    "[dry-run]",
    "[db]",
)


def format_market_md(path: str, limit: int = 2200) -> str:
    """将 CLI 输出清洗为适合手机微信自动换行的 Markdown 列表（去掉开发调试杂讯）。"""
    p = Path.cwd() / path
    if not p.exists():
        return "（无输出）"
    raw = p.read_text(encoding="utf-8", errors="replace")
    out = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.endswith("运行监控..."):
            continue
        if any(s.startswith(pref) for pref in _NOISE_PREFIXES):
            continue
        if s.startswith("警报级别:") and "保存结果" in s:
            continue
        if s.startswith("--- ") and s.endswith(" ---"):
            out.append(f"\n**{s.strip('- ').strip()}**")
        elif s.startswith("- "):
            out.append(f"  {s}")
        else:
            out.append(f"- {s}")
    text = "\n".join(out) if out else raw.strip()
    return text[:limit]


def main() -> int:
    # 个人规则看门狗(DECISION_MEMO §四):事实 + 你的规则状态;失败降级不阻断推送
    try:
        sys.path.insert(0, str(Path.cwd()))
        from app.rules_engine import render_rules_section
        rules_section = render_rules_section(Path.cwd())
    except Exception as e:  # noqa: BLE001
        rules_section = f"(规则区不可用:{e})"

    med = read_fields("alert_result.txt")
    agri = read_fields("alert_result_agri.txt")
    # 预检只补跑缺失市场时，不把未重跑市场当作今日新信号，也不重复推送它。
    include_med = os.environ.get("INCLUDE_MEDICAL", "true").lower() == "true"
    include_agri = os.environ.get("INCLUDE_AGRI", "true").lower() == "true"
    # 纳入推送但文件缺失 = 对应脚本没跑起来，绝不能默认成 silent（否则故障日发"常态"）
    med_alert = (med.get("alert") or "unknown") if include_med else "skipped"
    agri_alert = (agri.get("alert") or "unknown") if include_agri else "skipped"
    agri_summary = agri.get("summary", "")

    title_bits = []
    if include_med:
        title_bits.append(f"医药:{med_alert}")
    if include_agri:
        title_bits.append(f"农业:{agri_alert}")
    title = " ".join(title_bits) + (f"｜{agri_summary[:24]}" if include_agri and agri_summary else "")

    desp_parts = ["# 每日板块信号", rules_section]
    if include_med:
        desp_parts.append(
            f"## 💊 医药生物 {ALERT_TEXT.get(med_alert, med_alert)}（Score {med.get('score', '0')}）\n\n"
            f"{format_market_md('output.txt')}"
        )
    if include_agri:
        desp_parts.append(
            f"## 🌾 农业 {ALERT_TEXT.get(agri_alert, agri_alert)}（恐慌分 {agri.get('score', '0')}）\n\n"
            f"{format_market_md('output_agri.txt')}"
        )
    desp_parts.append(
        f"[🌾 农业看板]({BASE_URL}/dashboard_agri.html)｜"
        f"[💊 医药看板]({BASE_URL}/dashboard.html)｜"
        f"[📖 农业报告](https://github.com/ytzmzmq/financial_analysis/blob/main/agriculture/REPORT.md)｜"
        f"[📋 裁决备忘录](https://github.com/ytzmzmq/financial_analysis/blob/main/DECISION_MEMO_2027-04.md)"
    )
    desp = "\n\n".join(desp_parts)

    sent = False
    key = os.environ.get("PUSH_KEY", "")
    if key:
        sent = push_serverchan(title, desp, key) or sent
        print(f"[notify-combined] ServerChan: {'sent' if sent else 'failed'}")
    deer = os.environ.get("PUSHDEER_KEY", "")
    if deer:
        sent = push_pushdeer(title, desp, deer) or sent
        print(f"[notify-combined] PushDeer: {'sent' if sent else 'failed'}")
    if not key and not deer:
        print("[notify-combined] 未配置 PUSH_KEY/PUSHDEER_KEY，跳过推送")
    # 推送失败不阻断流水线（Server酱免费额度 5 条/天）
    return 0


if __name__ == "__main__":
    sys.exit(main())
