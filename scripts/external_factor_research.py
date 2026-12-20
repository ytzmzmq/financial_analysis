# -*- coding: utf-8 -*-
"""外部来源因子调研与严格防过拟合/防泄露验证脚本。

设计纪律（严格遵循 MODEL_AUDIT_2026-10-24.md 与 DECISION_MEMO_2027-04.md）：
1. 预注册（Pre-registration）：全部 9 个外部来源因子、经济学假设、方向系数均在
   接触样本外数据之前写死，不允许事后翻向。
2. 防前视泄露（No Look-Ahead）：
   - 月频全A估值（stock_a_ttm_lyr / stock_a_all_pb）按月末次月 15 日可得对齐；
   - 日频利率/期货/指数对齐至周频（W-FRI）后再整体滞后 1 期（仅用 <=T 的已收盘信息）；
   - 所有分位/标准化均采用纯过去滚动窗口，不使用全样本均值/标准差。
3. 诚实统计推断（Honest Overlapping-Return Inference）：
   - 13 周前瞻收益存在 12/13 重叠，禁止使用 iid t-test / iid bootstrap；
   - 采用 Newey-West HAC 标准误（maxlags=13）计算 t 值与 p 值；
   - 采用移动块自助法（Moving-Block Bootstrap，block_len=13 周，2000 次）计算
     Top-25% 条件超额收益（Uplift）的 95% 置信区间；
   - 对全部 9 因子 × 3 标的 = 27 组检验实施 Benjamini-Hochberg FDR 多重检验校正。
4. 严格训练/测试分离：
   - 训练期：2014-01-01 ~ 2021-12-31（内部再拆 2014-2017 与 2018-2021 检前后半一致）
   - 样本外测试期：2022-01-01 ~ 最新完整 13 周前瞻收益周（仅单次终评，不调参）。
5. 治理边界：本脚本仅输出研究报告，不修改医药 V5.2 或农业 V1.3 冻结模型配置。

用法：
    py -3.12 -X utf8 scripts/external_factor_research.py
"""
from __future__ import annotations

import io
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import akshare as ak
import numpy as np
import pandas as pd
import statsmodels.api as sm
from scipy import stats

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from src.models.factor_optimizer import block_bootstrap_ci  # noqa: E402

BEIJING = timezone(timedelta(hours=8))
TRAIN_START = pd.Timestamp("2014-01-01")
TRAIN_END = pd.Timestamp("2021-12-31")
TRAIN_MID = pd.Timestamp("2018-01-01")
TEST_START = pd.Timestamp("2022-01-01")
HORIZON_WEEKS = 13

# 预注册外部来源因子：(方向系数, 中文名, 经济学机制)
# 方向系数 +1 = 因子原始值越高越看多；-1 = 原始值越低越看多（计算时统一乘方向系数）
FACTOR_SPECS: dict[str, tuple[int, str, str]] = {
    "cn_erp": (
        +1,
        "全A股债性价比(ERP)",
        "1/全A中位PE(TTM) - 中债10Y；越高代表权益相对国债越便宜(Fed Model/Campbell-Shiller)",
    ),
    "cn_pb_low": (
        -1,
        "全A中位PB历史分位",
        "全A中位数PB滚动5年分位；越低代表系统性估值冰点",
    ),
    "cn_term_spread": (
        +1,
        "中债期限利差(10Y-2Y)",
        "收益率曲线陡峭化反映货币宽松与早期复苏预期",
    ),
    "cn10y_chg_13w": (
        -1,
        "中债10Y利率13周变化",
        "国内无风险利率下行降低贴现率，利好长久期成长与类债红利资产",
    ),
    "us10y_chg_13w": (
        -1,
        "美债10Y利率13周变化",
        "全球无风险利率下行缓解估值与外资流出压力（医药/创新药长久期敏感）",
    ),
    "us_cn_spread_chg": (
        -1,
        "中美10Y利差13周变化",
        "美中利差收窄缓解人民币与北向资金外流压力",
    ),
    "cu_au_mom_13w": (
        +1,
        "国内铜金比(CU0/AU0)13周动量",
        "铜金比上行反映实体需求与再通胀风险偏好升温",
    ),
    "gold_mom_13w": (
        -1,
        "沪金(AU0)13周动量",
        "黄金急涨通常伴随避险升温，对权益风险资产偏逆风",
    ),
    "style_div_rel_26w": (
        -1,
        "红利低波/沪深300相对强弱(26周)",
        "防御风格极端拥挤后的均值回归（越高代表红利相对大盘超涨）",
    ),
}

TARGETS: dict[str, str] = {
    "med_801150": "申万医药生物(801150)",
    "agri_801010": "申万农林牧渔(801010)",
    "hldb_H30269": "中证红利低波(H30269)",
}


def _to_weekly_last(s: pd.Series) -> pd.Series:
    s = s.dropna().sort_index()
    s = s[~s.index.duplicated(keep="last")]
    return s.resample("W-FRI").last().dropna()


def _macro_monthly_to_weekly(s: pd.Series, calendar: pd.DatetimeIndex) -> pd.Series:
    """月频指标按月末+15自然日可得（严格防前视）传播到周频日历。"""
    s = s.dropna().sort_index()
    s = s[~s.index.duplicated(keep="last")]
    avail_idx = s.index + pd.offsets.MonthEnd(0) + pd.Timedelta(days=15)
    avail = pd.Series(s.values, index=avail_idx).sort_index()
    avail = avail[~avail.index.duplicated(keep="last")]
    union = avail.index.union(calendar).sort_values()
    return avail.reindex(union).ffill().reindex(calendar)


def load_all_series() -> tuple[dict[str, pd.Series], pd.DataFrame]:
    """拉取 3 个目标指数与全部外部原始序列，统一对齐为无前视周频（W-FRI）。"""
    print("[1/4] 拉取目标指数与外部数据源...")

    # 目标 1: 申万医药 801150
    sw_med = ak.index_hist_sw(symbol="801150", period="day")
    sw_med["date"] = pd.to_datetime(sw_med["日期"]).dt.normalize()
    med_w = _to_weekly_last(sw_med.set_index("date")["收盘"].astype(float))

    # 目标 2: 申万农林牧渔 801010（优先在线，失败读仓库缓存）
    try:
        sw_ag = ak.index_hist_sw(symbol="801010", period="day")
        sw_ag["date"] = pd.to_datetime(sw_ag["日期"]).dt.normalize()
        agri_w = _to_weekly_last(sw_ag.set_index("date")["收盘"].astype(float))
    except Exception:
        cache_p = ROOT / "agriculture" / "data" / "raw" / "cache" / "sw_801010.csv"
        sw_ag = pd.read_csv(cache_p, index_col=0, parse_dates=True)
        agri_w = _to_weekly_last(sw_ag["close"].astype(float))

    # 目标 3: 中证红利低波 H30269
    cs_hldb = ak.stock_zh_index_hist_csindex(symbol="H30269", start_date="20140101", end_date="20261231")
    cs_hldb["date"] = pd.to_datetime(cs_hldb["日期"]).dt.normalize()
    hldb_w = _to_weekly_last(cs_hldb.set_index("date")["收盘"].astype(float))

    # 沪深300（用于风格相对强弱）
    hs300 = ak.stock_zh_index_daily(symbol="sh000300")
    hs300["date"] = pd.to_datetime(hs300["date"]).dt.normalize()
    hs300_w = _to_weekly_last(hs300.set_index("date")["close"].astype(float))

    # 中美国债收益率
    rates = ak.bond_zh_us_rate(start_date="20140101")
    rates["date"] = pd.to_datetime(rates["日期"]).dt.normalize()
    rates = rates.set_index("date").sort_index()
    cn10y_w = _to_weekly_last(pd.to_numeric(rates["中国国债收益率10年"], errors="coerce"))
    cn2y_w = _to_weekly_last(pd.to_numeric(rates["中国国债收益率2年"], errors="coerce"))
    us10y_w = _to_weekly_last(pd.to_numeric(rates["美国国债收益率10年"], errors="coerce"))

    # 国内黄金 / 铜主力连续
    au = ak.futures_main_sina(symbol="AU0", start_date="20140101", end_date="20261231")
    au["date"] = pd.to_datetime(au["日期"]).dt.normalize()
    au_w = _to_weekly_last(pd.to_numeric(au.set_index("date")["收盘价"], errors="coerce"))

    cu = ak.futures_main_sina(symbol="CU0", start_date="20140101", end_date="20261231")
    cu["date"] = pd.to_datetime(cu["日期"]).dt.normalize()
    cu_w = _to_weekly_last(pd.to_numeric(cu.set_index("date")["收盘价"], errors="coerce"))

    # 全A中位数 PE / PB（月频 → 次月15日可得）
    pe_df = ak.stock_a_ttm_lyr()
    pe_df["date"] = pd.to_datetime(pe_df["date"]).dt.normalize()
    pe_m = pd.to_numeric(pe_df.set_index("date")["middlePETTM"], errors="coerce").dropna()

    pb_df = ak.stock_a_all_pb()
    pb_df["date"] = pd.to_datetime(pb_df["date"]).dt.normalize()
    pb_m = pd.to_numeric(pb_df.set_index("date")["middlePB"], errors="coerce").dropna()

    # 统一周频主日历（以 2014 起三标的公共区间为准）
    cal = med_w.index.intersection(agri_w.index).intersection(hldb_w.index)
    cal = cal[cal >= TRAIN_START].sort_values()

    targets = {
        "med_801150": med_w.reindex(cal),
        "agri_801010": agri_w.reindex(cal),
        "hldb_H30269": hldb_w.reindex(cal),
    }

    # 构建外部因子（全部严格使用 <=T 可得信息；外部日频源整体再 shift(1) 避免同日未收盘前视）
    f = pd.DataFrame(index=cal)
    cn10_a = cn10y_w.reindex(cal).ffill().shift(1)
    cn2_a = cn2y_w.reindex(cal).ffill().shift(1)
    us10_a = us10y_w.reindex(cal).ffill().shift(1)
    au_a = au_w.reindex(cal).ffill().shift(1)
    cu_a = cu_w.reindex(cal).ffill().shift(1)
    hldb_a = hldb_w.reindex(cal).ffill()
    hs300_a = hs300_w.reindex(cal).ffill()

    pe_a = _macro_monthly_to_weekly(pe_m, cal)
    pb_a = _macro_monthly_to_weekly(pb_m, cal)

    f["cn_erp"] = (1.0 / pe_a) - (cn10_a / 100.0)
    f["cn_pb_low"] = pb_a.rolling(260, min_periods=52).rank(pct=True)
    f["cn_term_spread"] = cn10_a - cn2_a
    f["cn10y_chg_13w"] = cn10_a.diff(13)
    f["us10y_chg_13w"] = us10_a.diff(13)
    f["us_cn_spread_chg"] = (us10_a - cn10_a).diff(13)
    f["cu_au_mom_13w"] = (cu_a / au_a).pct_change(13)
    f["gold_mom_13w"] = au_a.pct_change(13)
    f["style_div_rel_26w"] = (hldb_a / hs300_a).pct_change(26)

    # 按预注册方向统一：值越大越看多
    for col, (direction, _, _) in FACTOR_SPECS.items():
        f[col] = f[col] * direction

    print(f"  公共周频样本: {cal[0].date()} ~ {cal[-1].date()} ({len(cal)} 周)")
    return targets, f


def _hac_rank_slope(factor_s: pd.Series, fwd_ret: pd.Series, maxlags: int = HORIZON_WEEKS) -> tuple[float, float, float]:
    """滚动分位(0~1) → 13周前瞻收益的 OLS + Newey-West HAC 检验。"""
    valid = factor_s.notna() & fwd_ret.notna()
    if valid.sum() < 40:
        return np.nan, np.nan, np.nan
    x = factor_s[valid].values
    y = fwd_ret[valid].values
    X = sm.add_constant(x)
    res = sm.OLS(y, X).fit(cov_type="HAC", cov_kwds={"maxlags": maxlags})
    return float(res.params[1]), float(res.tvalues[1]), float(res.pvalues[1])


def _bh_fdr(pvals: list[float]) -> list[float]:
    """Benjamini-Hochberg FDR 校正 q 值。"""
    n = len(pvals)
    arr = np.array([1.0 if np.isnan(p) else p for p in pvals], dtype=float)
    order = np.argsort(arr)
    q = np.empty(n, dtype=float)
    prev = 1.0
    for rank_idx in range(n - 1, -1, -1):
        i = order[rank_idx]
        val = min(prev, arr[i] * n / (rank_idx + 1))
        q[i] = val
        prev = val
    return [float(x) if not np.isnan(p) else np.nan for x, p in zip(q, pvals)]


def evaluate_all(targets: dict[str, pd.Series], factors: pd.DataFrame) -> pd.DataFrame:
    """按严格训练/测试分离执行全部 9×3=27 组检验。"""
    print("[2/4] 执行严格训练段筛选 + 移动块自助 + HAC + FDR 校正...")
    rows = []

    for tgt_key, px in targets.items():
        fwd = (px.shift(-HORIZON_WEEKS) / px - 1.0) * 100.0  # 13 周前瞻收益(%)
        # 严格分离：训练样本的最后 13 周前瞻收益不得跨入测试期（<= TRAIN_END）
        train_cutoff = TRAIN_END - pd.Timedelta(weeks=HORIZON_WEEKS)
        train_mask = (px.index >= TRAIN_START) & (px.index <= train_cutoff) & fwd.notna()
        half1_mask = train_mask & (px.index < TRAIN_MID)
        half2_mask = train_mask & (px.index >= TRAIN_MID)
        test_mask = (px.index >= TEST_START) & fwd.notna()

        e_uncond_tr = float(fwd[train_mask].mean())
        e_uncond_te = float(fwd[test_mask].mean())

        for fname, (direction, cn_name, _) in FACTOR_SPECS.items():
            raw = factors[fname]
            # 纯过去 3 年滚动分位（避免使用全样本分布）
            rk = raw.rolling(156, min_periods=52).rank(pct=True)

            # 训练段 HAC 回归
            slope_tr, t_tr, p_tr = _hac_rank_slope(rk[train_mask], fwd[train_mask])

            # 训练段 Top-25% 触发信号（rk >= 0.75）的移动块自助 Uplift CI
            tr_valid = train_mask & rk.notna()
            top_tr = tr_valid & (rk >= 0.75)
            uplift_series_tr = (fwd[top_tr] - e_uncond_tr).values
            uplift_tr = float(np.mean(uplift_series_tr)) if len(uplift_series_tr) else np.nan
            bci_lo_tr, bci_hi_tr = block_bootstrap_ci(uplift_series_tr, block_len=HORIZON_WEEKS)

            # 前后半一致（训练期内部）
            h1_top = half1_mask & rk.notna() & (rk >= 0.75)
            h2_top = half2_mask & rk.notna() & (rk >= 0.75)
            up_h1 = float(fwd[h1_top].mean() - fwd[half1_mask].mean()) if h1_top.sum() >= 5 else np.nan
            up_h2 = float(fwd[h2_top].mean() - fwd[half2_mask].mean()) if h2_top.sum() >= 5 else np.nan
            half_consistent = bool(
                not np.isnan(up_h1) and not np.isnan(up_h2) and up_h1 > 0 and up_h2 > 0
            )

            # 样本外测试期（2022-01 ~ 2026-09，单次终评，不调参）
            slope_te, t_te, p_te = _hac_rank_slope(rk[test_mask], fwd[test_mask])
            te_valid = test_mask & rk.notna()
            top_te = te_valid & (rk >= 0.75)
            uplift_series_te = (fwd[top_te] - e_uncond_te).values
            uplift_te = float(np.mean(uplift_series_te)) if len(uplift_series_te) else np.nan
            bci_lo_te, bci_hi_te = block_bootstrap_ci(uplift_series_te, block_len=HORIZON_WEEKS)

            rows.append({
                "target": tgt_key,
                "target_name": TARGETS[tgt_key],
                "factor": fname,
                "factor_name": cn_name,
                "dir": direction,
                "n_train": int(tr_valid.sum()),
                "t_hac_train": t_tr,
                "p_hac_train": p_tr,
                "uplift_train": uplift_tr,
                "bci_lo_train": bci_lo_tr,
                "bci_hi_train": bci_hi_tr,
                "up_h1": up_h1,
                "up_h2": up_h2,
                "half_ok": half_consistent,
                "n_test": int(te_valid.sum()),
                "t_hac_test": t_te,
                "p_hac_test": p_te,
                "uplift_test": uplift_te,
                "bci_lo_test": bci_lo_te,
                "bci_hi_test": bci_hi_te,
            })

    res = pd.DataFrame(rows)
    res["q_fdr_train"] = _bh_fdr(res["p_hac_train"].tolist())
    # 严格训练期准入门槛：
    # 1) 方向正确且 HAC t >= 2.0 且 FDR q < 0.10
    # 2) 移动块自助 95% CI 下限 > 0
    # 3) 训练期前后半段同向为正
    res["train_pass"] = (
        (res["t_hac_train"] >= 2.0)
        & (res["q_fdr_train"] < 0.10)
        & (res["bci_lo_train"] > 0)
        & res["half_ok"]
    )
    res["oos_confirm"] = (
        res["train_pass"]
        & (res["t_hac_test"] >= 1.96)
        & (res["uplift_test"] > 0)
        & (res["bci_lo_test"] > 0)
    )
    return res


def render_report(res: pd.DataFrame, targets: dict[str, pd.Series]) -> str:
    now_str = datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M")
    cal = next(iter(targets.values())).index
    n_pass_tr = int(res["train_pass"].sum())
    n_oos = int(res["oos_confirm"].sum())

    lines = [
        f"# 外部来源因子调研与严格验证报告（{now_str}）",
        "",
        "> **治理声明**：本报告仅作客观研究验证，**不改动**医药 V5.2 与农业 V1.3 冻结配置（冻结期至 2027-04-30，见 `DECISION_MEMO_2027-04.md`）。",
        "",
        "## 一、验证协议（防泄露 + 防过拟合）",
        "",
        f"- **公共周频区间**：`{cal[0].date()} ~ {cal[-1].date()}`（{len(cal)} 周），前瞻周期 **13 周**",
        f"- **严格切分**：训练期 `2014-01-01 ~ 2021-12-31`（前瞻收益截断至 2021-09-30 防止跨界泄露；内部拆 2014–2017 / 2018–2021）；样本外测试期 `2022-01-01` 起（单次终评，不调参）",
        "- **防前视对齐**：月频全A PE/PB 按月末 +15 自然日可得；日频利率/期货周频化后再滞后 1 周；分位采用纯过去 3 年（156 周）滚动秩",
        "- **诚实方差与多重检验**：OLS 回归采用 **Newey-West HAC（lag=13）**；Top-25% Uplift 采用 **Moving-Block Bootstrap（block_len=13 周，2000 次）**；全部 27 组检验做 **Benjamini-Hochberg FDR** 校正",
        "- **训练期通过门槛**：`t_HAC ≥ 2.0` ∧ `FDR q < 0.10` ∧ `块自助 CI 下限 > 0` ∧ 训练期前后半段 Uplift 均 > 0",
        "- **样本外确认门槛**：训练期通过 ∧ 测试期 `t_HAC ≥ 1.96` ∧ `Uplift > 0` ∧ `测试期块自助 CI 下限 > 0`",
        "",
        f"## 二、总览结论：训练期通过 **{n_pass_tr}/27**，样本外确认 **{n_oos}/27**",
        "",
    ]

    passed_oos = res[res["oos_confirm"]]
    if len(passed_oos) > 0:
        lines.append("**通过严格样本外确认的因子-标的组合：**")
        for _, r in passed_oos.iterrows():
            lines.append(
                f"- `{r['factor']}`（{r['factor_name']}）→ **{r['target_name']}**："
                f"训练 t_HAC={r['t_hac_train']:+.2f} (q={r['q_fdr_train']:.3f}), Uplift={r['uplift_train']:+.1f}% "
                f"CI=[{r['bci_lo_train']:+.1f}%, {r['bci_hi_train']:+.1f}%]；"
                f"样本外 t_HAC={r['t_hac_test']:+.2f}, Uplift={r['uplift_test']:+.1f}% "
                f"CI=[{r['bci_lo_test']:+.1f}%, {r['bci_hi_test']:+.1f}%]"
            )
    else:
        lines.append("**无任何单一外部因子同时通过训练期严格门槛与 2022–2026 样本外确认。**")

    lines.append("")
    lines.append("## 三、分标的完整检验明细（27 组全部公开，避免幸存者偏差）")
    lines.append("")

    for tgt_key, tgt_name in TARGETS.items():
        sub = res[res["target"] == tgt_key].sort_values("t_hac_train", ascending=False)
        lines.append(f"### {tgt_name}")
        lines.append("")
        lines.append(
            "| 因子 | 名称 | 训练 t_HAC | FDR q | 训练 Uplift | 训练块CI | 前/后半 | 训练通过 | 样本外 t_HAC | 样本外 Uplift | 样本外块CI | 结论 |"
        )
        lines.append("|---|---|---:|---:|---:|---:|:---:|:---:|---:|---:|---:|:---:|")
        for _, r in sub.iterrows():
            btr = f"[{r['bci_lo_train']:+.1f},{r['bci_hi_train']:+.1f}]" if not np.isnan(r["bci_lo_train"]) else "NaN"
            bte = f"[{r['bci_lo_test']:+.1f},{r['bci_hi_test']:+.1f}]" if not np.isnan(r["bci_lo_test"]) else "NaN"
            h_str = f"{r['up_h1']:+.1f}/{r['up_h2']:+.1f}" if (not np.isnan(r["up_h1"]) and not np.isnan(r["up_h2"])) else "N/A"
            verdict = "**OOS PASS**" if r["oos_confirm"] else ("Train-only" if r["train_pass"] else "FAIL")
            lines.append(
                f"| `{r['factor']}` | {r['factor_name']} | {r['t_hac_train']:+.2f} | {r['q_fdr_train']:.3f} | "
                f"{r['uplift_train']:+.1f}% | {btr} | {h_str} | {'✓' if r['train_pass'] else '✗'} | "
                f"{r['t_hac_test']:+.2f} | {r['uplift_test']:+.1f}% | {bte} | {verdict} |"
            )
        lines.append("")

    return "\n".join(lines) + "\n"


def main() -> int:
    targets, factors = load_all_series()
    res = evaluate_all(targets, factors)
    md = render_report(res, targets)

    out_path = ROOT / "data" / "processed" / "external_factor_research.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(md, encoding="utf-8")
    print(f"[4/4] 报告已保存: {out_path}\n")
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
