# -*- coding: utf-8 -*-
"""个人规则看门狗——把每日推送与本地监控改造成"事实 + 你的规则状态"。

定位(DECISION_MEMO_2027-04.md §四):
- 规则由本人执行，系统只盯事实、提醒触发，不负责择时判断；
- 规则定义在 config/personal_rules.json（脱敏通用），改数字不用改代码；
- 真实持仓与债基明细仅从本地 config/portfolio_holdings.json / data/processed/portfolio_state.json
  读取（已加入 .gitignore，绝不上传公开仓库）。云端 CI 缺少本地持仓文件时，
  私有持仓规则（P1/P2）自动降级为“仅本地生效”，止盈/止损明确标示“未配置实盘持仓”。

只用标准库；任何失败都降级为提示文本，绝不抛异常阻断推送。
用法(被 notify_combined 调用):
    from app.rules_engine import render_rules_section
    section = render_rules_section(repo_root)
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path


def _q(db: Path, sql: str):
    con = sqlite3.connect(str(db))
    try:
        con.row_factory = sqlite3.Row
        return con.execute(sql).fetchall()
    finally:
        con.close()


def _agri_val_pct_5y(agri_db: Path) -> float | None:
    """用农业 signals.db 近 1250 交易日收盘价计算当前 5 年价格分位(%)。"""
    try:
        rows = _q(agri_db, "SELECT price FROM signals WHERE price IS NOT NULL ORDER BY date DESC LIMIT 1250")
        if len(rows) < 250:
            return None
        prices = [float(r["price"]) for r in rows]
        curr = prices[0]
        rank = sum(1 for p in prices if p <= curr) / len(prices) * 100.0
        return round(rank, 1)
    except Exception:  # noqa: BLE001
        return None


def _load_local_portfolio(root: Path) -> tuple[dict | None, dict | None]:
    """读取本地持仓配置与快照（仅本机存在，云端返回 (None, None)）。"""
    holdings_path = root / "config" / "portfolio_holdings.json"
    port_state_path = root / "data" / "processed" / "portfolio_state.json"

    hcfg = None
    if holdings_path.exists():
        try:
            hcfg = json.loads(holdings_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            hcfg = None

    state = None
    if port_state_path.exists():
        try:
            state = json.loads(port_state_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            state = None

    if state is None and hcfg is not None:
        hs = hcfg.get("holdings", [])
        tot = sum(float(x.get("amount_cny", 0.0)) for x in hs)
        if tot > 0:
            eq = sum(float(x["amount_cny"]) for x in hs if x.get("asset_group") == "equity") / tot
            bd = sum(float(x["amount_cny"]) for x in hs if x.get("asset_group") == "bond") / tot
            tgt = hcfg.get("target_allocation", {})
            bond_tot = sum(float(x["amount_cny"]) for x in hs if x.get("asset_group") == "bond")
            short_bd = sum(
                float(x["amount_cny"]) for x in hs
                if x.get("asset_group") == "bond" and "short" in str(x.get("sub_class", ""))
            )
            state = {
                "total_amount_cny": round(tot, 2),
                "drifts": {
                    "equity": {
                        "actual_pct": round(eq * 100, 2),
                        "target_pct": round(float(tgt.get("equity", 0.3)) * 100, 2),
                        "drift_pp": round((eq - float(tgt.get("equity", 0.3))) * 100, 2),
                    },
                    "bond": {
                        "actual_pct": round(bd * 100, 2),
                        "target_pct": round(float(tgt.get("bond", 0.7)) * 100, 2),
                        "drift_pp": round((bd - float(tgt.get("bond", 0.7))) * 100, 2),
                    },
                },
                "bond_guardrail": {
                    "short_bond_share_pct": round(short_bd / bond_tot * 100, 1) if bond_tot > 0 else None,
                    "min_short_bond_share_pct": round(float(tgt.get("min_short_bond_share_of_bond", 0.40)) * 100, 1),
                    "worst_long_bond_dd_1y_pct": None,
                },
                "sector_positions": hcfg.get("sector_positions", {}),
                "macro": {},
            }

    return hcfg, state


def _sector_holding(hcfg: dict | None, state: dict | None, board: str) -> dict | None:
    """获取某板块（agriculture/medical）的本地真实持仓记录；未配置本地持仓返回 None。"""
    key = "agriculture" if board == "农业" else ("medical" if board == "医药" else None)
    if key is None:
        return None
    sp = None
    if hcfg and isinstance(hcfg.get("sector_positions"), dict):
        sp = hcfg["sector_positions"].get(key)
    elif state and isinstance(state.get("sector_positions"), dict):
        sp = state["sector_positions"].get(key)
    if isinstance(sp, dict):
        return sp
    # 本地有持仓文件但未显式写 sector_positions，检查 holdings 中是否有对应 sub_class
    if hcfg is not None:
        return {"held": False, "amount_cny": 0.0}
    return None


def _facts(root: Path) -> dict:
    """从两个 DB 及本地持仓快照收集规则所需事实（缺失的记 None，按未触发处理）。"""
    agri_db = root / "agriculture" / "data" / "processed" / "signals.db"
    med_db = root / "data" / "processed" / "signals.db"
    hcfg, port_state = _load_local_portfolio(root)

    f: dict = {
        "agri": None,
        "agri_val_pct_5y": None,
        "med": None,
        "holdings_cfg": hcfg,
        "portfolio": port_state,
    }
    if agri_db.exists():
        last = _q(agri_db, "SELECT * FROM signals WHERE is_live=1 ORDER BY date DESC LIMIT 1")
        f["agri"] = dict(last[0]) if last else None
        f["agri_val_pct_5y"] = _agri_val_pct_5y(agri_db)
    if med_db.exists():
        last = _q(med_db, "SELECT date, price, rsi, val_pct_5y, armed FROM signals ORDER BY date DESC LIMIT 1")
        f["med"] = dict(last[0]) if last else None
    return f


def _eval_position_gain_dd(pos: dict | None, curr_price: float | None) -> tuple[bool, float | None, float | None]:
    """返回 (是否真实持有, 浮盈比例, 距持仓高点回撤比例)。"""
    if not pos or not pos.get("held") or (float(pos.get("amount_cny") or 0.0) <= 0):
        return False, None, None
    cost = pos.get("cost_price")
    peak = pos.get("peak_price")
    gain = (curr_price / float(cost) - 1.0) if (curr_price and cost and float(cost) > 0) else None
    dd = (curr_price / float(peak) - 1.0) if (curr_price and peak and float(peak) > 0) else None
    return True, gain, dd


def render_rules_section(root: Path | None = None) -> str:
    root = root or Path(__file__).resolve().parent.parent
    try:
        cfg = json.loads((root / "config" / "personal_rules.json").read_text(encoding="utf-8"))
        f = _facts(root)
    except Exception as e:  # noqa: BLE001 — 规则区失败不阻断推送
        return f"\n## 📋 个人规则\n\n(规则引擎不可用:{e})\n"

    ag = f["agri"]
    med = f["med"]
    hcfg = f["holdings_cfg"]
    port = f["portfolio"]

    board_price = {
        "农业": (ag or {}).get("price"),
        "医药": (med or {}).get("price"),
    }
    board_val_pct = {
        "农业": f["agri_val_pct_5y"],
        "医药": (med or {}).get("val_pct_5y"),
    }

    lines = ["## 📋 你的规则(与模型独立,只认事实)"]
    triggered = []
    hidden_local_ids = []

    for r in cfg.get("rules", []):
        rid, name, board, p = r["id"], r["name"], r.get("board", ""), r.get("params", {})
        rtype = r["type"]
        mark, txt = "·", ""

        if rtype == "val_dca":
            val = board_val_pct.get(board)
            if val is None:
                txt = "数据不足"
            elif val < p["val_below"]:
                mark = "✅"
                txt = f"建仓窗口:分位 {val:.1f}% < {p['val_below']}% → 本月申购一份(累计≤{p['max_shares']}份)"
                triggered.append(rid)
            elif val > p["val_pause"]:
                mark = "⏸"
                txt = f"暂停新增:分位 {val:.1f}% > {p['val_pause']}%"
            else:
                txt = f"未触发(分位 {val:.1f}%,窗口 <{p['val_below']}%)"

        elif rtype == "take_profit":
            pos = _sector_holding(hcfg, port, board)
            held, gain, _ = _eval_position_gain_dd(pos, board_price.get(board))
            val = board_val_pct.get(board)
            if pos is None:
                hidden_local_ids.append(rid)
                continue
            elif not held:
                txt = "当前未持有，不适用"
            else:
                hit_gain = gain is not None and gain >= p["gain_pct"] / 100.0
                hit_val = (val is not None and p.get("val_above") is not None and val > p["val_above"])
                if hit_gain or hit_val:
                    mark = "✅"
                    reasons = []
                    if hit_gain:
                        reasons.append(f"浮盈 {gain:+.1%} ≥ +{p['gain_pct']}%")
                    if hit_val:
                        reasons.append(f"分位 {val:.1f}% > {p['val_above']}%")
                    txt = f"触发:{' 或 '.join(reasons)} → 满7天赎回 {p['sell_frac']}"
                    triggered.append(rid)
                else:
                    g_s = f"浮盈 {gain:+.1%}" if gain is not None else "未填成本价"
                    v_s = f", 分位 {val:.1f}%" if val is not None else ""
                    txt = f"未触发({g_s}{v_s}, 线 +{p['gain_pct']}%)"

        elif rtype == "trailing_stop":
            pos = _sector_holding(hcfg, port, board)
            held, _, dd = _eval_position_gain_dd(pos, board_price.get(board))
            if pos is None:
                hidden_local_ids.append(rid)
                continue
            elif not held:
                txt = "当前未持有，不适用"
            elif dd is not None and dd <= -p["drawdown_pct"] / 100.0:
                mark = "✅"
                txt = f"触发:距持仓高点 {dd:+.1%} ≤ -{p['drawdown_pct']}% → 满7天赎回 {p['sell_frac']}"
                triggered.append(rid)
            else:
                d_s = f"距高点 {dd:+.1%}" if dd is not None else "未填持仓高点"
                txt = f"未触发({d_s}, 线 -{p['drawdown_pct']}%)"

        elif rtype == "panic_add":
            if ag:
                panic = ag.get("panic_score") or 0
                streak = ag.get("streak_days") or 0
                if panic >= p["panic_min"] and streak >= p["streak_min"]:
                    mark = "✅"
                    txt = f"触发:恐慌 {panic:.0f} ≥{p['panic_min']} 且连跌 {streak} 天 ≥{p['streak_min']} → 可加一份(≤{p['max_per_quarter']}份/季)"
                    triggered.append(rid)
                else:
                    txt = f"未触发(恐慌 {panic:.0f}/{p['panic_min']},连跌 {streak}/{p['streak_min']}天)"
            else:
                txt = "数据不足"

        elif rtype == "panic_boost":
            if med and med.get("rsi") is not None:
                armed = bool(med.get("armed"))
                rsi = med["rsi"]
                if rsi < p["rsi_below"] or armed:
                    mark = "✅"
                    txt = (
                        f"触发:RSI {rsi:.1f} <{p['rsi_below']}"
                        + ("或模型 ARMED" if armed else "")
                        + f" → 允许提前加一份(≤{p['max_shares']}份)"
                    )
                    triggered.append(rid)
                else:
                    txt = f"未触发(RSI {rsi:.1f},线 <{p['rsi_below']})"
            else:
                txt = "数据不足"

        elif rtype == "rebalance_drift":
            if port and port.get("drifts", {}).get("equity"):
                eq = port["drifts"]["equity"]
                band = float(p.get("band_pp", 5.0))
                if abs(eq["drift_pp"]) >= band:
                    mark = "✅"
                    direction = (
                        "权益超配,建议新增资金补债基或减部分权益"
                        if eq["drift_pp"] > 0
                        else "权益低配,建议新增资金补核心权益"
                    )
                    txt = f"触发:权益 {eq['actual_pct']:.1f}% vs 目标 {eq['target_pct']:.1f}% (偏离 {eq['drift_pp']:+.1f}pp ≥ {band:.0f}pp) → {direction}"
                    triggered.append(rid)
                else:
                    txt = f"未触发(权益 {eq['actual_pct']:.1f}% / 目标 {eq['target_pct']:.1f}%, 偏离 {eq['drift_pp']:+.1f}pp, 阈值 ±{band:.0f}pp)"
            else:
                hidden_local_ids.append(rid)
                continue

        elif rtype == "bond_rate_watch":
            if not port:
                hidden_local_ids.append(rid)
                continue
            else:
                macro = port.get("macro") or {}
                bg = port.get("bond_guardrail") or {}
                chg = macro.get("cn10y_chg_20d_bp")
                cn10 = macro.get("cn10y")
                dd_1y = bg.get("worst_long_bond_dd_1y_pct")
                short_share = bg.get("short_bond_share_pct")

                rate_lim = float(p.get("cn10y_up_20d_bp", 20.0))
                dd_lim = float(p.get("bond_dd_1y_pct", -1.0))
                min_short = float(p.get("min_short_bond_share_pct", 40.0))

                alerts = []
                if chg is not None and chg >= rate_lim:
                    alerts.append(f"中债10Y 20日 {chg:+.1f}bp ≥ +{rate_lim:.0f}bp(利率冲击)")
                if dd_1y is not None and dd_1y <= dd_lim:
                    alerts.append(f"中长纯债近1年回撤 {dd_1y:+.2f}% ≤ {dd_lim:.1f}%(勿恐慌赎回,用钱优先动中短债)")
                if short_share is not None and short_share < min_short:
                    alerts.append(f"中短债占债基 {short_share:.1f}% < {min_short:.0f}%(流动性缓冲偏低)")

                if alerts:
                    mark = "✅"
                    txt = "触发:" + "；".join(alerts)
                    triggered.append(rid)
                else:
                    parts = []
                    if cn10 is not None and chg is not None:
                        parts.append(f"中债10Y {cn10:.3f}% (20日 {chg:+.1f}bp)")
                    if dd_1y is not None:
                        parts.append(f"中长纯债距1年高点 {dd_1y:+.2f}%")
                    if short_share is not None:
                        parts.append(f"短债占比 {short_share:.1f}%")
                    txt = f"未触发({', '.join(parts)})" if parts else "待更新(运行 app/portfolio_tracker.py)"

        elif rtype == "default_noop":
            if not triggered:
                knife = (ag or {}).get("streak_days") or 0
                extra = f";连跌 {knife} 天,不接飞刀" if knife >= p.get("no_catch_days", 5) else ""
                mark = "☑"
                txt = f"今日无操作{extra}"
            else:
                mark = "·"
                txt = f"今日有 {len(triggered)} 条规则触发,按上方 ✅ 执行"

        lines.append(f"- {mark} {rid} {name}:{txt}")

    if hidden_local_ids:
        lines.append(
            f"- ℹ️ 本地持仓专属规则（{'/'.join(hidden_local_ids)}）仅在本机运行 `app/portfolio_tracker.py` 时显示，云端推送已自动折叠"
        )
    lines.append("\n(规则参数在 `config/personal_rules.json`;个人持仓仅留本地;系统只提醒,不择时)")
    return "\n".join(lines)


if __name__ == "__main__":
    import io
    import sys
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    print(render_rules_section())
