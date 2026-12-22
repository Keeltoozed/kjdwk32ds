"""
auto_calibrator.py — Автономная 3-уровневая самокалибровка бота под живой рынок Solana.

Уровень 1 — Динамическая индексация по курсу SOL:
  При росте/падении SOL долларовые пороги (liq, vol5) автоматически масштабируются
  в безопасных границах относительно опорного курса (AUTO_CALIBRATE_SOL_REF_USD = $60).

Уровень 2 — Скользящая перекалибровка каждые 30 мин по живым ракетам и рагам (6ч окно):
  • Собирает завершённые сканы за последние 6 часов из shadow_trades.db
    (all_scanned_tokens + rejected_tokens, дедуп по mint).
  • Если чистых не-раг ракет (>= +80%) >= 5, плавно (EMA 0.35) подтягивает
    SWEETSPOT_MIN_VOL5_USD, SWEETSPOT_MIN_BUYS5, SWEETSPOT_MIN_LIQ_USD,
    SWEETSPOT_MAX_LIQ_USD, SWEETSPOT_MIN_VOL_TO_LIQ и CURVE_MIN_LIQ_USD к реальным
    квантилям рынка (с жёсткими предохранителями).
  • Защита от всплеска рагов: если среди последних 10 закрытых сделок >= 30% рагов
    (минимум 5 сделок), затягивает порог V4 (+5%) и поднимает vol5/buys5.
  • Выход из засухи: если за 2 часа 0 входов, а упущено >= 3 чистых 2x+ ракет,
    мягко ослабляет порог V4 (-5%) и vol5/buys5 (строго внутри безопасных границ).
  • НИКОГДА не трогает жёсткие антискам-фильтры (GoPlus, FCR, unlocked LP, max_rug_prob, SL).

Уровень 3 — Автономное переобучение V4/V5 ML + хот-релоад без перезапуска:
  Раз в 6 часов (при >= 250 завершённых сканах и +150 новых с прошлого обучения)
  переобучает memecoin_v4_3ml.joblib в отдельном процессе через train_memecoin_v4_3ml.py,
  проверяет качество (AUC >= 0.68 для 50% и >= 0.65 для 2x+) и атомарно подменяет бандл.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

import config

AUTO_CALIBRATION_FILE = "auto_calibration.json"
DEFAULT_DB_PATH = "shadow_trades.db"
DEFAULT_MODEL_PATH = "memecoin_v4_3ml.joblib"

_ISO_FRAC_RE = re.compile(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(\.(\d+))?(.*)$")


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


def _ema(cur: float, target: float, alpha: float = 0.35) -> float:
    return (1.0 - alpha) * float(cur) + alpha * float(target)


def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        x = float(v)
        return default if (math.isnan(x) or math.isinf(x)) else x
    except Exception:
        return default


def _parse_ts_sec(ts_val: Any) -> float:
    if isinstance(ts_val, (int, float)):
        x = float(ts_val)
        return x / 1000.0 if x > 1e12 else x
    s = str(ts_val or "").strip()
    if not s:
        return 0.0
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    m = _ISO_FRAC_RE.match(s)
    if not m:
        return 0.0
    base, _, frac, tz = m.groups()
    base = base.replace(" ", "T")
    norm = f"{base}.{(frac + '000000')[:6]}" if frac else base
    tz = (tz or "").strip()
    if re.match(r"^[+-]\d{2}$", tz):
        tz = tz + ":00"
    elif re.match(r"^[+-]\d{4}$", tz):
        tz = f"{tz[:3]}:{tz[3:]}"
    if not tz:
        tz = "+00:00"
    try:
        return dt.datetime.fromisoformat(norm + tz).timestamp()
    except Exception:
        return 0.0


def _get_live_sol_price() -> float:
    try:
        import sol_price
        px = _safe_float(sol_price.get_sol_price_sync(), 0.0)
        if px > 5.0:
            return px
    except Exception:
        pass
    return _safe_float(getattr(config, "AUTO_CALIBRATE_SOL_REF_USD", 60.0), 60.0)


def _get_sol_scale(sol_px: Optional[float] = None) -> Tuple[float, float]:
    px = sol_px if (sol_px is not None and sol_px > 5.0) else _get_live_sol_price()
    ref = max(10.0, _safe_float(getattr(config, "AUTO_CALIBRATE_SOL_REF_USD", 60.0), 60.0))
    return px, _clamp(px / ref, 0.50, 4.00)


def _bounds_for_scale(sol_scale: float) -> Dict[str, Tuple[float, float]]:
    return {
        "SWEETSPOT_MIN_VOL5_USD": (600.0 * sol_scale, 3500.0 * sol_scale),
        "SWEETSPOT_MIN_BUYS5": (15.0, 45.0),
        "SWEETSPOT_MIN_LIQ_USD": (2800.0 * sol_scale, 5500.0 * sol_scale),
        "SWEETSPOT_MAX_LIQ_USD": (25000.0 * sol_scale, 60000.0 * sol_scale),
        "SWEETSPOT_MIN_VOL_TO_LIQ": (0.08, 0.25),
        "CURVE_MIN_LIQ_USD": (1500.0 * sol_scale, 3200.0 * sol_scale),
        "ROCKET_XGB_STAGE1_THRESHOLD": (28.0, 55.0),
    }


def _load_state(path: str = AUTO_CALIBRATION_FILE) -> Dict[str, Any]:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"history": [], "last_retrain_ts": 0.0, "last_retrain_n": 0}


def _save_state(state: Dict[str, Any], path: str = AUTO_CALIBRATION_FILE) -> None:
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:
        print(f"⚠️ [AUTO-CAL] Не удалось сохранить {path}: {e}")


def _apply_thresholds(params: Dict[str, float]) -> None:
    """Атомарно обновляет только безопасные калибруемые пороги в config."""
    config.SWEETSPOT_MIN_VOL5_USD = round(float(params["SWEETSPOT_MIN_VOL5_USD"]), 0)
    config.SWEETSPOT_MIN_BUYS5 = int(round(float(params["SWEETSPOT_MIN_BUYS5"])))
    config.SWEETSPOT_MIN_LIQ_USD = round(float(params["SWEETSPOT_MIN_LIQ_USD"]), 0)
    config.SWEETSPOT_MAX_LIQ_USD = round(float(params["SWEETSPOT_MAX_LIQ_USD"]), 0)
    config.SWEETSPOT_MIN_VOL_TO_LIQ = round(float(params["SWEETSPOT_MIN_VOL_TO_LIQ"]), 3)
    config.CURVE_MIN_LIQ_USD = round(float(params["CURVE_MIN_LIQ_USD"]), 0)

    thr = round(float(params["ROCKET_XGB_STAGE1_THRESHOLD"]), 1)
    config.ROCKET_XGB_STAGE1_THRESHOLD = thr
    config.ROCKET_XGB_FINAL_THRESHOLD = thr
    config.ROCKET_XGB_THRESHOLD = thr
    config.ROCKET_XGB_UNLOCKED_CUSTOM_MIN = round(min(70.0, thr + 5.0), 1)
    config.ROCKET_XGB_STAGE1_MIN_SCORE = round(max(25.0, thr - 5.0), 1)


def _load_recent_completed_rows(
    db_path: str = DEFAULT_DB_PATH,
    window_hours: float = 6.0,
    now_ts: Optional[float] = None,
) -> List[Dict[str, Any]]:
    if not db_path or not os.path.exists(db_path) or os.path.getsize(db_path) == 0:
        return []
    now = now_ts if now_ts is not None else time.time()
    cutoff_ts = now - window_hours * 3600.0
    by_mint: Dict[str, Dict[str, Any]] = {}

    try:
        with sqlite3.connect(db_path) as conn:
            for table, ts_col in (("all_scanned_tokens", "scanned_at"), ("rejected_tokens", "rejected_at")):
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone()
                if not exists:
                    continue
                cols = {c[1] for c in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                if "features" not in cols or "outcome" not in cols:
                    continue
                reason_col = "reason" if "reason" in cols else "''"
                liq_col = "liquidity" if "liquidity" in cols else "0.0"
                rows = conn.execute(
                    f"""
                    SELECT mint, symbol, {ts_col}, {reason_col}, {liq_col},
                           hypothetical_pnl, current_pnl, outcome, features
                    FROM {table}
                    WHERE outcome != 'PENDING' AND features IS NOT NULL AND length(features) > 10
                    ORDER BY {ts_col} DESC
                    LIMIT 2000
                    """
                ).fetchall()
                for mint, sym, ts_raw, reason, liq_raw, pk_raw, cur_raw, out_raw, feat_raw in rows:
                    m = str(mint or "").strip()
                    if not m:
                        continue
                    t_sec = _parse_ts_sec(ts_raw)
                    if t_sec <= 0 or t_sec < cutoff_ts:
                        continue
                    try:
                        fd = json.loads(feat_raw) if isinstance(feat_raw, str) else {}
                        if not isinstance(fd, dict) or not fd:
                            continue
                    except Exception:
                        continue
                    liq = _safe_float(fd.get("liquidity"), _safe_float(liq_raw, 0.0))
                    if liq <= 0:
                        liq = _safe_float(liq_raw, 0.0)
                    vol5 = _safe_float(fd.get("volume_m5"), 0.0)
                    buys5 = _safe_float(fd.get("buys_m5"), 0.0)
                    v2l = _safe_float(fd.get("vol_to_liq"), vol5 / max(liq, 1.0) if liq > 0 else 0.0)
                    pk = _safe_float(pk_raw, 0.0)
                    cur = _safe_float(cur_raw, 0.0)
                    out_s = str(out_raw or "")
                    _out_low = out_s.lower()
                    _rsn_low = str(reason or "").lower()
                    is_scam_or_dust = bool(
                        ("🛡️" in out_s) or ("скам" in _out_low) or ("ловушка" in _out_low)
                        or ("ханипот" in _out_low) or ("неликвид" in _out_low) or ("нет цены" in _out_low)
                        or (0.0 < liq < 1500.0)
                        or any(t in _rsn_low for t in (
                            "pumpswap-trap", "pumpswap-scam", "mimic", "bad-creator", "fcr",
                            "sybil", "honeypot", "unlocked", "meteora-unlocked", "copycat", "wash-bot"
                        ))
                    )
                    is_rug = bool(cur <= -80.0 or ("LP Rug" in out_s) or ("Ликва вынута" in out_s) or ("раг" in _out_low))
                    rec = {
                        "mint": m,
                        "symbol": str(sym or ""),
                        "ts_sec": t_sec,
                        "reason": str(reason or ""),
                        "liquidity": liq,
                        "volume_m5": vol5,
                        "buys_m5": buys5,
                        "vol_to_liq": v2l,
                        "peak_pnl": pk,
                        "current_pnl": cur,
                        "is_rug": is_rug,
                        "is_scam_or_dust": is_scam_or_dust,
                    }
                    prev = by_mint.get(m)
                    if prev is None or (rec["peak_pnl"] > prev["peak_pnl"]) or (rec["ts_sec"] > prev["ts_sec"]):
                        by_mint[m] = rec
    except Exception as e:
        print(f"⚠️ [AUTO-CAL] Ошибка чтения {db_path}: {e}")
    return list(by_mint.values())


def _extract_tracker_stats(tracker: Any, now_ts: Optional[float] = None) -> Tuple[int, int, float]:
    """Возвращает (entries_2h, closed_recent_n, recent_rug_rate)."""
    if tracker is None:
        return 0, 0, 0.0
    now = now_ts if now_ts is not None else time.time()
    positions = getattr(tracker, "positions", None) or {}
    if isinstance(positions, dict):
        pos_list = list(positions.values())
    else:
        pos_list = list(positions)

    entries_2h = 0
    closed_recs: List[Tuple[float, bool]] = []
    for p in pos_list:
        if isinstance(p, dict):
            et = _parse_ts_sec(p.get("entry_time"))
            xt = _parse_ts_sec(p.get("exit_time"))
            st = str(p.get("status", "")).lower()
            rsn = str(p.get("exit_reason", "")).lower()
            amt = _safe_float(p.get("original_amount_usd") or p.get("amount_usd"), 1.0)
            pnl_usd = _safe_float(p.get("pnl_usd"), 0.0)
        else:
            et = _parse_ts_sec(getattr(p, "entry_time", 0.0))
            xt = _parse_ts_sec(getattr(p, "exit_time", 0.0))
            st = str(getattr(p, "status", "")).lower()
            rsn = str(getattr(p, "exit_reason", "")).lower()
            amt = _safe_float(getattr(p, "original_amount_usd", 0.0) or getattr(p, "amount_usd", 0.0), 1.0)
            pnl_usd = _safe_float(getattr(p, "pnl_usd", 0.0), 0.0)
        if et > 0 and (now - et) <= 7200.0:
            entries_2h += 1
        if st == "closed":
            pnl_pct = (pnl_usd / amt * 100.0) if amt > 0 else 0.0
            is_rug = bool(pnl_pct <= -45.0 or "rug" in rsn or "drain" in rsn or "zero" in rsn)
            closed_recs.append((xt or et, is_rug))

    closed_recs.sort(key=lambda x: x[0], reverse=True)
    last10 = closed_recs[:10]
    n_closed = len(last10)
    rug_rate = (sum(1 for _, rg in last10 if rg) / n_closed) if n_closed > 0 else 0.0
    return entries_2h, n_closed, rug_rate


def load_saved_calibration_on_startup(path: str = AUTO_CALIBRATION_FILE) -> None:
    """Подгружает последнюю сохранённую авто-калибровку при старте (внутри безопасных границ)."""
    if not getattr(config, "AUTO_CALIBRATE_ENABLED", True):
        return
    st = _load_state(path)
    saved = st.get("active_params")
    if not isinstance(saved, dict):
        return
    sol_px, sol_scale = _get_sol_scale()
    bounds = _bounds_for_scale(sol_scale)
    merged: Dict[str, float] = {}
    for k, (lo, hi) in bounds.items():
        raw = _safe_float(saved.get(k), _safe_float(getattr(config, k, lo), lo))
        merged[k] = _clamp(raw, lo, hi)
    _apply_thresholds(merged)
    print(
        f"🧠 [AUTO-CAL] Восстановлена калибровка (SOL=${sol_px:.1f}): "
        f"vol5>=${config.SWEETSPOT_MIN_VOL5_USD:,.0f}, buys>={config.SWEETSPOT_MIN_BUYS5}, "
        f"liq=[${config.SWEETSPOT_MIN_LIQ_USD:,.0f}..${config.SWEETSPOT_MAX_LIQ_USD:,.0f}], "
        f"V4>={config.ROCKET_XGB_STAGE1_THRESHOLD:.0f}%"
    )


def run_calibration_cycle(
    analyzer: Any = None,
    tracker: Any = None,
    db_path: str = DEFAULT_DB_PATH,
    state_path: str = AUTO_CALIBRATION_FILE,
    sol_price_override: Optional[float] = None,
    window_hours: float = 6.0,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Выполняет 1 цикл самокалибровки (Уровень 1 + Уровень 2) и сохраняет состояние."""
    now = now_ts if now_ts is not None else time.time()
    sol_px, sol_scale = _get_sol_scale(sol_price_override)
    bounds = _bounds_for_scale(sol_scale)
    state = _load_state(state_path)

    # Текущие значения (сначала приводим в коридор нового курса SOL)
    cur_params: Dict[str, float] = {
        k: _clamp(_safe_float(getattr(config, k, lo), lo), lo, hi)
        for k, (lo, hi) in bounds.items()
    }
    new_params = dict(cur_params)
    reasons: List[str] = []

    prev_scale = _safe_float(state.get("sol_scale"), sol_scale)
    if prev_scale > 0 and abs(sol_scale - prev_scale) / prev_scale >= 0.08:
        ratio = sol_scale / prev_scale
        for k in ("SWEETSPOT_MIN_VOL5_USD", "SWEETSPOT_MIN_LIQ_USD", "SWEETSPOT_MAX_LIQ_USD", "CURVE_MIN_LIQ_USD"):
            lo, hi = bounds[k]
            new_params[k] = _clamp(cur_params[k] * ratio, lo, hi)
        reasons.append(f"SOL-scale {prev_scale:.2f}x->{sol_scale:.2f}x (${sol_px:.1f})")

    # Уровень 2: анализ последних 6 часов живых завершённых сканов
    rows = _load_recent_completed_rows(db_path=db_path, window_hours=window_hours, now_ts=now)
    entries_2h, closed_recent, rug_rate = _extract_tracker_stats(tracker, now_ts=now)
    winners = [
        r for r in rows
        if r["peak_pnl"] >= 80.0
        and not r["is_rug"]
        and not r.get("is_scam_or_dust", False)
        and r["liquidity"] >= 1500.0
        and r["volume_m5"] > 0
        and r["buys_m5"] > 0
    ]
    missed_clean_2x = [
        r for r in rows
        if r["peak_pnl"] >= 100.0
        and not r["is_rug"]
        and not r.get("is_scam_or_dust", False)
        and any(tag in r["reason"].lower() for tag in ("sweetspot", "rocket-xgb", "curve-"))
    ]

    if len(winners) >= 5:
        v_arr = np.array([r["volume_m5"] for r in winners], dtype=np.float64)
        b_arr = np.array([r["buys_m5"] for r in winners], dtype=np.float64)
        l_arr = np.array([r["liquidity"] for r in winners], dtype=np.float64)
        v2l_arr = np.array([r["vol_to_liq"] for r in winners if r["vol_to_liq"] > 0], dtype=np.float64)

        tgt_vol5 = float(np.percentile(v_arr, 25))
        tgt_buys5 = float(np.percentile(b_arr, 25))
        tgt_liq_min = float(np.percentile(l_arr, 15))
        tgt_liq_max = float(np.percentile(l_arr, 85)) * 1.15
        tgt_v2l = float(np.percentile(v2l_arr, 20)) if len(v2l_arr) >= 3 else new_params["SWEETSPOT_MIN_VOL_TO_LIQ"]

        alpha = 0.35
        ema_vol5 = _ema(new_params["SWEETSPOT_MIN_VOL5_USD"], tgt_vol5, alpha)
        ema_buys5 = _ema(new_params["SWEETSPOT_MIN_BUYS5"], tgt_buys5, alpha)
        ema_liq_min = _ema(new_params["SWEETSPOT_MIN_LIQ_USD"], tgt_liq_min, alpha)
        ema_liq_max = _ema(new_params["SWEETSPOT_MAX_LIQ_USD"], tgt_liq_max, alpha)
        ema_v2l = _ema(new_params["SWEETSPOT_MIN_VOL_TO_LIQ"], tgt_v2l, alpha)
        ema_curve_min = _ema(new_params["CURVE_MIN_LIQ_USD"], tgt_liq_min * 0.55, alpha)

        # Во время засухи (0 входов за 2ч) EMA может только ослаблять нижние пороги, никогда не закручивать!
        if entries_2h == 0:
            ema_vol5 = min(new_params["SWEETSPOT_MIN_VOL5_USD"], ema_vol5)
            ema_buys5 = min(new_params["SWEETSPOT_MIN_BUYS5"], ema_buys5)
            ema_liq_min = min(new_params["SWEETSPOT_MIN_LIQ_USD"], ema_liq_min)
            ema_v2l = min(new_params["SWEETSPOT_MIN_VOL_TO_LIQ"], ema_v2l)
            ema_curve_min = min(new_params["CURVE_MIN_LIQ_USD"], ema_curve_min)

        new_params["SWEETSPOT_MIN_VOL5_USD"] = _clamp(ema_vol5, *bounds["SWEETSPOT_MIN_VOL5_USD"])
        new_params["SWEETSPOT_MIN_BUYS5"] = _clamp(ema_buys5, *bounds["SWEETSPOT_MIN_BUYS5"])
        new_params["SWEETSPOT_MIN_LIQ_USD"] = _clamp(ema_liq_min, *bounds["SWEETSPOT_MIN_LIQ_USD"])
        new_params["SWEETSPOT_MAX_LIQ_USD"] = _clamp(ema_liq_max, *bounds["SWEETSPOT_MAX_LIQ_USD"])
        new_params["SWEETSPOT_MIN_VOL_TO_LIQ"] = _clamp(ema_v2l, *bounds["SWEETSPOT_MIN_VOL_TO_LIQ"])
        new_params["CURVE_MIN_LIQ_USD"] = _clamp(ema_curve_min, *bounds["CURVE_MIN_LIQ_USD"])
        reasons.append(f"EMA квантили по {len(winners)} ракетам")

    # Защита от всплеска рагов vs выход из засухи
    regime = "NORMAL"
    if closed_recent >= 5 and rug_rate >= 0.30:
        regime = "RUG_DEFENSE"
        new_params["ROCKET_XGB_STAGE1_THRESHOLD"] = _clamp(new_params["ROCKET_XGB_STAGE1_THRESHOLD"] + 5.0, *bounds["ROCKET_XGB_STAGE1_THRESHOLD"])
        new_params["SWEETSPOT_MIN_VOL5_USD"] = _clamp(new_params["SWEETSPOT_MIN_VOL5_USD"] * 1.15, *bounds["SWEETSPOT_MIN_VOL5_USD"])
        new_params["SWEETSPOT_MIN_BUYS5"] = _clamp(new_params["SWEETSPOT_MIN_BUYS5"] + 5.0, *bounds["SWEETSPOT_MIN_BUYS5"])
        reasons.append(f"Защита от рагов ({rug_rate*100:.0f}% из {closed_recent}) -> +5% V4")
    elif entries_2h == 0 and (len(missed_clean_2x) >= 2 or len(rows) >= 120):
        regime = "DROUGHT_RELAX"
        new_params["ROCKET_XGB_STAGE1_THRESHOLD"] = _clamp(new_params["ROCKET_XGB_STAGE1_THRESHOLD"] - 5.0, *bounds["ROCKET_XGB_STAGE1_THRESHOLD"])
        new_params["SWEETSPOT_MIN_VOL5_USD"] = _clamp(new_params["SWEETSPOT_MIN_VOL5_USD"] * 0.85, *bounds["SWEETSPOT_MIN_VOL5_USD"])
        new_params["SWEETSPOT_MIN_BUYS5"] = _clamp(new_params["SWEETSPOT_MIN_BUYS5"] - 4.0, *bounds["SWEETSPOT_MIN_BUYS5"])
        new_params["SWEETSPOT_MIN_LIQ_USD"] = _clamp(new_params["SWEETSPOT_MIN_LIQ_USD"] * 0.90, *bounds["SWEETSPOT_MIN_LIQ_USD"])
        new_params["CURVE_MIN_LIQ_USD"] = _clamp(new_params["CURVE_MIN_LIQ_USD"] * 0.90, *bounds["CURVE_MIN_LIQ_USD"])
        reasons.append(f"Засуха (0 входов/2ч, сканов {len(rows)}, упущено {len(missed_clean_2x)} ракет 2x+) -> -5% V4")

    # Гарантируем liq_min < liq_max
    if new_params["SWEETSPOT_MAX_LIQ_USD"] < new_params["SWEETSPOT_MIN_LIQ_USD"] + 10000.0:
        new_params["SWEETSPOT_MAX_LIQ_USD"] = _clamp(new_params["SWEETSPOT_MIN_LIQ_USD"] + 12000.0, *bounds["SWEETSPOT_MAX_LIQ_USD"])

    # Применяем
    _apply_thresholds(new_params)

    if not reasons:
        reasons.append(f"Без сдвигов (сканов={len(rows)}, ракет={len(winners)}, входов/2ч={entries_2h})")

    ts_iso = dt.datetime.utcfromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S UTC")
    summary = {
        "updated_at": ts_iso,
        "updated_ts": now,
        "sol_price_usd": round(sol_px, 2),
        "sol_scale": round(sol_scale, 3),
        "regime": regime,
        "window_hours": window_hours,
        "rows_6h": len(rows),
        "clean_winners_6h": len(winners),
        "missed_clean_2x_6h": len(missed_clean_2x),
        "entries_2h": entries_2h,
        "recent_rug_rate": round(rug_rate, 3),
        "reason": " | ".join(reasons),
        "active_params": {
            "SWEETSPOT_MIN_VOL5_USD": float(config.SWEETSPOT_MIN_VOL5_USD),
            "SWEETSPOT_MIN_BUYS5": int(config.SWEETSPOT_MIN_BUYS5),
            "SWEETSPOT_MIN_LIQ_USD": float(config.SWEETSPOT_MIN_LIQ_USD),
            "SWEETSPOT_MAX_LIQ_USD": float(config.SWEETSPOT_MAX_LIQ_USD),
            "SWEETSPOT_MIN_VOL_TO_LIQ": float(config.SWEETSPOT_MIN_VOL_TO_LIQ),
            "CURVE_MIN_LIQ_USD": float(config.CURVE_MIN_LIQ_USD),
            "ROCKET_XGB_STAGE1_THRESHOLD": float(config.ROCKET_XGB_STAGE1_THRESHOLD),
        },
    }

    hist = list(state.get("history") or [])
    hist.append({
        "updated_at": ts_iso,
        "sol_price_usd": summary["sol_price_usd"],
        "regime": regime,
        "vol5": summary["active_params"]["SWEETSPOT_MIN_VOL5_USD"],
        "buys5": summary["active_params"]["SWEETSPOT_MIN_BUYS5"],
        "liq_min": summary["active_params"]["SWEETSPOT_MIN_LIQ_USD"],
        "liq_max": summary["active_params"]["SWEETSPOT_MAX_LIQ_USD"],
        "v4_thr": summary["active_params"]["ROCKET_XGB_STAGE1_THRESHOLD"],
        "reason": summary["reason"],
    })
    summary["history"] = hist[-20:]
    summary["last_retrain_ts"] = _safe_float(state.get("last_retrain_ts"), 0.0)
    summary["last_retrain_n"] = int(_safe_float(state.get("last_retrain_n"), 0))
    summary["last_retrain_aucs"] = state.get("last_retrain_aucs") or {}
    _save_state(summary, state_path)

    print(
        f"🧠 [AUTO-CAL] {regime} | SOL=${sol_px:.1f} ({sol_scale:.2f}x) | "
        f"vol5>=${config.SWEETSPOT_MIN_VOL5_USD:,.0f}, buys>={config.SWEETSPOT_MIN_BUYS5}, "
        f"liq=[${config.SWEETSPOT_MIN_LIQ_USD:,.0f}..${config.SWEETSPOT_MAX_LIQ_USD:,.0f}], "
        f"v/l>={config.SWEETSPOT_MIN_VOL_TO_LIQ:.2f}, curve>=${config.CURVE_MIN_LIQ_USD:,.0f}, "
        f"V4>={config.ROCKET_XGB_STAGE1_THRESHOLD:.0f}% | {summary['reason']}"
    )
    return summary


def _count_completed_with_features(db_path: str) -> int:
    if not db_path or not os.path.exists(db_path) or os.path.getsize(db_path) == 0:
        return 0
    try:
        with sqlite3.connect(db_path) as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='all_scanned_tokens'"
            ).fetchone()
            if not exists:
                return 0
            row = conn.execute(
                "SELECT count(*) FROM all_scanned_tokens WHERE outcome != 'PENDING' AND features IS NOT NULL AND length(features) > 10"
            ).fetchone()
            return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def maybe_retrain_v4_ml(
    analyzer: Any = None,
    db_path: str = DEFAULT_DB_PATH,
    model_path: str = DEFAULT_MODEL_PATH,
    state_path: str = AUTO_CALIBRATION_FILE,
    min_total_rows: int = 250,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Уровень 3: авто-дообучение V4 3-ML с контролем качества AUC и хот-релоадом."""
    now = now_ts if now_ts is not None else time.time()
    state = _load_state(state_path)
    interval_sec = float(getattr(config, "AUTO_RETRAIN_INTERVAL_HOURS", 6.0)) * 3600.0
    min_new = int(getattr(config, "AUTO_RETRAIN_MIN_NEW_ROWS", 150))
    last_ts = _safe_float(state.get("last_retrain_ts"), 0.0)
    last_n = int(_safe_float(state.get("last_retrain_n"), 0))

    n_avail = _count_completed_with_features(db_path)
    if (now - last_ts) < interval_sec:
        return {"status": "skip_interval", "n_avail": n_avail}
    if n_avail < min_total_rows:
        return {"status": "skip_too_few_rows", "n_avail": n_avail, "min_required": min_total_rows}
    if (n_avail - last_n) < min_new and last_n > 0:
        return {"status": "skip_not_enough_new", "n_avail": n_avail, "new_rows": n_avail - last_n, "min_new": min_new}

    trainer_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "train_memecoin_v4_3ml.py")
    if not os.path.exists(trainer_script):
        return {"status": "skip_missing_trainer"}

    tmp_out = model_path + ".tmp"
    try:
        proc = subprocess.run(
            [sys.executable, trainer_script, "--db", db_path, "--out", tmp_out],
            capture_output=True,
            text=True,
            timeout=240,
        )
        if proc.returncode != 0 or not os.path.exists(tmp_out):
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
            return {"status": "error", "err": (proc.stderr or proc.stdout or "")[-300:]}

        import joblib
        bundle = joblib.load(tmp_out)
        aucs = bundle.get("cv_aucs") or {}
        auc50 = _safe_float(aucs.get("rkt50"), 0.0)
        auc100 = _safe_float(aucs.get("rkt100"), 0.0)
        if auc50 < 0.68 or auc100 < 0.65:
            os.remove(tmp_out)
            print(f"⚠️ [AUTO-RETRAIN] Новая модель отклонена по качеству (AUC 50%={auc50:.3f}, 2x+={auc100:.3f}) — оставляем текущую.")
            return {"status": "rejected_quality", "cv_aucs": aucs}

        os.replace(tmp_out, model_path)
        import memecoin_v4_ml as _v4ml
        new_bundle = _v4ml.load_v4_bundle(path=model_path, force_reload=True)
        if analyzer is not None and new_bundle is not None:
            analyzer.v4_bundle = new_bundle

        state["last_retrain_ts"] = now
        state["last_retrain_n"] = n_avail
        state["last_retrain_aucs"] = aucs
        _save_state(state, state_path)
        print(f"🚀 [AUTO-RETRAIN] V4 3-ML обновлена и перезагружена в память! N={bundle.get('n_train')}, AUC 50%={auc50:.3f}, 2x+={auc100:.3f}")
        return {"status": "retrained", "n_train": bundle.get("n_train"), "cv_aucs": aucs}
    except Exception as e:
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except Exception:
                pass
        return {"status": "exception", "err": str(e)}


async def auto_calibrator_loop(analyzer: Any = None, tracker: Any = None) -> None:
    """Фоновый цикл самокалибровки под рынок Solana."""
    if not getattr(config, "AUTO_CALIBRATE_ENABLED", True):
        print("🧠 [AUTO-CAL] Авто-калибровка выключена (AUTO_CALIBRATE_ENABLED=False).")
        return

    load_saved_calibration_on_startup()
    await asyncio.sleep(90.0)  # Ждём первого обновления курса SOL и старта сканеров

    interval = max(300.0, float(getattr(config, "AUTO_CALIBRATE_INTERVAL_SEC", 1800)))
    while True:
        try:
            await asyncio.to_thread(run_calibration_cycle, analyzer, tracker)
        except Exception as e:
            print(f"⚠️ [AUTO-CAL] Ошибка цикла калибровки: {e}")

        try:
            rt = await asyncio.to_thread(maybe_retrain_v4_ml, analyzer)
            if rt.get("status") == "retrained":
                print(f"✅ [AUTO-CAL] Авто-дообучение завершено: {rt}")
        except Exception as e:
            print(f"⚠️ [AUTO-CAL] Ошибка проверки переобучения ML: {e}")

        await asyncio.sleep(interval)
