#!/usr/bin/env python3
"""
train_memecoin_v4_3ml.py — Чистое обучение 3-модельного ансамбля V4 для Solana-мемкоинов.
ТОЛЬКО однородные реальные сканы из all_scanned_tokens (shadow_trades.db и/или CSV-экспорт из Supabase).
НОЛЬ синтетики archetype_*, НОЛЬ несовместимых sql_trades.

Пример запуска:
    python3 train_memecoin_v4_3ml.py
    python3 train_memecoin_v4_3ml.py --db shadow_trades.db --csv supabase_all_scanned.csv --out memecoin_v4_3ml.joblib
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import time
import warnings
from typing import Any, Dict, List, Tuple

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import ExtraTreesClassifier, HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import StratifiedKFold
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import RobustScaler
import xgboost as xgb

from memecoin_v4_ml import STAGE1_FEATS, extract_feature_dict

warnings.filterwarnings("ignore")


def _f(v: Any, default: float = 0.0) -> float:
    try:
        x = float(v)
        return default if (math.isnan(x) or math.isinf(x)) else x
    except Exception:
        return default


def _parse_rows(rows: List[Tuple[Any, ...]]) -> List[Dict[str, Any]]:
    recs = []
    for mint, sym, peak_raw, cur_raw, out_raw, feat_raw, ts_raw in rows:
        try:
            fd = json.loads(feat_raw) if isinstance(feat_raw, str) else (feat_raw or {})
            if not isinstance(fd, dict) or not fd:
                continue
        except Exception:
            continue
        peak = _f(peak_raw, 0.0)
        cur = _f(cur_raw, 0.0)
        out_s = str(out_raw or "")
        is_rug = int(cur <= -80.0 or ("Rug" in out_s) or ("раг" in out_s.lower()))
        feat_dict = extract_feature_dict(fd)
        rec = {
            "mint": str(mint or ""),
            "symbol": str(sym or ""),
            "scanned_at": str(ts_raw or ""),
            "peak_pnl": peak,
            "cur_pnl": cur,
            "y_rkt50": int(peak >= 50.0),
            "y_rkt100": int(peak >= 100.0),
            "y_rug": is_rug,
            **feat_dict,
        }
        recs.append(rec)
    return recs


def load_from_sqlite(db_path: str) -> pd.DataFrame:
    if not db_path or not os.path.exists(db_path):
        print(f"⚠️ SQLite не найден: {db_path}")
        return pd.DataFrame()
    con = sqlite3.connect(db_path)
    rows = con.execute("""
        SELECT mint, symbol, hypothetical_pnl, current_pnl, outcome, features, scanned_at
        FROM all_scanned_tokens
        WHERE outcome != 'PENDING' AND features IS NOT NULL AND length(features) > 10
        ORDER BY scanned_at ASC
    """).fetchall()
    con.close()
    recs = _parse_rows(rows)
    print(f"📦 Загружено из {db_path}: {len(recs)} реальных завершённых сканов")
    return pd.DataFrame(recs)


def load_from_csv(csv_path: str) -> pd.DataFrame:
    if not csv_path or not os.path.exists(csv_path):
        return pd.DataFrame()
    raw = pd.read_csv(csv_path)
    if "outcome" in raw.columns:
        raw = raw[raw["outcome"].astype(str) != "PENDING"]
    raw = raw[raw["features"].notna()]
    rows = [
        (
            r.get("mint", ""), r.get("symbol", ""),
            r.get("hypothetical_pnl", 0.0), r.get("current_pnl", 0.0),
            r.get("outcome", ""), r.get("features", "{}"), r.get("scanned_at", ""),
        )
        for r in raw.to_dict("records")
    ]
    recs = _parse_rows(rows)
    print(f"📦 Загружено из {csv_path}: {len(recs)} реальных завершённых сканов")
    return pd.DataFrame(recs)


def _make_ens(seed: int) -> Dict[str, Any]:
    return {
        "xgb": xgb.XGBClassifier(
            max_depth=2, n_estimators=130, learning_rate=0.04,
            subsample=0.80, colsample_bytree=0.70, min_child_weight=12,
            reg_lambda=15.0, eval_metric="logloss", random_state=seed, n_jobs=-1,
        ),
        "hgb": HistGradientBoostingClassifier(
            max_depth=2, max_iter=100, learning_rate=0.04,
            min_samples_leaf=20, l2_regularization=10.0, random_state=seed,
        ),
        "et": ExtraTreesClassifier(
            n_estimators=200, max_depth=4, min_samples_leaf=15,
            random_state=seed, n_jobs=-1,
        ),
        "lr": Pipeline([
            ("sc", RobustScaler()),
            ("lr", LogisticRegression(C=0.10, max_iter=500)),
        ]),
    }


def _fit_pred_target(X_tr: np.ndarray, y_tr: np.ndarray, X_te: np.ndarray, seed: int) -> Tuple[np.ndarray, np.ndarray, Dict[str, Any]]:
    ens = _make_ens(seed)
    tr_l, te_l = [], []
    for m in ens.values():
        m.fit(X_tr, y_tr)
        tr_l.append(m.predict_proba(X_tr)[:, 1])
        te_l.append(m.predict_proba(X_te)[:, 1])
    return np.mean(tr_l, axis=0), np.mean(te_l, axis=0), ens


def _combo_to_prob100(combo_z: np.ndarray) -> np.ndarray:
    clamped = np.clip(0.85 * combo_z, -10.0, 10.0)
    return 100.0 / (1.0 + np.exp(-clamped))


def main():
    ap = argparse.ArgumentParser(description="Train V4 3-Model Solana Memecoin ML Ensemble")
    ap.add_argument("--db", default="shadow_trades.db", help="Path to SQLite shadow_trades.db")
    ap.add_argument("--csv", default="", help="Optional path to Supabase all_scanned_tokens CSV export")
    ap.add_argument("--out", default="memecoin_v4_3ml.joblib", help="Output joblib bundle path")
    args = ap.parse_args()

    frames = []
    d_db = load_from_sqlite(args.db)
    if not d_db.empty:
        frames.append(d_db)
    if args.csv:
        d_csv = load_from_csv(args.csv)
        if not d_csv.empty:
            frames.append(d_csv)

    if not frames:
        raise SystemExit("❌ Нет данных для обучения! Укажите валидный --db или --csv.")

    df = pd.concat(frames, ignore_index=True)
    if "mint" in df.columns:
        before = len(df)
        df = df.drop_duplicates(subset=["mint"], keep="last").reset_index(drop=True)
        if len(df) < before:
            print(f"🧹 Удалено дубликатов mint: {before - len(df)}")

    df = df.sort_values("scanned_at").reset_index(drop=True)
    print(
        f"\n✅ ИТОГО ЧИСТЫХ СКАНОВ: {len(df)} | "
        f"Rocket>=50%: {df['y_rkt50'].sum()} ({df['y_rkt50'].mean()*100:.1f}%) | "
        f"Moonshot>=2x+: {df['y_rkt100'].sum()} ({df['y_rkt100'].mean()*100:.1f}%) | "
        f"Rugs: {df['y_rug'].sum()} ({df['y_rug'].mean()*100:.1f}%)"
    )

    if len(df) < 100 or df["y_rkt100"].sum() < 10 or df["y_rug"].sum() < 10:
        raise SystemExit("❌ Недостаточно данных для надёжного обучения 3 моделей.")

    for c in STAGE1_FEATS:
        df[c] = df[c].replace([np.inf, -np.inf], np.nan)

    # 1) 5-Fold Stratified OOF CV для честной оценки и калибровки порогов
    X_raw = df[STAGE1_FEATS]
    y50 = df["y_rkt50"].values
    y100 = df["y_rkt100"].values
    yrug = df["y_rug"].values
    strat = y100 * 2 + yrug
    skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)

    oof_p50 = np.zeros(len(df))
    oof_p100 = np.zeros(len(df))
    oof_prug = np.zeros(len(df))
    oof_z = np.zeros(len(df))

    for tr_i, va_i in skf.split(X_raw, strat):
        med_f = X_raw.iloc[tr_i].median().fillna(0.0)
        Xtr = X_raw.iloc[tr_i].fillna(med_f).values.astype(np.float32)
        Xva = X_raw.iloc[va_i].fillna(med_f).values.astype(np.float32)

        t50, v50, _ = _fit_pred_target(Xtr, y50[tr_i], Xva, 42)
        t100, v100, _ = _fit_pred_target(Xtr, y100[tr_i], Xva, 43)
        trug, vrug, _ = _fit_pred_target(Xtr, yrug[tr_i], Xva, 44)

        st = {
            "p50": (float(t50.mean()), max(float(t50.std()), 1e-6)),
            "p100": (float(t100.mean()), max(float(t100.std()), 1e-6)),
            "prug": (float(trug.mean()), max(float(trug.std()), 1e-6)),
        }
        oof_p50[va_i] = v50
        oof_p100[va_i] = v100
        oof_prug[va_i] = vrug
        oof_z[va_i] = (
            1.0 * (v50 - st["p50"][0]) / st["p50"][1]
            + 1.2 * (v100 - st["p100"][0]) / st["p100"][1]
            - 0.8 * (vrug - st["prug"][0]) / st["prug"][1]
        )

    oof_score = _combo_to_prob100(oof_z)
    aucs = {
        "rkt50": round(float(roc_auc_score(y50, oof_p50)), 4),
        "rkt100": round(float(roc_auc_score(y100, oof_p100)), 4),
        "rug": round(float(roc_auc_score(yrug, oof_prug)), 4),
    }
    print(f"\n📊 5-Fold Stratified OOF CV AUCs (N={len(df)}):")
    print(f"   Rocket >=+50% : {aucs['rkt50']:.4f}")
    print(f"   Moonshot 2x+  : {aucs['rkt100']:.4f}")
    print(f"   Anti-Rug      : {aucs['rug']:.4f}")

    # Калиброванные квантили итоговой шкалы 0..100
    print("\n🎯 Калиброванные пороги OOF score (0..100) и реальный лифт:")
    qs = {}
    for q in (0.75, 0.80, 0.85, 0.90, 0.95):
        thr = float(np.quantile(oof_score, q))
        m = oof_score >= thr
        qs[f"q{int(q*100)}"] = round(thr, 2)
        print(
            f"   q{int(q*100)} (thr={thr:5.1f}): N={m.sum():4d} | "
            f">=50%: {y50[m].mean()*100:5.1f}% | 2x+: {y100[m].mean()*100:5.1f}% | "
            f"Rug: {yrug[m].mean()*100:4.1f}% | p_rug_med={np.median(oof_prug[m]):.3f}"
        )
    rug_qs = {f"q{int(q*100)}": round(float(np.quantile(oof_prug, q)), 3) for q in (0.75, 0.85, 0.90, 0.95)}
    print(f"   p_rug quantiles: {rug_qs}")

    # 2) Финальное обучение на ВСЕХ чистых реальных сканах
    med_all = X_raw.median().fillna(0.0)
    X_all = X_raw.fillna(med_all).values.astype(np.float32)

    p50_all, _, ens50 = _fit_pred_target(X_all, y50, X_all, 42)
    p100_all, _, ens100 = _fit_pred_target(X_all, y100, X_all, 43)
    prug_all, _, ensrug = _fit_pred_target(X_all, yrug, X_all, 44)

    z_stats = {
        "p50": [float(p50_all.mean()), max(float(p50_all.std()), 1e-6)],
        "p100": [float(p100_all.mean()), max(float(p100_all.std()), 1e-6)],
        "prug": [float(prug_all.mean()), max(float(prug_all.std()), 1e-6)],
    }

    bundle = {
        "version": "memecoin_v4_3ml_zero_synthetic",
        "trained_at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        "n_train": int(len(df)),
        "feature_cols": STAGE1_FEATS,
        "medians": {k: float(v) for k, v in med_all.to_dict().items()},
        "z_stats": z_stats,
        "models": {"p50": ens50, "p100": ens100, "prug": ensrug},
        "cv_aucs": aucs,
        "oof_score_quantiles": qs,
        "oof_rug_quantiles": rug_qs,
    }
    joblib.dump(bundle, args.out)
    size_kb = os.path.getsize(args.out) / 1024.0
    print(f"\n💾 Модель сохранена: {args.out} ({size_kb:.1f} KB)")


if __name__ == "__main__":
    main()
