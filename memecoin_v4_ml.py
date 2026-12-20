"""
memecoin_v4_ml.py — Инференс 3-модельного ансамбля V4 для Solana-мемкоинов (0 синтетики).
Три специализированных ансамбля (XGBoost + HistGradientBoosting + ExtraTrees + LogReg):
  1) p50   — вероятность ракеты >= +50% ATH
  2) p100  — вероятность муншота >= +100% (2x–30x+)
  3) prug  — вероятность LP Rug / -80%+ дампа

Fail-open: если файл модели memecoin_v4_3ml.joblib отсутствует или повреждён,
score_v4_3ml() возвращает None, и analyzer.py использует резервную модель.
"""
from __future__ import annotations

import math
import os
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

RAW_STAGE1_KEYS: List[str] = [
    "m5_pct", "m1_pct", "h1_pct", "m1_to_m5",
    "buys_m5", "sells_m5", "buy_ratio_m5", "net_buyers_m5",
    "volume_m5", "vol_to_liq", "avg_tx_usd",
    "liquidity", "fdv", "fdv_to_liq",
    "age_min", "is_pump",
]

DERIVED_KEYS: List[str] = [
    "log_vol_m5", "log_liq", "log_fdv", "tot_txns_m5", "log_txns_m5",
    "txns_per_min", "vol_per_min", "buys_sells_ratio", "m5_per_age",
    "h1_minus_m5", "liq_sweetspot", "vol_to_fdv",
]

STAGE1_FEATS: List[str] = RAW_STAGE1_KEYS + DERIVED_KEYS

DEFAULT_BUNDLE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "memecoin_v4_3ml.joblib")
_GLOBAL_V4_BUNDLE: Optional[Dict[str, Any]] = None
_LOAD_ATTEMPTED = False


def _f(v: Any, default: float = 0.0) -> float:
    try:
        x = float(v)
        return default if (math.isnan(x) or math.isinf(x)) else x
    except Exception:
        return default


def extract_feature_dict(raw_feats: Dict[str, Any]) -> Dict[str, float]:
    """Строит словарь из 28 чистых Stage-1 признаков (без заглушек top1/top10/dev/socials)."""
    d: Dict[str, float] = {k: _f(raw_feats.get(k, 0.0), 0.0) for k in RAW_STAGE1_KEYS}
    vm5 = max(d["volume_m5"], 0.0)
    liq = max(d["liquidity"], 0.0)
    fdv = max(d["fdv"], 0.0)
    b5 = max(d["buys_m5"], 0.0)
    s5 = max(d["sells_m5"], 0.0)
    age = max(d["age_min"], 0.5)
    tot_tx = b5 + s5

    d["log_vol_m5"] = math.log1p(vm5)
    d["log_liq"] = math.log1p(liq)
    d["log_fdv"] = math.log1p(fdv)
    d["tot_txns_m5"] = tot_tx
    d["log_txns_m5"] = math.log1p(tot_tx)
    d["txns_per_min"] = tot_tx / age
    d["vol_per_min"] = vm5 / age
    d["buys_sells_ratio"] = b5 / (s5 + 1.0)
    d["m5_per_age"] = d["m5_pct"] / age
    d["h1_minus_m5"] = d["h1_pct"] - d["m5_pct"]
    d["liq_sweetspot"] = 1.0 if (5000.0 <= liq <= 35000.0) else 0.0
    d["vol_to_fdv"] = vm5 / max(fdv, 1.0)
    return d


def extract_v4_vector(rkt_features: Dict[str, Any], medians: Optional[Dict[str, float]] = None, feat_cols: Optional[List[str]] = None) -> np.ndarray:
    """Возвращает 2D numpy float32 массив (1, n_features) для инференса."""
    cols = feat_cols or STAGE1_FEATS
    med = medians or {}
    fd = extract_feature_dict(rkt_features or {})
    vals = []
    for c in cols:
        v = fd.get(c, np.nan)
        if v is None or math.isnan(v) or math.isinf(v):
            v = float(med.get(c, 0.0))
        vals.append(float(v))
    return np.array([vals], dtype=np.float32)


def load_v4_bundle(path: Optional[str] = None, force_reload: bool = False) -> Optional[Dict[str, Any]]:
    """Кэшированный синглтон загрузки memecoin_v4_3ml.joblib (fail-open -> None)."""
    global _GLOBAL_V4_BUNDLE, _LOAD_ATTEMPTED
    if _GLOBAL_V4_BUNDLE is not None and not force_reload:
        return _GLOBAL_V4_BUNDLE
    if _LOAD_ATTEMPTED and not force_reload:
        return _GLOBAL_V4_BUNDLE
    _LOAD_ATTEMPTED = True
    target = path or DEFAULT_BUNDLE_PATH
    if not os.path.exists(target):
        return None
    try:
        import joblib
        bundle = joblib.load(target)
        if isinstance(bundle, dict) and "models" in bundle and "z_stats" in bundle:
            _GLOBAL_V4_BUNDLE = bundle
            return _GLOBAL_V4_BUNDLE
    except Exception as e:
        print(f"⚠️ [V4-3ML] Не удалось загрузить {target}: {e}")
    return None


def _predict_ens_prob(ens: Dict[str, Any], X: np.ndarray) -> float:
    probs = [float(m.predict_proba(X)[0][1]) for m in ens.values()]
    return float(sum(probs) / max(len(probs), 1))


def score_v4_3ml(
    rkt_features: Dict[str, Any],
    max_rug_prob: float = 0.35,
    bundle_path: Optional[str] = None,
) -> Optional[Tuple[float, Dict[str, float]]]:
    """
    Оценивает токен 3-модельным ансамблем V4.
    Возвращает (prob_100, meta_dict) или None (fail-open).
    """
    bundle = load_v4_bundle(bundle_path)
    if bundle is None or not rkt_features:
        return None
    try:
        cols = bundle.get("feature_cols") or STAGE1_FEATS
        med = bundle.get("medians") or {}
        z_stats = bundle["z_stats"]
        models = bundle["models"]

        X = extract_v4_vector(rkt_features, medians=med, feat_cols=cols)
        p50 = _predict_ens_prob(models["p50"], X)
        p100 = _predict_ens_prob(models["p100"], X)
        prug = _predict_ens_prob(models["prug"], X)

        def _z(val: float, key: str) -> float:
            mu, sd = z_stats[key]
            return (val - float(mu)) / max(float(sd), 1e-6)

        combo_z = 1.0 * _z(p50, "p50") + 1.2 * _z(p100, "p100") - 0.8 * _z(prug, "prug")
        # Плавная сигмоида -> шкала 0..100
        clamped_z = max(-10.0, min(10.0, 0.85 * combo_z))
        prob_100 = 100.0 / (1.0 + math.exp(-clamped_z))

        # Жёсткий Anti-Rug штраф: отрезаем токены с высокой вероятностью рага
        rug_veto = False
        if prug > max_rug_prob:
            prob_100 = min(prob_100, 25.0)
            rug_veto = True

        meta = {
            "v4_p50": round(p50, 4),
            "v4_p100": round(p100, 4),
            "v4_prug": round(prug, 4),
            "v4_combo_z": round(combo_z, 4),
            "v4_rug_veto": 1.0 if rug_veto else 0.0,
        }
        return round(prob_100, 2), meta
    except Exception as e:
        print(f"⚠️ [V4-3ML] Ошибка скоринга: {e}")
        return None
