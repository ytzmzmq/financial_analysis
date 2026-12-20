"""数据完整性回归测试（离线，stdlib unittest）。

覆盖本次整改的四条关键不变量：
1. 农业实时取数不允许静默使用旧缓存；主序列/两个参考市场必须等于应完成交易日。
2. 信号日期首次写入后不可被覆盖；相同重跑幂等，冲突只追加审计证据。
3. 预检按医药/农业各自目标独立放行，不能用医药已落库掩盖农业缺信号。
4. 过去正常级别不能覆盖后续硬错误。
"""
from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import db as med_db  # noqa: E402
from agriculture.app import db_agri  # noqa: E402
from agriculture.src.data_fetcher import akshare_source as agri_src  # noqa: E402
from scripts import should_run_today as gate  # noqa: E402


def _mini_signal_db(path: Path, dates: list[str]) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE signals (date TEXT PRIMARY KEY, score REAL)")
        conn.executemany("INSERT INTO signals VALUES (?, 0)", [(d,) for d in dates])
        conn.commit()


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.med = Path(self.tmp.name) / "med.db"
        self.agri = Path(self.tmp.name) / "agri.db"

    def _plan(self, med_dates, agri_dates, when, force=False):
        self.med.unlink(missing_ok=True)
        self.agri.unlink(missing_ok=True)
        _mini_signal_db(self.med, med_dates)
        _mini_signal_db(self.agri, agri_dates)
        now = datetime.fromisoformat(when).replace(tzinfo=gate.BEIJING)
        return gate.plan_markets(now, (self.med, self.agri), force=force)

    def test_medical_done_does_not_hide_missing_agri(self):
        # 周三 14:45：医药目标为当日；农业只要求上一工作日收盘。
        plan = self._plan(["2026-12-16"], ["2026-12-14"],
                          "2026-12-16T14:45:00")
        self.assertEqual(plan["medical_target"], "2026-12-16")
        self.assertEqual(plan["agri_target"], "2026-12-15")
        self.assertFalse(plan["medical_run"])
        self.assertTrue(plan["agri_run"])
        self.assertTrue(plan["run"])

    def test_agri_waits_for_completed_session(self):
        before = self._plan([], ["2026-12-15"], "2026-12-16T15:59:00")
        self.assertEqual(before["agri_target"], "2026-12-15")
        self.assertFalse(before["agri_run"])
        after = self._plan([], ["2026-12-15"], "2026-12-16T16:00:00")
        self.assertEqual(after["agri_target"], "2026-12-16")
        self.assertTrue(after["agri_run"])

    def test_both_done_then_force_bypasses_hit_only(self):
        plan = self._plan(["2026-12-15"], ["2026-12-15"],
                          "2026-12-16T10:00:00")
        self.assertFalse(plan["run"])
        self.assertFalse(plan["medical_run"])
        self.assertFalse(plan["agri_run"])
        forced = self._plan(["2026-12-15"], ["2026-12-15"],
                            "2026-12-16T10:00:00", force=True)
        self.assertTrue(forced["medical_run"])
        self.assertTrue(forced["agri_run"])


class ImmutableSignalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_medical_insert_identical_conflict_and_audit(self):
        db_path = Path(self.tmp.name) / "medical.db"
        rules = [{"name": "L1", "triggered": False},
                 {"name": "M1", "triggered": False},
                 {"name": "S3", "triggered": False},
                 {"name": "V1", "triggered": True}]
        base = dict(
            date="2026-12-15", score=2.0, armed=False, alert_level="yellow",
            price=7267.44, rsi=float("nan"), drawdown_13w=3.0, val_pct_5y=15.0,
            rules_status=rules, distance_to_trigger={"S3": {}, "V1": {}},
            model_version="V5.2", signal_tier="hold", n_factors=1,
            is_live_signal=True, factor_snapshot={"n_factors": 1},
            l1_triggered=False, run_id="test-run",
        )
        with patch.object(med_db, "DB_PATH", db_path):
            self.assertEqual(med_db.save_signal(**base), "inserted")
            # NaN 应统一成 NULL；相同重跑不能因 NaN != NaN 被误判为冲突。
            self.assertEqual(med_db.save_signal(**base), "identical")
            changed = dict(base, price=7270.0)
            with self.assertRaises(med_db.SignalConflictError):
                med_db.save_signal(**changed)
            rows = med_db.get_history(10)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["price"], 7267.44)

        with closing(sqlite3.connect(db_path)) as conn:
            outcomes = [r[0] for r in conn.execute(
                "SELECT outcome FROM signal_audit ORDER BY id")]
            payloads = [r[0] for r in conn.execute(
                "SELECT payload FROM signal_audit WHERE outcome='conflict_ignored'")]
        self.assertEqual(outcomes, ["inserted", "identical", "conflict_ignored"])
        self.assertEqual(len(payloads), 1)
        self.assertIn("7270.0", payloads[0])

    def test_agri_insert_identical_conflict_and_audit(self):
        db_path = Path(self.tmp.name) / "agri.db"
        base = dict(
            date="2026-12-15", score=40.0, action="持有", alert_level="YELLOW",
            price=2568.0, holding=True, cycle_score=0.054,
            cycle_phase="收缩", hog_phase="收缩", recession_prob=0.906,
            streak_days=1, p_up_tomorrow=float("nan"), panic_score=40.0,
            buy_date="2026-07-01", model_version="V1.3",
            factor_snapshot={"event": "持有"}, is_live=True, run_id="test-run",
        )
        with patch.object(db_agri, "DB_PATH", db_path):
            self.assertEqual(db_agri.save_signal(**base), "inserted")
            self.assertEqual(db_agri.save_signal(**base), "identical")
            with self.assertRaises(db_agri.SignalConflictError):
                db_agri.save_signal(**dict(base, score=41.0, panic_score=41.0))
            rows = db_agri.get_history(10)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["score"], 40.0)
            self.assertEqual(rows[0]["alert_level"], "YELLOW")

        with closing(sqlite3.connect(db_path)) as conn:
            outcomes = [r[0] for r in conn.execute(
                "SELECT outcome FROM signal_audit ORDER BY id")]
        self.assertEqual(outcomes, ["inserted", "identical", "conflict_ignored"])


def _frame(dates):
    df = pd.DataFrame({"close": [1.0] * len(dates)},
                      index=pd.to_datetime(dates))
    df.attrs["fetch_status"] = "online"
    return df


class FreshnessTests(unittest.TestCase):
    def test_all_three_series_match_expected(self):
        data = {
            "agri": _frame(["2026-12-14", "2026-12-15"]),
            "hs300": _frame(["2026-12-15"]),
            "agri_cs": _frame(["2026-12-15"]),
        }
        result = agri_src.assess_live_freshness(data, "2026-12-15")
        self.assertTrue(result["ok"], result["reason"])
        self.assertEqual(result["primary_last_date"], "2026-12-15")
        self.assertEqual(result["source_modes"]["agri"], "online")

    def test_stale_primary_fails(self):
        data = {
            "agri": _frame(["2026-12-11"]),
            "hs300": _frame(["2026-12-15"]),
            "agri_cs": _frame(["2026-12-15"]),
        }
        result = agri_src.assess_live_freshness(data, "2026-12-15")
        self.assertFalse(result["ok"])
        self.assertIn("2026-12-11", result["reason"])

    def test_each_reference_required(self):
        data = {
            "agri": _frame(["2026-12-15"]),
            "hs300": _frame(["2026-12-15"]),
            "agri_cs": _frame(["2026-12-14"]),
        }
        result = agri_src.assess_live_freshness(data, "2026-12-15")
        self.assertFalse(result["ok"])
        self.assertIn("上证农业参考序列", result["reason"])

    def test_unfinished_or_future_bar_rejected(self):
        data = {
            "agri": _frame(["2026-12-15", "2026-12-16"]),
            "hs300": _frame(["2026-12-15"]),
            "agri_cs": _frame(["2026-12-15"]),
        }
        result = agri_src.assess_live_freshness(data, "2026-12-15")
        self.assertFalse(result["ok"])
        self.assertIn("2026-12-16", result["reason"])


class CachePolicyTests(unittest.TestCase):
    def test_strict_fallback_refuses_old_cache_but_opt_in_allowed(self):
        with tempfile.TemporaryDirectory() as td, patch.object(agri_src, "CACHE_DIR", Path(td)):
            old = _frame(["2026-12-10", "2026-12-11"])
            old.index.name = "date"
            agri_src._write_cache("unit", old)

            def offline():
                raise ConnectionError("offline")

            with self.assertRaises(RuntimeError) as caught:
                agri_src._fetch("unit", offline, None, allow_stale_fallback=False)
            self.assertIn("拒绝静默使用", str(caught.exception))
            self.assertIn("2026-12-11", str(caught.exception))

            allowed = agri_src._fetch("unit", offline, None, allow_stale_fallback=True)
            self.assertEqual(allowed.attrs["fetch_status"], "cache_fallback")
            self.assertEqual(allowed["close"].tolist(), [1.0, 1.0])

    def test_online_success_marks_source_and_updates_cache(self):
        with tempfile.TemporaryDirectory() as td, patch.object(agri_src, "CACHE_DIR", Path(td)):
            fresh = _frame(["2026-12-14", "2026-12-15"])
            fresh.index.name = "date"
            out = agri_src._fetch("unit", lambda: fresh.copy(), None,
                                  allow_stale_fallback=False)
            self.assertEqual(out.attrs["fetch_status"], "online")
            self.assertEqual(out.attrs["fetch_last_date"], "2026-12-15")
            cached = agri_src._read_cache("unit")
            self.assertEqual(len(cached), 2)


class ParserPriorityTests(unittest.TestCase):
    def _run(self, cwd, *args):
        completed = subprocess.run(
            [sys.executable, *map(str, args)], cwd=cwd,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode("utf-8", "replace"))

    def test_medical_late_hard_error_beats_earlier_yellow(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, "output.txt").write_text(
                "  [YELLOW] 近触发\n  [ERROR] 信号保存失败\n", encoding="utf-8")
            self._run(td, ROOT / "app" / "ci_parse.py")
            fields = dict(line.split("=", 1) for line in
                          Path(td, "alert_result.txt").read_text(encoding="utf-8").splitlines())
            self.assertEqual(fields["alert"], "error")

    def test_agri_late_hard_error_beats_earlier_yellow(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, "output_agri.txt").write_text(
                "[YELLOW] Score: 40\n[ERROR] 农业信号保存失败\n", encoding="utf-8")
            self._run(td, ROOT / "agriculture" / "app" / "ci_parse_agri.py")
            fields = dict(line.split("=", 1) for line in
                          Path(td, "alert_result_agri.txt").read_text(encoding="utf-8").splitlines())
            self.assertEqual(fields["alert"], "error")

    def test_warn_without_signal_is_error(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, "output.txt").write_text("  [WARN] auxiliary data unavailable\n",
                                             encoding="utf-8")
            self._run(td, ROOT / "app" / "ci_parse.py")
            fields = dict(line.split("=", 1) for line in
                          Path(td, "alert_result.txt").read_text(encoding="utf-8").splitlines())
            self.assertEqual(fields["alert"], "error")


class AlertAndDbBugfixTests(unittest.TestCase):
    def test_v52_alert_level_ignores_non_price_skew_and_rsi_gaps(self):
        from src.models.rule_registry import MODEL_CONFIGS
        from src.models.turning_points import alert_level, distance_to_trigger

        idx = pd.date_range("2025-01-03", periods=60, freq="W-FRI")
        # 价格远高于 15% 分位（最后 1 周在区间高位），但 M1 偏度=-0.55（距 -1.5 仅 0.95）、
        # L1 RSI=31.0（距 30 仅 1.0）。旧代码把 0.95/1.0 当作 <=2.5% 误报 yellow。
        prices = pd.Series([7000.0 + i * 20.0 for i in range(60)], index=idx)
        df = pd.DataFrame({
            "price": prices,
            "score": 0.0,
            "signal_tier": "hold",
            "n_factors": 0,
            "rule_S3": 0,
            "rule_V1": 0,
            "rsi": 31.0,
            "skew_13w": -0.55,
        }, index=idx)
        cfg = MODEL_CONFIGS["V5.2"]

        dist = distance_to_trigger(df, prices, config=cfg)
        self.assertTrue(dist["S3"]["is_price_distance"])
        self.assertTrue(dist["V1"]["is_price_distance"])
        self.assertFalse(dist["L1"]["is_price_distance"])
        self.assertFalse(dist["M1"]["is_price_distance"])
        self.assertIsNone(dist["L1"]["trigger_price"])
        self.assertIsNone(dist["M1"]["trigger_price"])

        res = alert_level(df, prev_score=0.0, config=cfg)
        self.assertEqual(res["level"], "silent")

        # 若 V1 触发价就在当前价下方 1% 以内，应正常触发 yellow
        v1_q = prices.tail(260).quantile(0.15)
        df_near = df.copy()
        df_near.iloc[-1, df_near.columns.get_loc("price")] = v1_q * 1.01
        res_near = alert_level(df_near, prev_score=0.0, config=cfg)
        self.assertEqual(res_near["level"], "yellow")

    def test_db_ensure_column_no_double_quoted_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "clean_defaults.db"
            with patch.object(med_db, "DB_PATH", db_path):
                conn = med_db._get_conn()
                try:
                    info = {r[1]: r[4] for r in conn.execute("PRAGMA table_info(signals)")}
                finally:
                    conn.close()
            self.assertEqual(info["model_version"], "'V5.1'")
            self.assertEqual(info["signal_tier"], "''")
            self.assertEqual(info["factor_snapshot"], "'{}'")

    def test_serverchan_checks_json_business_code(self):
        import io
        from agriculture.app import notify_combined
        from app import notify as med_notify

        class _Resp:
            def __init__(self, payload: bytes):
                self._bio = io.BytesIO(payload)

            def read(self):
                return self._bio.read()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        for mod in (notify_combined, med_notify):
            with patch("urllib.request.urlopen", return_value=_Resp(b'{"code": 40001, "message": "quota"}')):
                self.assertFalse(mod.push_serverchan("t", "c", "fake-key"))
            with patch("urllib.request.urlopen", return_value=_Resp(b'{"code": 0, "message": ""}')):
                self.assertTrue(mod.push_serverchan("t", "c", "fake-key"))


class PortfolioAndRulesTests(unittest.TestCase):
    def test_analyze_portfolio_weights_drift_and_risk_contrib(self):
        from app.portfolio_tracker import analyze_portfolio

        idx = pd.date_range("2025-01-02", periods=60, freq="B")
        # 构造高波权益 + 短债 + 中长纯债，验证权重、偏离、方差贡献与债基护栏
        eq_nav = pd.Series([1.0 + 0.02 * ((-1) ** i) + i * 0.001 for i in range(60)], index=idx)
        sb_nav = pd.Series([1.0 + i * 0.0001 for i in range(60)], index=idx)
        lb_nav = pd.Series([1.05] * 30 + [1.03] * 30, index=idx)  # 回撤约 -1.9%
        cfg = {
            "target_allocation": {
                "equity": 0.30, "bond": 0.70, "rebalance_band": 0.05,
                "min_short_bond_share_of_bond": 0.40,
            },
            "holdings": [
                {"code": "111111", "name": "示例权益C", "amount_cny": 4000.0, "asset_group": "equity", "sub_class": "equity_dividend_lowvol"},
                {"code": "222222", "name": "示例中短债C", "amount_cny": 3000.0, "asset_group": "bond", "sub_class": "bond_short_medium"},
                {"code": "333333", "name": "示例稳健债C", "amount_cny": 3000.0, "asset_group": "bond", "sub_class": "bond_medium_long"},
            ],
        }
        state = analyze_portfolio(
            cfg,
            {"111111": eq_nav, "222222": sb_nav, "333333": lb_nav},
            macro={"cn10y": 1.5, "cn10y_chg_20d_bp": 25.0},
        )
        self.assertEqual(state["total_amount_cny"], 10000.0)
        self.assertEqual(state["drifts"]["equity"]["actual_pct"], 40.0)
        self.assertTrue(state["drifts"]["equity"]["breach"])
        self.assertGreater(state["risk_contribution_pct"]["111111"], 95.0)
        self.assertEqual(state["bond_guardrail"]["short_bond_share_pct"], 50.0)
        self.assertLess(state["bond_guardrail"]["worst_long_bond_dd_1y_pct"], -1.0)

    def test_rules_engine_real_holding_isolation_and_bond_guardrail(self):
        import json
        from app.rules_engine import render_rules_section

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config").mkdir(parents=True)
            (root / "data" / "processed").mkdir(parents=True)
            (root / "config" / "personal_rules.json").write_text(
                (ROOT / "config" / "personal_rules.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            # 无本地持仓文件（模拟云端 CI）：本地专属规则自动折叠为单行提示，不刷 6 行废话
            ci_text = render_rules_section(root)
            self.assertIn("云端推送已自动折叠", ci_text)
            self.assertNotIn("A1 分批止盈(农业)", ci_text)
            self.assertNotIn("P1 核心股债再平衡偏离", ci_text)

            # 有本地持仓文件且农业/医药均空仓，同时触发 P1 再平衡与 P2 债基双层护栏
            (root / "data" / "processed" / "portfolio_state.json").write_text(json.dumps({
                "total_amount_cny": 10000.0,
                "drifts": {
                    "equity": {"actual_pct": 36.5, "target_pct": 30.0, "drift_pp": 6.5, "breach": True},
                    "bond": {"actual_pct": 63.5, "target_pct": 70.0, "drift_pp": -6.5, "breach": True},
                },
                "bond_guardrail": {
                    "short_bond_share_pct": 35.0,
                    "min_short_bond_share_pct": 40.0,
                    "worst_long_bond_dd_1y_pct": -1.45,
                },
                "sector_positions": {
                    "agriculture": {"held": False, "amount_cny": 0.0},
                    "medical": {"held": False, "amount_cny": 0.0},
                },
                "macro": {"cn10y": 1.85, "cn10y_chg_20d_bp": 24.0},
            }, ensure_ascii=False), encoding="utf-8")

            local_text = render_rules_section(root)
            self.assertIn("A1 分批止盈(农业):当前未持有，不适用", local_text)
            self.assertIn("M3 分批止盈(医药):当前未持有，不适用", local_text)
            self.assertIn("✅ P1", local_text)
            self.assertIn("✅ P2", local_text)
            self.assertIn("利率冲击", local_text)
            self.assertIn("勿恐慌赎回", local_text)
            self.assertIn("流动性缓冲偏低", local_text)

    def test_ci_parse_decimal_score_and_notify_format_strips_noise(self):
        from agriculture.app import notify_combined

        with tempfile.TemporaryDirectory() as td:
            sample = (
                "[2026-12-18 周五 06:46:28] 运行监控...\n"
                "[AKShare] SW实时(追加): 801150=7200.47 (2026-12-18)\n"
                "  [SILENT] 常态区间。\n"
                "  推送标题: ⚪ 医药板块常态区间 [Hold] (Score=2.0)\n"
                "日期: 2026-12-18\n"
                "指数: 7200\n"
                "Score: 2.0/9.5  (1个因子触发)\n"
                "--- 因子状态 ---\n"
                "✅ V1:估值冰点(2.0分): 14% (阈值: < 15%分位)\n"
                "  推送已发送\n"
            )
            Path(td, "output.txt").write_text(sample, encoding="utf-8")
            completed = subprocess.run(
                [sys.executable, str(ROOT / "app" / "ci_parse.py")],
                cwd=td, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
            )
            self.assertEqual(completed.returncode, 0)
            fields = dict(line.split("=", 1) for line in
                          Path(td, "alert_result.txt").read_text(encoding="utf-8").splitlines())
            self.assertEqual(fields["alert"], "silent")
            self.assertEqual(fields["score"], "2.0")

            old_cwd = Path.cwd()
            try:
                import os
                os.chdir(td)
                md = notify_combined.format_market_md("output.txt")
            finally:
                os.chdir(old_cwd)
            self.assertNotIn("[AKShare]", md)
            self.assertNotIn("推送已发送", md)
            self.assertIn("**因子状态**", md)
            self.assertIn("Score: 2.0/9.5", md)


if __name__ == "__main__":
    unittest.main()
