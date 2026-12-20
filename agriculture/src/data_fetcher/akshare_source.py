# -*- coding: utf-8 -*-
"""农业板块数据源（AKShare 单一来源）+ 本地 CSV 缓存 + 防前视对齐。

设计约定（详见 docs/strategy_proposal.md §2）：
- 所有返回的 DataFrame 均以 ``date``（datetime64）为索引、列名小写英文。
- 月度宏观数据按"可得日"对齐（当月值在次月 15 日后才可用），杜绝前视。
- 周频生猪价格按报告日对齐（asof），同样不前视。
- 缓存位于 agriculture/data/raw/cache/*.csv（已入库作离线研究与回测底稿；实时入口传 allow_stale_fallback=False，禁止静默回退旧缓存）。
"""
from __future__ import annotations

from pathlib import Path
import re
import time

import pandas as pd

AGRI_ROOT = Path(__file__).resolve().parents[2]  # agriculture/
CACHE_DIR = AGRI_ROOT / "data" / "raw" / "cache"

# 申万行业指数
SW_AGRI = "801010"          # 申万农林牧渔（主建模序列）
SW_MED = "801150"           # 申万医药生物（对照，不再使用仅留验证）
# 指数代码（新浪源）
IDX_AGRI_CS = "sh000122"    # 上证农业主题（基金对应，对照展示）
IDX_HS300 = "sh000300"      # 沪深300（大盘环境 / 残差因子）
# 期货主力（新浪源）
FUT_HOG = "LH0"             # 生猪期货主力（2021-01 上市）
FUT_CORN = "C0"             # 玉米
FUT_MEAL = "M0"             # 豆粕

# 月度宏观数据的保守可得滞后：次月 15 日（CPI/PPI 约 9-10 日发布，货币供应 10-15 日）
MACRO_AVAIL_DAY = 15


def _to_date_index(df: pd.DataFrame, col: str = "date") -> pd.DataFrame:
    df = df.copy()
    vals = df[col].astype(str)
    if vals.str.contains("年").any():
        # akshare 宏观接口的中文月份格式："2026年07月份" → 月末时间戳
        parsed = vals.str.extract(r"(\d{4})年(\d{2})月")
        df[col] = pd.to_datetime(
            dict(year=parsed[0], month=parsed[1], day=1), errors="coerce"
        ) + pd.offsets.MonthEnd(0)
    else:
        df[col] = pd.to_datetime(vals, errors="raise")
    df = df.set_index(col).sort_index()
    return df[~df.index.duplicated(keep="last")]


def _cache_path(name: str) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR / f"{name}.csv"


def _read_cache(name: str, max_age_days: int | None = None) -> pd.DataFrame | None:
    p = _cache_path(name)
    if not p.exists():
        return None
    if max_age_days is not None:
        age = time.time() - p.stat().st_mtime
        if age > max_age_days * 86400:
            return None
    df = pd.read_csv(p, index_col=0, parse_dates=True)
    df.index = pd.DatetimeIndex(df.index)
    return df


def _write_cache(name: str, df: pd.DataFrame) -> pd.DataFrame:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    df.to_csv(_cache_path(name))
    return df


def _mark_fetch(df: pd.DataFrame, status: str) -> pd.DataFrame:
    """为本次取数留下可见来源，供实时入口审计（不影响回测的数值口径）。"""
    last_date = df.index.max() if len(df.index) else None
    df.attrs["fetch_status"] = status
    df.attrs["fetch_last_date"] = (
        pd.Timestamp(last_date).strftime("%Y-%m-%d") if last_date is not None else None
    )
    return df


def _fetch(
    name: str,
    fn,
    max_cache_age_days: int | None = None,
    allow_stale_fallback: bool = True,
    **kwargs,
) -> pd.DataFrame:
    """在线拉取；旧缓存回退必须显式允许，并标记为 cache_fallback。

    回测/离线研究默认保留历史行为；实时入口传 ``allow_stale_fallback=False``，
    在线失败时直接抛错，不再静默把任意旧缓存当成今日数据。
    """
    if max_cache_age_days is not None:
        cached = _read_cache(name, max_cache_age_days)
        if cached is not None:
            return _mark_fetch(cached, "cache_fresh")
    try:
        df = fn(**kwargs)
        return _mark_fetch(_write_cache(name, df), "online")
    except Exception as exc:  # noqa: BLE001 — 是否回退由调用方显式决定
        cached = _read_cache(name)
        if cached is not None and allow_stale_fallback:
            return _mark_fetch(cached, "cache_fallback")
        if cached is not None:
            last = pd.Timestamp(cached.index.max()).strftime("%Y-%m-%d")
            raise RuntimeError(
                f"{name} 在线拉取失败，拒绝静默使用截至 {last} 的旧缓存: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        raise


# ── 指数日线 ────────────────────────────────────────────────

def fetch_index_sw(symbol: str = SW_AGRI) -> pd.DataFrame:
    """申万指数日线：date, open, high, low, close, volume, amount。"""
    import akshare as ak
    raw = ak.index_hist_sw(symbol=symbol, period="day")
    df = raw.rename(columns={
        "日期": "date", "开盘": "open", "最高": "high", "最低": "low",
        "收盘": "close", "成交量": "volume", "成交额": "amount",
    })
    return _to_date_index(df)[["open", "high", "low", "close", "volume", "amount"]]


def fetch_index_daily(symbol: str = IDX_HS300) -> pd.DataFrame:
    """新浪指数日线（沪深300 / 上证农业 000122 等）：date, open, high, low, close, volume。"""
    import akshare as ak
    raw = ak.stock_zh_index_daily(symbol=symbol)
    return _to_date_index(raw)[["open", "high", "low", "close", "volume"]]


# ── 期货与生猪 ──────────────────────────────────────────────

def fetch_futures_main(symbol: str = FUT_HOG,
                       start: str = "20050104", end: str = "20991231") -> pd.DataFrame:
    """期货主力连续日线：date, close。"""
    import akshare as ak
    raw = ak.futures_main_sina(symbol=symbol, start_date=start, end_date=end)
    df = raw.rename(columns={"日期": "date", "收盘价": "close"})
    return _to_date_index(df)[["close"]]


def fetch_hog_weekly() -> pd.DataFrame:
    """生猪价格指数（周频，2015-01 起）：date, value。含 4/6/12 月均线可另行计算。"""
    import akshare as ak
    raw = ak.index_hog_spot_price()
    df = raw.rename(columns={"日期": "date", "指数": "value"})
    return _to_date_index(df)[["value"]]


# ── 宏观（防前视：次月 15 日才可用） ─────────────────────────

def _macro_to_daily(monthly: pd.Series) -> pd.Series:
    """月度值 → 按可得日（次月 15 日）展开的日频序列，向后填充。

    monthly 的索引是月末日期；值在该月末对应的次月 15 日才对外可用。
    """
    avail = monthly.index + pd.offsets.MonthBegin(1) + pd.Timedelta(days=MACRO_AVAIL_DAY - 1)
    s = pd.Series(monthly.values, index=avail).sort_index()
    return s


def fetch_macro() -> pd.DataFrame:
    """CPI/PPI 同比 + M1/M2 同比（日频、防前视对齐）：cpi_yoy, ppi_yoy, m1_yoy, m2_yoy。"""
    import akshare as ak

    cpi = ak.macro_china_cpi()
    ppi = ak.macro_china_ppi()
    money = ak.macro_china_money_supply()

    cpi_m = _to_date_index(cpi, "月份")["全国-同比增长"].dropna()
    ppi_m = _to_date_index(ppi, "月份")["当月同比增长"].dropna()
    m1_m = _to_date_index(money, "月份")["货币(M1)-同比增长"].dropna()
    m2_m = _to_date_index(money, "月份")["货币和准货币(M2)-同比增长"].dropna()

    out = pd.concat(
        {
            "cpi_yoy": _macro_to_daily(cpi_m),
            "ppi_yoy": _macro_to_daily(ppi_m),
            "m1_yoy": _macro_to_daily(m1_m),
            "m2_yoy": _macro_to_daily(m2_m),
        },
        axis=1,
    )
    return out.sort_index()


def fetch_margin_sh() -> pd.DataFrame:
    """沪市融资余额（日频）：margin_balance。"""
    import akshare as ak
    raw = ak.macro_china_market_margin_sh()
    df = raw.rename(columns={"日期": "date", "融资余额": "margin_balance"})
    return _to_date_index(df)[["margin_balance"]]


def fetch_rate_10y() -> pd.DataFrame:
    """中国 10 年期国债收益率（日频）：rate_10y。"""
    import akshare as ak
    raw = ak.bond_zh_us_rate()
    df = raw.rename(columns={"日期": "date", "中国国债收益率10年": "rate_10y"})
    return _to_date_index(df)[["rate_10y"]].dropna()


ONI_URL = "https://psl.noaa.gov/data/correlation/oni.data"


def fetch_oni() -> pd.DataFrame:
    """NOAA ONI（海洋尼诺指数，3 个月滑动 SST 距平）。

    oni.data 为文本矩阵：行=年份，列=12 个季节（JFM..DJF），缺失记 -99.9。
    季节 j 覆盖第 j+1~j+3 月；保守可得日 = 季节末月的次月 15 日（与宏观同规则，防前视）。
    返回 date（可得日）, value。
    """
    import urllib.request
    raw = urllib.request.urlopen(ONI_URL, timeout=60).read().decode("ascii", errors="replace")
    rows = []
    for line in raw.splitlines():
        parts = line.split()
        if not parts or not parts[0].isdigit() or len(parts) < 13:
            continue
        year = int(parts[0])
        for j, v in enumerate(parts[1:13]):
            if v in ("-99.9", "-99.99", ""):
                continue
            end_month = j + 3
            y2 = year + (1 if end_month > 12 else 0)
            m2 = end_month - 12 if end_month > 12 else end_month
            avail = pd.Timestamp(year=y2, month=m2, day=1) + pd.Timedelta(days=14)
            rows.append((avail, float(v)))
    df = pd.DataFrame(rows, columns=["date", "value"]).set_index("date").sort_index()
    return df[~df.index.duplicated(keep="last")]


# ── 汇总装配 ────────────────────────────────────────────────

def load_core_data(
    use_cache_days: int | None = None,
    allow_stale_fallback: bool = True,
) -> dict[str, pd.DataFrame]:
    """拉取全部核心数据并统一到主日历（申万农林牧渔交易日）。

    返回 dict:
        agri       申万农林牧渔日线（主序列）
        hs300      沪深300 日线
        agri_cs    上证农业主题日线（对照）
        hog_week   生猪价格指数（周频，原始频率保留，不做 ffill）
        hog_fut    生猪期货主力日线
        corn       玉米期货主力日线
        meal       豆粕期货主力日线
        macro      月度宏观（已按可得日对齐成日频）
        margin     沪市融资余额日线
    """
    def fetch(name: str, fn, **kwargs) -> pd.DataFrame:
        return _fetch(
            name,
            fn,
            use_cache_days,
            allow_stale_fallback=allow_stale_fallback,
            **kwargs,
        )

    return {
        "agri": fetch(f"sw_{SW_AGRI}", fetch_index_sw),
        "hs300": fetch("idx_hs300", fetch_index_daily, symbol=IDX_HS300),
        "agri_cs": fetch("idx_sh000122", fetch_index_daily, symbol=IDX_AGRI_CS),
        "hog_week": fetch("hog_weekly", fetch_hog_weekly),
        "hog_fut": fetch(f"fut_{FUT_HOG}", fetch_futures_main, symbol=FUT_HOG),
        "corn": fetch(f"fut_{FUT_CORN}", fetch_futures_main, symbol=FUT_CORN),
        "meal": fetch(f"fut_{FUT_MEAL}", fetch_futures_main, symbol=FUT_MEAL),
        "macro": fetch("macro_daily", fetch_macro),
        "margin": fetch("margin_sh", fetch_margin_sh),
        "rate": fetch("rate_10y", fetch_rate_10y),
        "oni": fetch("oni", fetch_oni),
    }


def assess_live_freshness(
    data: dict[str, pd.DataFrame],
    expected_session,
) -> dict:
    """检查实时信号的主序列与参考市场是否覆盖应已完成交易日。

    这里只做数据质量闸门，不改变模型因子、权重或阈值。法定节假日暂无交易日历，
    可能被保守地判为“尚未更新”；宁可不出信号，也不把旧日数据重标为今日实盘。
    """
    expected = pd.Timestamp(expected_session).normalize()
    primary_dates = []
    for key in ("agri",):
        frame = data.get(key)
        if frame is not None and len(frame.index):
            primary_dates.append(pd.Timestamp(frame.index.max()).normalize())
    reference_dates = {}
    for key in ("hs300", "agri_cs"):
        frame = data.get(key)
        if frame is not None and len(frame.index):
            reference_dates[key] = pd.Timestamp(frame.index.max()).normalize()

    primary_last = max(primary_dates) if primary_dates else None
    reasons = []
    if primary_last is None:
        reasons.append("农业主序列为空")
    elif primary_last != expected:
        reasons.append(f"农业主序列截至 {primary_last.date()}，应等于应完成交易日 {expected.date()}")
    for key, label in (("hs300", "沪深300参考序列"), ("agri_cs", "上证农业参考序列")):
        reference_last = reference_dates.get(key)
        if reference_last is None:
            reasons.append(f"{label}为空")
        elif reference_last != expected:
            reasons.append(f"{label}截至 {reference_last.date()}，应等于应完成交易日 {expected.date()}")
    modes = {
        key: frame.attrs.get("fetch_status", "unknown")
        for key, frame in data.items()
        if hasattr(frame, "attrs")
    }
    return {
        "ok": not reasons,
        "expected_session": expected.strftime("%Y-%m-%d"),
        "primary_last_date": primary_last.strftime("%Y-%m-%d") if primary_last is not None else None,
        "reference_last_date": (
            min(reference_dates.values()).strftime("%Y-%m-%d")
            if len(reference_dates) == 2 else None
        ),
        "reference_last_dates": {
            key: value.strftime("%Y-%m-%d") for key, value in reference_dates.items()
        },
        "reason": "；".join(reasons) if reasons else "主序列与参考市场均已覆盖应完成交易日",
        "source_modes": modes,
    }



def _ffill_to_calendar(src: pd.Series, calendar: pd.DatetimeIndex) -> pd.Series:
    """把 src 的值传播到 calendar 中所有 ≥ 其时间戳的交易日。

    不能用 reindex(calendar).ffill()：源时间戳若落在周末/节假日（宏观可得日、
    周频猪价报告日常见），该行会被 reindex 直接丢弃，值延迟到下一个源时间戳。
    """
    union = src.index.union(calendar).sort_values()
    return src.reindex(union).ffill().reindex(calendar)


def align_daily(data: dict[str, pd.DataFrame], calendar: pd.DatetimeIndex) -> pd.DataFrame:
    """把全部数据对齐到主日历（仅含截至当日的可得信息）。

    防前视规则：
    - 价格类：asof（用最近一个 <= 当日的值）。
    - 宏观类：已在 fetch_macro 按可得日展开，直接 asof。
    - 周频生猪：asof（报告日之后才可见）。
    """
    out = pd.DataFrame(index=calendar)

    def ff(series: pd.Series) -> pd.Series:
        return _ffill_to_calendar(series.dropna(), calendar)

    out["close"] = ff(data["agri"]["close"])
    out["open"] = data["agri"]["open"].reindex(calendar)
    out["high"] = data["agri"]["high"].reindex(calendar)
    out["low"] = data["agri"]["low"].reindex(calendar)
    out["volume"] = data["agri"]["volume"].reindex(calendar)
    out["amount"] = data["agri"]["amount"].reindex(calendar)
    out["hs300_close"] = ff(data["hs300"]["close"])
    out["agri_cs_close"] = ff(data["agri_cs"]["close"])
    out["hog_week"] = ff(data["hog_week"]["value"])
    out["hog_fut_close"] = ff(data["hog_fut"]["close"])
    out["corn_close"] = ff(data["corn"]["close"])
    out["meal_close"] = ff(data["meal"]["close"])
    for col in ["cpi_yoy", "ppi_yoy", "m1_yoy", "m2_yoy"]:
        out[col] = ff(data["macro"][col])
    out["margin_balance"] = ff(data["margin"]["margin_balance"])
    out["rate_10y"] = ff(data["rate"]["rate_10y"])
    out["oni"] = ff(data["oni"]["value"])
    return out
