"""
医药板块风险收益比监控器 V5.0

V5 新增: 五阶段因子优化框架 (factor_optimizer.py)
  - 评分卡: M1_skew_neg=6.0分, V1_price_5y_low=4.0分
  - 阈值: >=5.5分触发Armed
  - 独立机会: 6次, Uplift +8.0%, CI [+3.5%,+13.7%]

V4 功能:
  1. Triple Barrier 标签 (路径依赖, +8%/-5%, 13周)
  2. 五规则探测器 (RSI Wilder / DD / Cheap / Panic / Micro)
  3. 条件期望评估 E[ret|Armed] vs E[ret]
  4. 规则条件概率 P(A=1|B=1)
  5. 信号去重 (保留cluster第一条)
  6. Distance-to-Trigger (反推触发目标价)
  7. 三级警报 (silent/yellow/red)
  8. Bootstrap CI + Benchmark 对照 + 参数敏感性
"""
import pandas as pd
import numpy as np
from scipy.signal import argrelextrema

from src.models.indicators import rsi_wilder, macd_histogram


# ═══════════════════════════════════════════
# 1. Triple Barrier Labeling
# ═══════════════════════════════════════════

def triple_barrier_labels(prices: pd.Series,
                          horizon_weeks: int = 13,
                          upper_barrier_pct: float = 8.0,
                          lower_barrier_pct: float = -5.0) -> pd.DataFrame:
    """
    Triple Barrier 标签 (路径依赖, 纯前向)。

    在未来 horizon_weeks 内:
      - 先触及 +upper_barrier_pct → SUCCESS (label=1)
      - 先触及 -lower_barrier_pct → FAIL (label=-1)
      - 到期未触及任一 → NEUTRAL (label=0)

    不使用任何未来函数——标签仅取决于 T 之后的实际价格路径。
    中性样本表示"方向不明", 在评估中可排除或单独处理。
    """
    prices = prices.sort_index()
    n = len(prices)
    labels = np.zeros(n, dtype=int)
    returns = np.full(n, np.nan)
    hit_barrier = np.full(n, np.nan, dtype=object)

    for i in range(n):
        entry = prices.iloc[i]
        end_idx = min(i + horizon_weeks, n - 1)
        if end_idx <= i + 1:
            continue

        fut = prices.iloc[i + 1:end_idx + 1]
        ret_series = (fut / entry - 1) * 100

        # 检查哪个barrier先被触及
        upper_hit = None
        lower_hit = None
        for j, r in enumerate(ret_series):
            if upper_hit is None and r >= upper_barrier_pct:
                upper_hit = j
            if lower_hit is None and r <= lower_barrier_pct:
                lower_hit = j
            if upper_hit is not None and lower_hit is not None:
                break

        returns[i] = ret_series.iloc[-1]  # 最终收益

        if upper_hit is not None and lower_hit is not None:
            if upper_hit < lower_hit:
                labels[i] = 1; hit_barrier[i] = 'upper'
            else:
                labels[i] = -1; hit_barrier[i] = 'lower'
        elif upper_hit is not None:
            labels[i] = 1; hit_barrier[i] = 'upper'
        elif lower_hit is not None:
            labels[i] = -1; hit_barrier[i] = 'lower'
        else:
            labels[i] = 0; hit_barrier[i] = 'neutral'

    return pd.DataFrame({
        'price': prices.values,
        'label': labels,
        'forward_ret': returns,
        'barrier': hit_barrier,
        'label_desc': ['success' if l == 1 else 'fail' if l == -1 else 'neutral' for l in labels],
    }, index=prices.index)


def collapse_labels(labels: pd.DataFrame, max_gap_weeks: int = 4) -> pd.DataFrame:
    """
    连续的同向标签合并为一个机会。
    例如连续 6 周 success → 合并为 1 个 opportunities。
    避免 Recall 分母被人为放大。
    """
    result = labels.copy()
    result['label_collapsed'] = result['label']

    for label_val in [1, -1]:
        mask = (result['label'] == label_val)
        dates = result[mask].index
        if len(dates) < 2:
            continue
        clusters = []
        current = [dates[0]]
        for d in dates[1:]:
            if (d - current[-1]).days <= max_gap_weeks * 7:
                current.append(d)
            else:
                clusters.append(current)
                current = [d]
        clusters.append(current)
        for cluster in clusters:
            for d in cluster[1:]:  # 同一 cluster 内保留第一条, 其余清零
                result.loc[d, 'label_collapsed'] = 0

    return result


# ═══════════════════════════════════════════
# 2. 五规则探测器
# ═══════════════════════════════════════════

class TurningPointDetector:

    def compute(self, med_w: pd.Series,
                pe_data: pd.Series | None = None,
                etf_shares: pd.Series | None = None) -> pd.DataFrame:
        df = pd.DataFrame(index=med_w.index)
        df['price'] = med_w

        df['rsi'] = rsi_wilder(med_w, 14)
        df['rule_rsi'] = (df['rsi'] < 30).astype(int)

        df['drawdown_13w'] = (med_w / med_w.rolling(13).max() - 1) * 100
        df['rule_dd'] = (df['drawdown_13w'] < -10).astype(int)

        if pe_data is not None and len(pe_data.dropna()) > 100:
            df['val_pct_5y'] = pe_data.rolling(260, min_periods=52).rank(pct=True) * 100
        else:
            df['val_pct_5y'] = med_w.rolling(260, min_periods=52).rank(pct=True) * 100
        df['rule_cheap'] = (df['val_pct_5y'] < 15).astype(int)

        df['skew_13w'] = med_w.pct_change().rolling(13).skew()
        df['vol_annual'] = med_w.pct_change().rolling(13).std() * np.sqrt(52) * 100
        df['vol_80pct'] = df['vol_annual'].rolling(130, min_periods=52).quantile(0.8)
        df['rule_panic'] = ((df['skew_13w'] < -1) | (df['vol_annual'] > df['vol_80pct'])).astype(int)

        df['rule_micro'] = 0
        if etf_shares is not None and len(etf_shares.dropna()) > 20:
            sw = etf_shares.resample('W-FRI').last().reindex(med_w.index).ffill()
            df['rule_micro'] = ((sw.pct_change(4) * 100 > 2) & (med_w.pct_change(4) * 100 < 0)).astype(int)

        df['score'] = df[['rule_rsi','rule_dd','rule_cheap','rule_panic','rule_micro']].sum(axis=1)
        df['armed'] = (df['score'] >= 2).astype(int)

        df['macd_hist'] = macd_histogram(med_w)
        df['macd_stable'] = (df['macd_hist'] >= df['macd_hist'].shift(1)).astype(int)
        df['above_ma2'] = (med_w > med_w.rolling(2).mean()).astype(int)
        df['right_confirm'] = ((df['macd_stable'] == 1) | (df['above_ma2'] == 1)).astype(int)
        df['buy_signal'] = ((df['armed'] == 1) & (df['right_confirm'] == 1)).astype(int)

        return df

    # _rsi_wilder 和 _macd_histogram 已移至 src/models/indicators.py
    # 通过顶部 import 使用


class V5Detector:
    """V5.0 优化版探测器: 3因子评分卡 (偏度4.5 + 融资背离3.0 + 估值冰点2.5)"""

    V5_SCORECARD = {"M1_skew_neg": 4.5, "S3_margin_diverge": 3.0, "V1_price_5y_low": 2.5}
    V5_THRESHOLD = 3.5  # 历史8次独立机会, Uplift +8.5%, CI [+3.8%,+13.9%]

    def __init__(self):
        pass

    def compute(self, med_w: pd.Series, vol_w: pd.Series = None,
                margin_w: pd.Series = None) -> pd.DataFrame:
        from src.models.factor_optimizer import build_factor_pool

        pool = build_factor_pool(med_w, vol_w=vol_w, margin_w=margin_w)
        df = pd.DataFrame(index=med_w.index)
        df["price"] = med_w
        df["rsi"] = rsi_wilder(med_w, 14)
        df["drawdown_13w"] = (med_w / med_w.rolling(13).max() - 1) * 100
        df["skew_13w"] = med_w.pct_change().rolling(13).skew()
        df["val_pct_5y"] = med_w.rolling(260, min_periods=52).rank(pct=True) * 100
        df["vol_annual"] = med_w.pct_change().rolling(13).std() * np.sqrt(52) * 100

        df["score"] = 0.0
        for f, w in self.V5_SCORECARD.items():
            if f in pool.columns:
                df["score"] += pool[f] * w
        df["score"] = df["score"].round(1)

        df["rule_M1"] = pool.get("M1_skew_neg", pd.Series(0, index=df.index))
        df["rule_V1"] = pool.get("V1_price_5y_low", pd.Series(0, index=df.index))
        df["rule_S3"] = pool.get("S3_margin_diverge", pd.Series(0, index=df.index))

        df["armed"] = (df["score"] >= self.V5_THRESHOLD).astype(int)
        df["macd_hist"] = macd_histogram(med_w)
        df["macd_stable"] = (df["macd_hist"] >= df["macd_hist"].shift(1)).astype(int)
        df["above_ma2"] = (med_w > med_w.rolling(2).mean()).astype(int)
        df["right_confirm"] = ((df["macd_stable"] == 1) | (df["above_ma2"] == 1)).astype(int)
        df["buy_signal"] = ((df["armed"] == 1) & (df["right_confirm"] == 1)).astype(int)

        return df


# ═══════════════════════════════════════════
# 3. Bootstrap CI
# ═══════════════════════════════════════════

def bootstrap_ci(data: np.ndarray, statistic_fn, n_iter: int = 2000,
                 confidence: float = 0.95, seed: int = 42) -> dict:
    if len(data) < 4:
        return {'mean': np.nan, 'ci_low': np.nan, 'ci_high': np.nan,
                'n_too_small': True}
    rng = np.random.RandomState(seed)
    stats = []
    n = len(data)
    for _ in range(n_iter):
        idx = rng.choice(n, size=n, replace=True)
        try:
            stats.append(statistic_fn(data[idx]))
        except Exception:
            continue
    stats = np.array(stats)
    alpha = (1 - confidence) / 2
    return {
        'mean': np.mean(stats), 'std': np.std(stats),
        'ci_low': np.percentile(stats, alpha * 100),
        'ci_high': np.percentile(stats, (1 - alpha) * 100),
        'n_too_small': False,
    }


# ═══════════════════════════════════════════
# 4. 信号去重 (保留cluster内第一条, 最早可操作)
# ═══════════════════════════════════════════

def collapse_signals(signal_series: pd.Series,
                     max_gap_weeks: int = 4) -> pd.Series:
    """
    连续信号（间隔 < max_gap_weeks）合并为一个交易机会。

    保留每个 cluster 的**第一条**信号（最早可操作信号）。
    注意：不使用"最高 score"——在实盘中 cluster 结束前无法判断哪条是最高分，
    事后选最高分属于前瞻偏差。
    """
    result = signal_series.copy() * 0
    sig_dates = signal_series[signal_series == 1].index
    if len(sig_dates) == 0:
        return result

    clusters = []
    current = [sig_dates[0]]
    for d in sig_dates[1:]:
        if (d - current[-1]).days <= max_gap_weeks * 7:
            current.append(d)
        else:
            clusters.append(current)
            current = [d]
    clusters.append(current)

    for cluster in clusters:
        result.loc[cluster[0]] = 1  # 第一条 = 最早可操作信号
    return result


# ═══════════════════════════════════════════
# 5. 条件概率相关性 (替代Pearson)
# ═══════════════════════════════════════════

def rule_conditional_prob(df: pd.DataFrame) -> pd.DataFrame:
    """
    计算 P(A=1 | B=1) 而非 Pearson r。
    对于 binary threshold 规则, 条件概率比 Pearson 更有意义。
    """
    rule_cols = ['rule_rsi', 'rule_dd', 'rule_cheap', 'rule_panic', 'rule_micro']
    n = len(rule_cols)
    result = pd.DataFrame(index=rule_cols, columns=rule_cols, dtype=float)

    for a in rule_cols:
        for b in rule_cols:
            if a == b:
                result.loc[a, b] = 1.0
            else:
                b_true = df[df[b] == 1]
                result.loc[a, b] = b_true[a].mean() if len(b_true) > 0 else 0.0

    return result.astype(float)


# ═══════════════════════════════════════════
# 6. 条件期望评估 (替代Precision/Recall)
# ═══════════════════════════════════════════

def conditional_return_analysis(prices: pd.Series, armed: pd.Series,
                                 forward_weeks: int = 13,
                                 lockout_weeks: int = 13) -> dict:
    """
    评估 Armed 信号的预测价值。

    比较:
      E[forward_return | Armed]
      vs
      E[forward_return] (unconditional)

    同时计算 uplift 和 hit ratio improvement。
    """
    prices = prices.sort_index()
    n = len(prices)

    # Unconditional: 所有周的 forward return
    all_rets = []
    for i in range(n - forward_weeks):
        ret = (prices.iloc[i + forward_weeks] / prices.iloc[i] - 1) * 100
        all_rets.append(ret)
    all_rets = np.array(all_rets)

    # Conditional on Armed (de-overlapped)
    sig_dates = armed[armed == 1].index.sort_values()
    used = []
    last = None
    for d in sig_dates:
        if last is None or (d - last).days > lockout_weeks * 7:
            used.append(d)
            last = d

    armed_rets = []
    for d in used:
        pos = prices.index.searchsorted(d)
        end = min(pos + forward_weeks, n - 1)
        if end > pos:
            ret = (prices.iloc[end] / prices.iloc[pos] - 1) * 100
            armed_rets.append(ret)
    armed_rets = np.array(armed_rets)

    e_uncond = np.mean(all_rets)
    e_armed = np.mean(armed_rets) if len(armed_rets) > 0 else np.nan
    uplift = e_armed - e_uncond
    hit_uncond = (all_rets > 0).mean()
    hit_armed = (armed_rets > 0).mean() if len(armed_rets) > 0 else np.nan

    # Bootstrap CI for uplift
    uplift_ci = None
    if len(armed_rets) >= 4:
        ci = bootstrap_ci(armed_rets, np.mean)
        uplift_ci = (ci['ci_low'] - e_uncond, ci['ci_high'] - e_uncond)

    return {
        'e_unconditional': e_uncond,
        'e_armed': e_armed,
        'uplift': uplift,
        'uplift_ci': uplift_ci,
        'hit_unconditional': hit_uncond,
        'hit_armed': hit_armed,
        'n_armed_opportunities': len(armed_rets),
        'n_total_weeks': n,
    }


# ═══════════════════════════════════════════
# 7. MFE/MAE (带benchmark对照)
# ═══════════════════════════════════════════

def forward_return_analysis(prices: pd.Series, signals: pd.Series,
                            horizons: list = None, lockout_weeks: int = 13,
                            benchmark: bool = True) -> pd.DataFrame:
    if horizons is None: horizons = [4, 13, 26]
    sig_dates = signals[signals == 1].index.sort_values()
    prices = prices.sort_index()

    used = []
    last = None
    for d in sig_dates:
        if last is None or (d - last).days > lockout_weeks * 7:
            used.append(d)
            last = d

    results = []
    for d in used:
        if d not in prices.index: continue
        entry = prices.loc[d]
        pos = prices.index.searchsorted(d)
        row = {'signal_date': d}
        for h in horizons:
            end = min(pos + h, len(prices) - 1)
            fut = prices.iloc[pos:end + 1]
            if len(fut) < 2: continue
            row[f'ret_{h}w'] = (fut.iloc[-1] / entry - 1) * 100
            row[f'mfe_{h}w'] = (fut.max() / entry - 1) * 100
            row[f'mae_{h}w'] = (fut.min() / entry - 1) * 100
        results.append(row)

    # Benchmark: 随机周的 unconditional forward return
    if benchmark and len(used) > 0:
        n_prices = len(prices)
        rng = np.random.RandomState(42)
        bench_dates = rng.choice(
            range(52, n_prices - max(horizons)), size=min(len(used) * 5, 200), replace=False
        )
        for idx in bench_dates:
            entry = prices.iloc[idx]
            row = {'signal_date': prices.index[idx], '_benchmark': True}
            for h in horizons:
                end = min(idx + h, n_prices - 1)
                fut = prices.iloc[idx:end + 1]
                if len(fut) < 2: continue
                row[f'ret_{h}w'] = (fut.iloc[-1] / entry - 1) * 100
                row[f'mfe_{h}w'] = (fut.max() / entry - 1) * 100
                row[f'mae_{h}w'] = (fut.min() / entry - 1) * 100
            results.append(row)

    return pd.DataFrame(results)


def mfe_mae_summary(fwd_df: pd.DataFrame) -> pd.DataFrame:
    """分别对Armed和Benchmark做汇总"""
    rows = {}
    for subset_name, subset in [('armed', fwd_df[fwd_df['_benchmark'] != True]
                                 if '_benchmark' in fwd_df.columns else fwd_df),
                                ('benchmark', fwd_df[fwd_df['_benchmark'] == True]
                                 if '_benchmark' in fwd_df.columns else pd.DataFrame())]:
        if len(subset) == 0: continue
        for col in subset.columns:
            if not any(col.startswith(p) for p in ['ret_', 'mfe_', 'mae_']): continue
            v = subset[col].dropna()
            if len(v) == 0: continue
            key = f'{subset_name}_{col}'
            row = {'mean': v.mean(), 'median': v.median(), 'std': v.std(),
                   'min': v.min(), 'max': v.max(), 'n': len(v)}
            if col.startswith('mae_'):
                row['pct_exceed_5pct'] = (v < -5).mean()
            else:
                row['win_rate'] = (v > 0).mean()
                ci = bootstrap_ci(v.values, np.mean)
                row['mean_ci_low'] = ci.get('ci_low', np.nan)
                row['mean_ci_high'] = ci.get('ci_high', np.nan)
            rows[key] = row
    return pd.DataFrame(rows).T


# ═══════════════════════════════════════════
# 8. 参数敏感性
# ═══════════════════════════════════════════

def sensitivity_analysis(med_w: pd.Series, labels: pd.DataFrame,
                         rsi_range=None, dd_range=None, score_range=None,
                         test_start='2024-10-01', test_end=None) -> pd.DataFrame:
    if rsi_range is None: rsi_range = [25, 28, 30, 32, 35]
    if dd_range is None: dd_range = [-12, -10, -8, -6]
    if score_range is None: score_range = [1, 2, 3]
    t_start = pd.Timestamp(test_start)
    t_end = pd.Timestamp(test_end) if test_end else med_w.index[-1]
    good = labels[(labels['label'] == 1) & (labels.index >= t_start) & (labels.index <= t_end)]

    results = []
    for rsi_t in rsi_range:
        for dd_t in dd_range:
            for sc_t in score_range:
                df = _compute_five_rules(med_w, rsi_t, dd_t)
                score = df[['rule_rsi','rule_dd','rule_cheap','rule_panic','rule_micro']].sum(axis=1)
                signal = collapse_signals((score >= sc_t).astype(int))

                test_sig = signal[(signal.index >= t_start) & (signal.index <= t_end)]
                tp = fp = 0; hit = set()
                for dt in test_sig[test_sig == 1].index:
                    nb = good[(good.index >= dt - pd.Timedelta(weeks=2)) &
                              (good.index <= dt + pd.Timedelta(weeks=2))]
                    if len(nb): tp += 1; hit.update(nb.index)
                    else: fp += 1
                missed = sum(1 for d in good.index if d not in hit)
                prec = tp / (tp + fp) if (tp + fp) > 0 else 0
                rec = len(hit) / len(good) if len(good) > 0 else 0
                results.append({'rsi': rsi_t, 'dd': dd_t, 'score_n': sc_t,
                                'precision': prec, 'recall': rec, 'n_signals': test_sig.sum()})
    return pd.DataFrame(results)


def barrier_sensitivity(med_w: pd.Series,
                        upper_range: list = None,
                        lower_range: list = None,
                        horizon_weeks: int = 13) -> pd.DataFrame:
    """不同 Triple Barrier 参数下 success/fail/neutral 分布"""
    if upper_range is None: upper_range = [6, 8, 10]
    if lower_range is None: lower_range = [-3, -5, -7]
    results = []
    for up in upper_range:
        for lo in lower_range:
            tb = triple_barrier_labels(med_w, horizon_weeks=horizon_weeks,
                                       upper_barrier_pct=up, lower_barrier_pct=lo)
            for v, name in [(1, 'success'), (-1, 'fail'), (0, 'neutral')]:
                results.append({
                    'upper': up, 'lower': lo, 'label': name,
                    'count': (tb['label'] == v).sum(),
                    'pct': (tb['label'] == v).mean(),
                })
    return pd.DataFrame(results)


def _compute_five_rules(med_w, rsi_thresh, dd_thresh):
    df = pd.DataFrame(index=med_w.index)
    df['rule_rsi'] = (rsi_wilder(med_w, 14) < rsi_thresh).astype(int)
    df['rule_dd'] = ((med_w / med_w.rolling(13).max() - 1) * 100 < dd_thresh).astype(int)
    p5 = med_w.rolling(260, min_periods=52).rank(pct=True) * 100
    df['rule_cheap'] = (p5 < 15).astype(int)
    skew = med_w.pct_change().rolling(13).skew()
    vol = med_w.pct_change().rolling(13).std() * np.sqrt(52) * 100
    vol_pct = vol.rolling(130, min_periods=52).quantile(0.8)
    df['rule_panic'] = ((skew < -1) | (vol > vol_pct)).astype(int)
    df['rule_micro'] = 0
    return df


# ═══════════════════════════════════════════
# 10. Distance-to-Trigger (反推目标价)
# ═══════════════════════════════════════════

def distance_to_trigger(df: pd.DataFrame, med_w: pd.Series,
                        margin_w: pd.Series = None,
                        config: dict = None) -> dict:
    """
    计算当前价格距离各因子触发水位的差距。

    config=None 时使用 MODEL_CONFIGS[ACTIVE_MODEL_VERSION]。
    V5.1: 只算 S3/V1
    V5.2: 额外算 L1（RSI 距 30）和 M1（偏度距 -1.5）
    """
    latest = df.iloc[-1]
    curr_price = latest['price']
    result = {}

    # S3 触发条件: 价格创13周新低 AND 融资4周逆势加仓。两者缺一不可
    trigger_s3 = np.nan
    if len(med_w) >= 13:
        margin_ok = False
        if margin_w is not None and len(margin_w) >= 5:
            margin_chg_4w = margin_w.iloc[-1] / margin_w.iloc[-5] - 1
            margin_ok = margin_chg_4w > 0
        if margin_ok:
            trigger_s3 = med_w.iloc[-13:-1].min()
    triggered_s3 = bool(latest.get('rule_S3', 0))
    pct_away_s3 = ((trigger_s3 / curr_price - 1) * 100
                   if not triggered_s3 and not np.isnan(trigger_s3) else np.nan)
    result["S3"] = {
        "name": "新低背离(S3)", "triggered": triggered_s3,
        "is_price_distance": True,
        "current": curr_price, "trigger_price": trigger_s3, "pct_away": pct_away_s3,
    }

    # V1 (5年分位 < 15%): 过去260周价格的 15% 分位数 = 估值触发底线
    if len(med_w) >= 52:
        trigger_v1 = med_w.tail(260).quantile(0.15)
    else:
        trigger_v1 = np.nan
    triggered_v1 = bool(latest.get('rule_V1', 0))
    pct_away_v1 = ((trigger_v1 / curr_price - 1) * 100
                   if not triggered_v1 and not np.isnan(trigger_v1) else np.nan)
    result["V1"] = {
        "name": "估值冰点(V1)", "triggered": triggered_v1,
        "is_price_distance": True,
        "current": curr_price, "trigger_price": trigger_v1, "pct_away": pct_away_v1,
    }

    # V5.2 额外因子（非价格水位，记录指标值与阈值差，避免被当作价格百分比参与警报或画图）
    if config is not None and "L1_rsi_30" in config.get("factors", {}):
        rsi_val = float(latest.get('rsi', 50))
        rsi_gap = 30.0 - rsi_val  # 负数=高于阈值尚未触发，正数=已低于30
        result["L1"] = {
            "name": "RSI超卖(L1)", "triggered": rsi_val < 30,
            "is_price_distance": False,
            "current": rsi_val, "trigger_price": None, "pct_away": None,
            "threshold": 30.0, "gap": rsi_gap,
        }

    if config is not None and "M1_skew_neg" in config.get("factors", {}):
        skew_val = float(latest.get('skew_13w', 0))
        skew_gap = -1.5 - skew_val  # 负数=高于阈值尚未触发，正数=已低于-1.5
        result["M1"] = {
            "name": "偏度异常(M1)", "triggered": skew_val < -1.5,
            "is_price_distance": False,
            "current": skew_val, "trigger_price": None, "pct_away": None,
            "threshold": -1.5, "gap": skew_gap,
        }

    return result


def alert_level(df: pd.DataFrame, prev_score: float | None = None,
                config: dict = None, margin_w: pd.Series = None) -> dict:
    """
    智能报警级别。

    config=None 时使用 V5.1 逻辑（阈值 3.5）。
    传入 V5.2 config 时按 signal_tier 判定:
      strong_armed / standard_armed → red
      weak_armed → yellow
      hold → 仅按价格水位型因子(S3/V1)的百分比距离判断 silent / yellow
    """
    latest = df.iloc[-1]
    curr_score = float(latest['score'])
    if prev_score is None:
        prev_score = curr_score

    # 如果提供了 V5.2 config，使用 tier 判定
    if config is not None and config.get("tier_rule") == "v52_tiers":
        tier = latest.get("signal_tier", "hold")
        if tier in ("strong_armed", "standard_armed"):
            if tier == "strong_armed":
                return {"level": "red",
                        "message": f"Strong Armed (Score {curr_score}, {int(latest.get('n_factors', 0))}因子)，极高置信度！"}
            else:
                return {"level": "red",
                        "message": f"Standard Armed (Score {curr_score})，按计划分批买入。"}
        elif tier == "weak_armed":
            return {"level": "yellow",
                    "message": f"Weak Armed (Score {curr_score}, 仅S3+V1)，边际信号，谨慎操作。"}
        # tier == "hold": 仅检查价格水位型因子(S3/V1)的百分比距离，不把 RSI/偏度原始差值当成 %
        dist = distance_to_trigger(df, df['price'], margin_w=margin_w, config=config)
        min_away = 999
        for key, dt in dist.items():
            if not dt.get("is_price_distance", key in ("S3", "V1")):
                continue
            pct = dt.get("pct_away")
            if not dt["triggered"] and pct is not None and not np.isnan(pct):
                if abs(pct) < min_away:
                    min_away = abs(pct)
        if min_away <= 2.5:
            return {"level": "yellow",
                    "message": f"临界预警！距极值线仅 {min_away:.1f}%，备好资金。"}
        return {"level": "silent", "message": "常态区间。"}

    # V5.1 逻辑（默认）
    dist = distance_to_trigger(df, df['price'], margin_w=margin_w)

    if curr_score >= 3.5 and prev_score < 3.5:
        return {"level": "red",
                "message": f"状态翻转！Score {prev_score} → {curr_score}！极值击球区！"}
    elif curr_score >= 3.5:
        return {"level": "red",
                "message": f"Armed (Score {curr_score})，按计划分批买入。"}
    else:
        s3_pct = dist['S3']['pct_away']
        s3_away = abs(s3_pct) if (not dist['S3']['triggered']
                                  and s3_pct is not None and not np.isnan(s3_pct)) else 999
        v1_pct = dist['V1']['pct_away']
        v1_away = abs(v1_pct) if (not dist['V1']['triggered']
                                  and v1_pct is not None and not np.isnan(v1_pct)) else 999
        min_away = min(s3_away, v1_away)
        if min_away <= 2.5:
            return {"level": "yellow",
                    "message": f"临界预警！距极值线仅 {min_away:.1f}%，备好资金。"}
        else:
            return {"level": "silent",
                    "message": "常态区间。"}


# ═══════════════════════════════════════════
# 11. Composite Bottom Probability (0-100)
# ═══════════════════════════════════════════

def composite_bottom_probability(med_w: pd.Series, margin_w: pd.Series = None,
                                  config: dict = None) -> dict:
    """连续概率层：把各因子的连续指标映射到 0-100，加权合成。

    不改变底层二值化模型，仅提供一个平滑的"离底部有多近"指标。
    各因子子分数映射逻辑：
        L1: RSI 50→0, 30→50, 20→75, 10→100
        M1: skew 0→0, -1→30, -1.5→50, -2.5→100
        S3: 接近13周低点程度 × 融资是否逆势加仓
        V1: 5年分位 50→0, 15→50, 5→80, 0→100
    """
    from src.models.indicators import rsi_wilder

    n = len(med_w)
    if n < 52:
        return {"score": 0.0, "components": {}}

    rsi_val = float(rsi_wilder(med_w, 14).iloc[-1])
    skew_val = float(med_w.pct_change().rolling(13).skew().iloc[-1])
    val_pct = float(med_w.rolling(260, min_periods=52).rank(pct=True).iloc[-1] * 100)

    # L1: RSI 越低分越高 (piecewise linear)
    if rsi_val <= 20:
        l1_score = 75 + (20 - rsi_val) / 10 * 25
    elif rsi_val <= 30:
        l1_score = 50 + (30 - rsi_val) / 10 * 25
    elif rsi_val <= 50:
        l1_score = max(0, (50 - rsi_val) / 20 * 50)
    else:
        l1_score = 0
    l1_score = min(100, max(0, l1_score))

    # M1: 偏度越负分越高
    if skew_val <= -2.5:
        m1_score = 100
    elif skew_val <= -1.5:
        m1_score = 50 + (-1.5 - skew_val) / 1.0 * 50
    elif skew_val <= 0:
        m1_score = max(0, -skew_val / 1.5 * 50)
    else:
        m1_score = 0
    m1_score = min(100, max(0, m1_score))

    # S3: 接近13周低点程度 + 融资动向
    ll_13 = float(med_w.rolling(13).min().iloc[-1])
    hh_13 = float(med_w.rolling(13).max().iloc[-1])
    curr = float(med_w.iloc[-1])
    if hh_13 > ll_13:
        proximity = 1 - (curr - ll_13) / (hh_13 - ll_13)
    else:
        proximity = 0.5
    s3_proximity = max(0, min(100, proximity * 100))

    s3_margin_boost = 1.0
    if margin_w is not None and len(margin_w.dropna()) >= 5:
        margin_aligned = margin_w.reindex(med_w.index).ffill()
        margin_chg = float(margin_aligned.iloc[-1] / margin_aligned.iloc[-5] - 1)
        if margin_chg > 0:
            s3_margin_boost = 1.3
        elif margin_chg < -0.02:
            s3_margin_boost = 0.7
    s3_score = min(100, max(0, s3_proximity * s3_margin_boost))

    # V1: 5年分位越低分越高
    if val_pct <= 5:
        v1_score = 80 + (5 - val_pct) / 5 * 20
    elif val_pct <= 15:
        v1_score = 50 + (15 - val_pct) / 10 * 30
    elif val_pct <= 50:
        v1_score = max(0, (50 - val_pct) / 35 * 50)
    else:
        v1_score = 0
    v1_score = min(100, max(0, v1_score))

    # 按 V5.2 权重比例合成
    weights = {"L1": 3.0, "M1": 2.5, "S3": 2.0, "V1": 2.0}
    w_total = sum(weights.values())
    composite = (l1_score * weights["L1"] + m1_score * weights["M1"]
                 + s3_score * weights["S3"] + v1_score * weights["V1"]) / w_total

    return {
        "score": round(min(100, max(0, composite)), 1),
        "components": {
            "L1_rsi": round(l1_score, 1),
            "M1_skew": round(m1_score, 1),
            "S3_smart": round(s3_score, 1),
            "V1_value": round(v1_score, 1),
        },
        "raw": {
            "rsi": round(rsi_val, 1),
            "skew": round(skew_val, 2),
            "val_pct": round(val_pct, 1),
            "proximity_13w": round(proximity * 100, 1),
        },
    }


# ═══════════════════════════════════════════
# 12. Regime 标注
# ═══════════════════════════════════════════

def regime_label(med_w: pd.Series, hs300_w: pd.Series = None) -> dict:
    """市场环境标注: 牛/震荡/熊。

    判定逻辑:
        - 医药指数 > 52周MA 且 HS300 > 200周MA → 牛市
        - 医药指数 < 52周MA 且跌幅>15%       → 熊市
        - 其他                                    → 震荡
    """
    n = len(med_w)
    if n < 52:
        return {"label": "数据不足", "emoji": "⚪", "detail": ""}

    ma52 = float(med_w.rolling(52).mean().iloc[-1])
    curr = float(med_w.iloc[-1])
    pct_from_ma = (curr / ma52 - 1) * 100

    # HS300 辅助判定
    hs300_bear = False
    if hs300_w is not None and len(hs300_w.dropna()) >= 200:
        hs300_aligned = hs300_w.reindex(med_w.index).ffill()
        hs300_ma200 = float(hs300_aligned.rolling(200, min_periods=100).mean().iloc[-1])
        hs300_curr = float(hs300_aligned.iloc[-1])
        hs300_bear = hs300_curr < hs300_ma200

    if pct_from_ma > 5 and not hs300_bear:
        return {"label": "偏牛", "emoji": "🟢",
                "detail": f"指数高于52周MA {pct_from_ma:+.1f}%"}
    elif pct_from_ma < -15 or (pct_from_ma < 0 and hs300_bear):
        return {"label": "偏熊", "emoji": "🔴",
                "detail": f"指数低于52周MA {pct_from_ma:+.1f}%，大盘{'也' if hs300_bear else '未'}入熊"}
    else:
        return {"label": "震荡", "emoji": "🟡",
                "detail": f"指数距52周MA {pct_from_ma:+.1f}%"}


# ═══════════════════════════════════════════
# 13. 历史 Armed 信号前瞻收益
# ═══════════════════════════════════════════

def historical_armed_performance(df: pd.DataFrame, med_w: pd.Series,
                                  forward_weeks: int = 13,
                                  lookback_years: int = 3) -> dict:
    """统计过去 N 年内 Armed 信号的 13 周前瞻收益。

    返回: mean_return, win_rate, n_signals, best, worst
    """
    n = len(med_w)
    cutoff_idx = max(0, n - lookback_years * 52)
    armed_mask = df["armed"] == 1
    armed_idx = df.index[armed_mask]

    # 只看 cutoff 之后的 armed 信号
    armed_idx = armed_idx[armed_idx >= df.index[cutoff_idx]]

    # 去重叠 (4 周内合并为一次)
    deoverlapped = []
    last = None
    for d in armed_idx:
        if last is None or (d - last).days > 28:
            deoverlapped.append(d)
            last = d

    returns = []
    for d in deoverlapped:
        pos = med_w.index.searchsorted(d)
        end = min(pos + forward_weeks, n - 1)
        if end > pos:
            ret = (med_w.iloc[end] / med_w.iloc[pos] - 1) * 100
            returns.append(float(ret))

    if len(returns) == 0:
        return {"mean": None, "median": None, "win_rate": None,
                "n_signals": 0, "best": None, "worst": None}

    returns = np.array(returns)
    return {
        "mean": round(float(returns.mean()), 1),
        "median": round(float(np.median(returns)), 1),
        "win_rate": round(float((returns > 0).mean()), 2),
        "n_signals": len(returns),
        "best": round(float(returns.max()), 1),
        "worst": round(float(returns.min()), 1),
    }
