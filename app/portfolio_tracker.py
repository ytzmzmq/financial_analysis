# -*- coding: utf-8 -*-
"""个人持仓组合监控与股债配套分析模块。

定位（遵循 DECISION_MEMO_2027-04.md）：
- 完全独立于冻结的医药 V5.2 / 农业 V1.3 择时模型；
- 读取 config/portfolio_holdings.json，拉取各基金真实累计净值与中美国债/全A ERP 背景；
- 输出：资产配置权重与偏离、单基金与组合收益/波动/回撤/夏普、相关性矩阵、风险贡献拆解、
  以及债基利率风险背景，并落盘 data/processed/portfolio_state.json 供 rules_engine 消费。

用法：
    py -3.12 -X utf8 app/portfolio_tracker.py
"""
from __future__ import annotations

import io
import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BEIJING = timezone(timedelta(hours=8))
HOLDINGS_PATH = ROOT / "config" / "portfolio_holdings.json"
STATE_PATH = ROOT / "data" / "processed" / "portfolio_state.json"


def load_holdings_config(path: Path = HOLDINGS_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def fetch_fund_cum_nav(code: str) -> pd.Series:
    """拉取开放式基金累计净值走势（用于准确反映含分红真实总回报）。"""
    import akshare as ak

    df = ak.fund_open_fund_info_em(symbol=code, indicator="累计净值走势")
    if df is None or df.empty:
        raise RuntimeError(f"基金 {code} 累计净值为空")
    date_col = df.columns[0]
    val_col = df.columns[1]
    s = pd.Series(
        pd.to_numeric(df[val_col], errors="coerce").values,
        index=pd.to_datetime(df[date_col]).dt.normalize(),
        name=code,
    ).dropna().sort_index()
    return s[~s.index.duplicated(keep="last")]


def fetch_macro_context() -> dict:
    """拉取中美国债收益率与全A中位数PE，计算股债性价比与债市利率变动（纯背景，非择时指令）。"""
    import akshare as ak

    ctx: dict = {}
    try:
        rates = ak.bond_zh_us_rate(start_date="20200101")
        rates["date"] = pd.to_datetime(rates["日期"]).dt.normalize()
        rates = rates.set_index("date").sort_index()
        cn10 = pd.to_numeric(rates["中国国债收益率10年"], errors="coerce").dropna()
        cn2 = pd.to_numeric(rates["中国国债收益率2年"], errors="coerce").dropna()
        us10 = pd.to_numeric(rates["美国国债收益率10年"], errors="coerce").dropna()

        ctx["rate_date"] = str(cn10.index[-1].date())
        ctx["cn10y"] = round(float(cn10.iloc[-1]), 3)
        ctx["cn2y"] = round(float(cn2.iloc[-1]), 3)
        ctx["cn_term_spread_bp"] = round(float((cn10.iloc[-1] - cn2.iloc[-1]) * 100), 1)
        ctx["us10y"] = round(float(us10.iloc[-1]), 3)
        ctx["us_cn_spread_bp"] = round(float((us10.iloc[-1] - cn10.iloc[-1]) * 100), 1)
        if len(cn10) > 20:
            ctx["cn10y_chg_20d_bp"] = round(float((cn10.iloc[-1] - cn10.iloc[-21]) * 100), 1)
        if len(cn10) > 60:
            ctx["cn10y_chg_60d_bp"] = round(float((cn10.iloc[-1] - cn10.iloc[-61]) * 100), 1)
    except Exception as e:  # noqa: BLE001
        ctx["rate_error"] = str(e)

    try:
        pe_df = ak.stock_a_ttm_lyr()
        pe_df["date"] = pd.to_datetime(pe_df["date"]).dt.normalize()
        pe_s = pd.to_numeric(pe_df.set_index("date")["middlePETTM"], errors="coerce").dropna().sort_index()
        latest_pe = float(pe_s.iloc[-1])
        ctx["all_a_median_pe"] = round(latest_pe, 2)
        ctx["all_a_pe_date"] = str(pe_s.index[-1].date())
        if "cn10y" in ctx and latest_pe > 0:
            ctx["all_a_erp_pct"] = round((1.0 / latest_pe - ctx["cn10y"] / 100.0) * 100.0, 2)
    except Exception as e:  # noqa: BLE001
        ctx["pe_error"] = str(e)

    return ctx


def _series_metrics(nav: pd.Series, rf_annual: float = 0.015) -> dict:
    """单只基金或组合净值序列的风险收益指标。"""
    nav = nav.dropna().sort_index()
    if len(nav) < 2:
        return {}
    rets = nav.pct_change().dropna()
    cum_ret = float(nav.iloc[-1] / nav.iloc[0] - 1.0)
    days = max((nav.index[-1] - nav.index[0]).days, 1)
    years = days / 365.25
    ann_ret = (1.0 + cum_ret) ** (1.0 / years) - 1.0 if years > 0.05 else cum_ret
    ann_vol = float(rets.std() * np.sqrt(244)) if len(rets) > 1 else 0.0
    max_dd = float((nav / nav.cummax() - 1.0).min())
    sharpe = (ann_ret - rf_annual) / ann_vol if ann_vol > 1e-9 else 0.0

    def _trail(n_bars: int) -> float | None:
        if len(nav) <= n_bars:
            return None
        return round(float(nav.iloc[-1] / nav.iloc[-1 - n_bars] - 1.0) * 100.0, 2)

    recent_1y = nav.tail(244)
    dd_1y = float(recent_1y.iloc[-1] / recent_1y.max() - 1.0) * 100.0

    return {
        "start_date": str(nav.index[0].date()),
        "end_date": str(nav.index[-1].date()),
        "n_days": int(len(nav)),
        "cum_ret_pct": round(cum_ret * 100.0, 2),
        "ann_ret_pct": round(ann_ret * 100.0, 2),
        "ann_vol_pct": round(ann_vol * 100.0, 2),
        "max_dd_pct": round(max_dd * 100.0, 2),
        "dd_from_1y_high_pct": round(dd_1y, 2),
        "sharpe": round(sharpe, 2),
        "ret_20d_pct": _trail(20),
        "ret_60d_pct": _trail(60),
        "ret_244d_pct": _trail(244),
    }


def analyze_portfolio(cfg: dict, nav_map: dict[str, pd.Series], macro: dict | None = None) -> dict:
    """纯计算函数（便于离线单元测试）：基于持仓金额与累计净值计算组合指标。"""
    holdings = cfg.get("holdings", [])
    total_amt = sum(float(h.get("amount_cny", 0.0)) for h in holdings)
    if total_amt <= 0:
        raise ValueError("持仓总金额必须 > 0")

    group_amts: dict[str, float] = {}
    fund_rows = []
    weights: dict[str, float] = {}
    for h in holdings:
        code = h["code"]
        amt = float(h["amount_cny"])
        w = amt / total_amt
        weights[code] = w
        grp = h.get("asset_group", "other")
        group_amts[grp] = group_amts.get(grp, 0.0) + amt

        nav = nav_map.get(code)
        m = _series_metrics(nav) if nav is not None and len(nav) > 1 else {}
        fund_rows.append({
            "code": code,
            "name": h["name"],
            "asset_group": grp,
            "sub_class": h.get("sub_class", ""),
            "amount_cny": round(amt, 2),
            "weight_pct": round(w * 100.0, 2),
            "latest_nav": round(float(nav.iloc[-1]), 4) if nav is not None and len(nav) else None,
            "latest_date": str(nav.index[-1].date()) if nav is not None and len(nav) else None,
            "metrics": m,
        })

    group_weights = {k: round(v / total_amt, 4) for k, v in group_amts.items()}
    target = cfg.get("target_allocation", {})
    band = float(target.get("rebalance_band", 0.05))
    drifts = {}
    for grp in ("equity", "bond"):
        if grp in target:
            actual = group_weights.get(grp, 0.0)
            tgt = float(target[grp])
            diff = actual - tgt
            drifts[grp] = {
                "actual_pct": round(actual * 100.0, 2),
                "target_pct": round(tgt * 100.0, 2),
                "drift_pp": round(diff * 100.0, 2),
                "breach": abs(diff) >= band,
            }

    # 公共交易日区间内的组合回测、相关性与方差贡献
    available = {c: s for c, s in nav_map.items() if c in weights and s is not None and len(s) > 5}
    portfolio_metrics = {}
    corr_matrix = {}
    risk_contrib_pct = {}
    if len(available) >= 1:
        nav_df = pd.DataFrame(available).sort_index().ffill().dropna()
        if len(nav_df) >= 20:
            rets = nav_df.pct_change().dropna()
            avail_w = np.array([weights[c] for c in nav_df.columns], dtype=float)
            avail_w = avail_w / avail_w.sum()

            port_ret = rets.values @ avail_w
            port_nav = pd.Series(np.cumprod(1.0 + port_ret), index=rets.index)
            portfolio_metrics = _series_metrics(port_nav)
            portfolio_metrics["common_start"] = str(nav_df.index[0].date())
            portfolio_metrics["common_end"] = str(nav_df.index[-1].date())

            corr = rets.corr().round(3)
            corr_matrix = {c: {c2: float(corr.loc[c, c2]) for c2 in corr.columns} for c in corr.columns}

            cov = rets.cov().values * 244.0
            port_var = float(avail_w @ cov @ avail_w)
            if port_var > 0:
                mrc = cov @ avail_w
                rc = avail_w * mrc / port_var
                risk_contrib_pct = {c: round(float(v) * 100.0, 1) for c, v in zip(nav_df.columns, rc)}

    # 债基端风控护栏汇总（中短债占债基比例 + 中长纯债近1年最大当前回撤）
    bond_total = group_amts.get("bond", 0.0)
    short_bond_amt = sum(
        float(h.get("amount_cny", 0.0)) for h in holdings
        if h.get("asset_group") == "bond" and "short" in str(h.get("sub_class", ""))
    )
    short_bond_share_pct = round(short_bond_amt / bond_total * 100.0, 1) if bond_total > 0 else None
    long_bond_dds = [
        r["metrics"]["dd_from_1y_high_pct"]
        for r in fund_rows
        if r["asset_group"] == "bond"
        and "short" not in str(r.get("sub_class", ""))
        and r.get("metrics", {}).get("dd_from_1y_high_pct") is not None
    ]
    worst_long_bond_dd_1y = round(min(long_bond_dds), 2) if long_bond_dds else None
    bond_guardrail = {
        "short_bond_share_pct": short_bond_share_pct,
        "min_short_bond_share_pct": round(float(target.get("min_short_bond_share_of_bond", 0.40)) * 100.0, 1),
        "worst_long_bond_dd_1y_pct": worst_long_bond_dd_1y,
    }

    return {
        "generated_at": datetime.now(BEIJING).isoformat(timespec="seconds"),
        "total_amount_cny": round(total_amt, 2),
        "n_holdings": len(holdings),
        "group_weights": group_weights,
        "rebalance_band_pct": round(band * 100.0, 1),
        "drifts": drifts,
        "holdings": fund_rows,
        "portfolio_common_metrics": portfolio_metrics,
        "correlation": corr_matrix,
        "risk_contribution_pct": risk_contrib_pct,
        "bond_guardrail": bond_guardrail,
        "sector_positions": cfg.get("sector_positions", {}),
        "macro": macro or {},
    }


def format_summary(state: dict) -> str:
    lines = [
        "=" * 64,
        f"  个人持仓组合监控  （总计 ¥{state['total_amount_cny']:,.2f}，共 {state['n_holdings']} 只）",
        "=" * 64,
    ]
    for grp, info in state.get("drifts", {}).items():
        flag = "⚠️ 超出再平衡阈值" if info["breach"] else "正常"
        lines.append(
            f"  {grp:6s}: 当前 {info['actual_pct']:5.1f}% | 目标 {info['target_pct']:5.1f}% | "
            f"偏离 {info['drift_pp']:+5.2f}pp ({flag})"
        )
    lines.append("")
    lines.append("  [单基金明细]")
    for h in state.get("holdings", []):
        m = h.get("metrics", {})
        rc = state.get("risk_contribution_pct", {}).get(h["code"])
        rc_s = f" 风险贡献 {rc:.1f}%" if rc is not None else ""
        lines.append(
            f"  - {h['code']} {h['name']}: ¥{h['amount_cny']:,.2f} ({h['weight_pct']:.1f}%)"
            f" | 截至 {h.get('latest_date')} | 年化 {m.get('ann_ret_pct', 'N/A')}% "
            f"波动 {m.get('ann_vol_pct', 'N/A')}% 回撤 {m.get('max_dd_pct', 'N/A')}%{rc_s}"
        )
    pm = state.get("portfolio_common_metrics", {})
    if pm:
        lines.append("")
        lines.append(f"  [组合整体表现 ({pm['common_start']} ~ {pm['common_end']}, {pm['n_days']} 交易日)]")
        lines.append(
            f"  累计 {pm['cum_ret_pct']:+.2f}% | 年化 {pm['ann_ret_pct']:+.2f}% | "
            f"年化波动 {pm['ann_vol_pct']:.2f}% | 最大回撤 {pm['max_dd_pct']:.2f}% | Sharpe {pm['sharpe']:.2f}"
        )
        lines.append(
            f"  近20日 {pm.get('ret_20d_pct')}% | 近60日 {pm.get('ret_60d_pct')}% | 近1年 {pm.get('ret_244d_pct')}%"
        )
    corr = state.get("correlation", {})
    if corr:
        lines.append("")
        lines.append("  [日收益相关性矩阵]")
        codes = list(corr.keys())
        lines.append("    " + "  ".join(f"{c:>8s}" for c in [""] + codes))
        for c in codes:
            lines.append("    " + f"{c:>8s}  " + "  ".join(f"{corr[c][c2]:+8.3f}" for c2 in codes))
    macro = state.get("macro", {})
    if macro:
        lines.append("")
        lines.append("  [股债宏观背景（参考，非择时指令）]")
        if "cn10y" in macro:
            lines.append(
                f"  中债10Y {macro['cn10y']:.3f}% (20日变化 {macro.get('cn10y_chg_20d_bp', 'N/A')}bp, "
                f"10Y-2Y利差 {macro.get('cn_term_spread_bp', 'N/A')}bp) | "
                f"美债10Y {macro.get('us10y', 'N/A')}%"
            )
        if "all_a_erp_pct" in macro:
            lines.append(
                f"  全A中位PE {macro['all_a_median_pe']:.2f} ({macro['all_a_pe_date']}) | "
                f"全A股债性价比 ERP = {macro['all_a_erp_pct']:+.2f}%"
            )
    return "\n".join(lines)


def main() -> int:
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if not HOLDINGS_PATH.exists():
        print(
            f"[portfolio] 未找到本地持仓文件 {HOLDINGS_PATH}（个人持仓仅保留本机，不上传仓库）。\n"
            f"请复制 config/portfolio_holdings.example.json 为 config/portfolio_holdings.json 后再运行。"
        )
        return 0
    cfg = load_holdings_config()
    nav_map: dict[str, pd.Series] = {}
    for h in cfg.get("holdings", []):
        code = h["code"]
        try:
            nav_map[code] = fetch_fund_cum_nav(code)
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] 基金 {code} 净值拉取失败: {e}")

    macro = fetch_macro_context()
    state = analyze_portfolio(cfg, nav_map, macro=macro)
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print(format_summary(state))
    print(f"\n[saved] {STATE_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
