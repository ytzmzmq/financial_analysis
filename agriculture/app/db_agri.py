# -*- coding: utf-8 -*-
"""农业信号 SQLite 存储（独立于医药项目 signals.db）。

表：
- signals：每日信号快照（date 主键，首次写入后不再覆盖）
- signal_audit：每次保存尝试的追加式审计记录（含被拒绝的冲突版本）
- system_log：错误/警告日志（source/level/message）
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
from datetime import datetime
from pathlib import Path

_AGRI_ROOT = Path(__file__).resolve().parents[1]
DB_PATH = _AGRI_ROOT / "data" / "processed" / "signals.db"


class SignalConflictError(RuntimeError):
    """同一日期已存在不同信号；保留原始证据并把本次尝试写入审计表。"""


def _round_optional(value, ndigits):
    if value is None:
        return None
    value = float(value)
    return None if math.isnan(value) else round(value, ndigits)


def _get_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("""
        CREATE TABLE IF NOT EXISTS signals (
            date TEXT PRIMARY KEY,
            score REAL,
            action TEXT,
            alert_level TEXT,
            price REAL,
            holding INTEGER,
            cycle_score REAL,
            cycle_phase TEXT,
            hog_phase TEXT,
            recession_prob REAL,
            streak_days INTEGER,
            p_up_tomorrow REAL,
            panic_score REAL,
            buy_date TEXT,
            model_version TEXT,
            factor_snapshot TEXT,
            is_live INTEGER
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS system_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            source TEXT,
            level TEXT,
            message TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS signal_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            outcome TEXT NOT NULL,
            data_asof TEXT,
            run_id TEXT,
            model_version TEXT,
            payload TEXT NOT NULL
        )
    """)
    conn.commit()
    return conn


def save_signal(date: str, score: float, action: str, alert_level: str, price: float,
                holding: bool, cycle_score: float, cycle_phase: str, hog_phase: str,
                recession_prob: float, streak_days: int, p_up_tomorrow: float | None,
                panic_score: float, buy_date: str | None, model_version: str,
                factor_snapshot: dict | None = None, is_live: bool = True,
                run_id: str | None = None, data_asof: str | None = None) -> str:
    """首次写入返回 inserted；完全一致返回 identical；不同内容抛冲突且不覆盖。

    每次调用都会追加到 signal_audit。审计写入与首次信号写入在同一事务提交；
    冲突版本也先留证再抛 SignalConflictError，供调用方停止后续状态/推送。
    """
    payload = {
        "date": str(date),
        "score": _round_optional(score, 1),
        "action": action,
        "alert_level": alert_level,
        "price": _round_optional(price, 2),
        "holding": int(holding),
        "cycle_score": _round_optional(cycle_score, 3),
        "cycle_phase": cycle_phase,
        "hog_phase": hog_phase,
        "recession_prob": _round_optional(recession_prob, 3),
        "streak_days": int(streak_days),
        "p_up_tomorrow": _round_optional(p_up_tomorrow, 3),
        "panic_score": _round_optional(panic_score, 1),
        "buy_date": buy_date,
        "model_version": model_version,
        "factor_snapshot": json.dumps(factor_snapshot or {}, ensure_ascii=False),
        "is_live": int(is_live),
    }
    conn = _get_conn()
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT * FROM signals WHERE date = ?", (payload["date"],)
        ).fetchone()
        if existing is None:
            outcome = "inserted"
            cols = list(payload)
            conn.execute(
                f"INSERT INTO signals ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                tuple(payload[c] for c in cols),
            )
        else:
            differing = []
            for key, value in payload.items():
                old = existing[key]
                if key == "factor_snapshot":
                    try:
                        same = json.loads(old or "{}") == json.loads(value)
                    except (TypeError, ValueError):
                        same = old == value
                else:
                    same = old == value
                if not same:
                    differing.append(key)
            if differing:
                outcome = "conflict_ignored"
            else:
                outcome = "identical"
        recorded_at = datetime.now().isoformat(timespec="seconds")
        audit_run = run_id or os.environ.get("GITHUB_RUN_ID") or (
            f"local-{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
        )
        conn.execute(
            """INSERT INTO signal_audit
               (date, recorded_at, outcome, data_asof, run_id, model_version, payload)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (payload["date"], recorded_at, outcome, data_asof or payload["date"],
             audit_run, model_version, json.dumps(payload, ensure_ascii=False)),
        )
        conn.commit()
        if outcome == "conflict_ignored":
            raise SignalConflictError(
                f"signal {payload['date']} already exists with different values; "
                f"refusing overwrite (fields: {', '.join(differing)})"
            )
        return outcome
    finally:
        conn.close()


def get_history(limit: int = 300) -> list[dict]:
    conn = _get_conn()
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM signals ORDER BY date DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_position_before(date: str) -> dict | None:
    """date（不含）之前最近一条信号的持仓状态。"""
    conn = _get_conn()
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT holding, buy_date, action FROM signals WHERE date < ? ORDER BY date DESC LIMIT 1",
        (str(date),),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def log_error(source: str, message: str, level: str = "error") -> None:
    conn = _get_conn()
    conn.execute(
        "INSERT INTO system_log (timestamp, source, level, message) VALUES (?, ?, ?, ?)",
        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), source, level, message[:2000]),
    )
    conn.commit()
    conn.close()
