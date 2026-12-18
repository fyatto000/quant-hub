from __future__ import annotations

import hashlib
import uuid
import os
import random
import sys
import threading
import time
from typing import Any

import numpy as np
import pandas as pd
import torch

from .trading_calendar import future_sessions
from .config import (
    KRONOS_DIR,
    KRONOS_MAX_CONTEXT,
    KRONOS_MODEL_ID,
    KRONOS_TOKENIZER_ID,
    LOCAL_MODEL_DIR,
    LOCAL_TOKENIZER_DIR,
)
from .market_data import fetch_daily_ohlcv

if str(KRONOS_DIR) not in sys.path:
    sys.path.insert(0, str(KRONOS_DIR))

from model import Kronos, KronosPredictor, KronosTokenizer  # noqa: E402


class KronosService:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._predictor: KronosPredictor | None = None
        self._device: str = "cuda:0" if torch.cuda.is_available() else "cpu"

    @property
    def is_loaded(self) -> bool:
        return self._predictor is not None

    @property
    def device(self) -> str:
        return self._device

    def release_idle(self) -> bool:
        """Release cached weights only between predictions and never wait for inference."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            self._predictor = None
            return True
        finally:
            self._lock.release()

    def _load_predictor(self) -> KronosPredictor:
        if self._predictor is not None:
            return self._predictor

        if LOCAL_TOKENIZER_DIR.exists() and LOCAL_MODEL_DIR.exists():
            tok = KronosTokenizer.from_pretrained(str(LOCAL_TOKENIZER_DIR))
            mdl = Kronos.from_pretrained(str(LOCAL_MODEL_DIR))
        else:
            tok = KronosTokenizer.from_pretrained(KRONOS_TOKENIZER_ID)
            mdl = Kronos.from_pretrained(KRONOS_MODEL_ID)

        self._predictor = KronosPredictor(
            model=mdl,
            tokenizer=tok,
            device=self._device,
            max_context=KRONOS_MAX_CONTEXT,
        )
        return self._predictor

    def forecast(
        self,
        symbol: str,
        pred_len: int = 5,
        lookback: int = 120,
        sample_count: int = 16,
        temperature: float = 1.0,
        top_p: float = 0.9,
        deterministic: bool = True,
    ) -> dict[str, Any]:
        pred_len = max(1, min(pred_len, 20))
        lookback = max(30, min(lookback, 400))
        sample_count = max(3, min(sample_count, 20))

        parsed, name, df = fetch_daily_ohlcv(symbol, lookback_days=max(lookback, 120))
        hist_slice = df.iloc[-lookback:].reset_index(drop=True)

        x_df = hist_slice[["open", "high", "low", "close", "volume", "amount"]].copy()
        x_timestamp = pd.Series(pd.to_datetime(hist_slice["date"]))
        last_date = pd.Timestamp(hist_slice["date"].iloc[-1])
        from .market_quality import require_uncontested
        require_uncontested(parsed.canonical_key, str(last_date.date()))
        future_dates = future_sessions(last_date, pred_len, verified=True)
        y_timestamp = pd.Series(future_dates)

        seed: int | None = None
        if deterministic:
            seed_key = (
                f"{parsed.canonical_key}|{last_date.strftime('%Y-%m-%d')}|"
                f"{lookback}|{sample_count}|{temperature}|{top_p}"
            )
            seed = int(hashlib.sha256(seed_key.encode("utf-8")).hexdigest()[:8], 16)

        with self._lock:
            predictor = self._load_predictor()
            if seed is not None:
                random.seed(seed)
                np.random.seed(seed)
                torch.manual_seed(seed)
                if torch.cuda.is_available():
                    torch.cuda.manual_seed_all(seed)
            pred_dfs = predictor.predict_batch(
                df_list=[x_df] * sample_count,
                x_timestamp_list=[x_timestamp] * sample_count,
                y_timestamp_list=[y_timestamp] * sample_count,
                pred_len=pred_len,
                T=temperature,
                top_p=top_p,
                sample_count=1,
                verbose=False,
            )

        last_close = float(hist_slice["close"].iloc[-1])
        prev_close = float(hist_slice["close"].iloc[-2]) if len(hist_slice) >= 2 else last_close
        today_change_pct = round((last_close / prev_close - 1.0) * 100.0, 2) if prev_close else 0.0
        close_paths = np.stack([pdf["close"].to_numpy(dtype=np.float64) for pdf in pred_dfs], axis=0)
        open_paths = np.stack([pdf["open"].to_numpy(dtype=np.float64) for pdf in pred_dfs], axis=0)
        high_paths = np.stack([pdf["high"].to_numpy(dtype=np.float64) for pdf in pred_dfs], axis=0)
        low_paths = np.stack([pdf["low"].to_numpy(dtype=np.float64) for pdf in pred_dfs], axis=0)
        vol_paths = np.stack([pdf["volume"].to_numpy(dtype=np.float64) for pdf in pred_dfs], axis=0)

        p10_close = np.percentile(close_paths, 10, axis=0)
        med_close = np.percentile(close_paths, 50, axis=0)
        p90_close = np.percentile(close_paths, 90, axis=0)
        med_open = np.percentile(open_paths, 50, axis=0)
        med_high = np.percentile(high_paths, 50, axis=0)
        med_low = np.percentile(low_paths, 50, axis=0)
        med_vol = np.percentile(vol_paths, 50, axis=0)

        final_closes = close_paths[:, -1]
        up_prob = float(np.mean(final_closes > last_close))
        med_final = float(med_close[-1])
        p10_final = float(p10_close[-1])
        p90_final = float(p90_close[-1])

        decimals = 3 if parsed.is_etf else 2
        pred_dates = [d.strftime("%Y-%m-%d") for d in future_dates]
        predicted_bars = []
        for i, dt in enumerate(pred_dates):
            o = float(med_open[i])
            c = float(med_close[i])
            h = max(float(med_high[i]), o, c)
            low_v = min(float(med_low[i]), o, c)
            predicted_bars.append(
                {
                    "date": dt,
                    "open": round(o, decimals),
                    "high": round(h, decimals),
                    "low": round(low_v, decimals),
                    "close": round(c, decimals),
                    "p10_close": round(float(p10_close[i]), decimals),
                    "p90_close": round(float(p90_close[i]), decimals),
                    "volume": round(max(0.0, float(med_vol[i])), 0),
                }
            )

        recent = hist_slice.iloc[-60:]
        recent_bars = [
            {
                "date": pd.Timestamp(r["date"]).strftime("%Y-%m-%d"),
                "open": round(float(r["open"]), decimals),
                "high": round(float(r["high"]), decimals),
                "low": round(float(r["low"]), decimals),
                "close": round(float(r["close"]), decimals),
                "volume": round(float(r["volume"]), 0),
            }
            for _, r in recent.iterrows()
        ]

        raw_exp_ret = round((med_final / last_close - 1.0) * 100.0, 2)
        calibration: dict[str, Any] | None = None
        try:
            from .evolution_hub import calibrate_kronos_prediction

            calibration = calibrate_kronos_prediction(
                symbol=parsed.canonical_key,
                horizon_days=pred_len,
                base_date=last_date.strftime("%Y-%m-%d"),
                raw_expected_return_pct=raw_exp_ret,
                raw_up_probability=round(up_prob, 4),
            )
        except Exception:
            calibration = None

        return {
            "symbol": parsed.code,
            "canonical_key": parsed.canonical_key,
            "name": name,
            "is_etf": parsed.is_etf,
            "model": KRONOS_MODEL_ID,
            "device": self._device,
            "gpu_name": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU",
            "last_date": last_date.strftime("%Y-%m-%d"),
            "fallback_bar": bool(df.attrs.get("fallback_bar")),
            "last_close": round(last_close, decimals),
            "prev_close": round(prev_close, decimals),
            "today_change_pct": today_change_pct,
            "pred_len": pred_len,
            "sample_count": sample_count,
            "up_probability": round(up_prob, 4),
            "expected_return_pct": raw_exp_ret,
            "p10_return_pct": round((p10_final / last_close - 1.0) * 100.0, 2),
            "p90_return_pct": round((p90_final / last_close - 1.0) * 100.0, 2),
            "calibration": calibration,
            "predicted_bars": predicted_bars,
            "band": {
                "dates": pred_dates,
                "p10_close": [round(float(x), decimals) for x in p10_close],
                "median_close": [round(float(x), decimals) for x in med_close],
                "p90_close": [round(float(x), decimals) for x in p90_close],
            },
            "deterministic": deterministic,
            "seed": seed,
            "recent_bars": recent_bars,
        }

    def forecast_multi_horizon(
        self,
        symbol: str,
        horizons: list[int] | None = None,
        lookback: int = 120,
        sample_count: int = 12,
        temperature: float = 1.0,
        top_p: float = 0.9,
        deterministic: bool = True,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Run a single GPU pass up to max(horizons) and slice exact metrics per horizon."""
        clean_horizons = sorted({max(1, min(int(h), 20)) for h in (horizons or [1, 2, 3, 5])})
        if not clean_horizons:
            clean_horizons = [1, 2, 3, 5]
        max_h = max(clean_horizons)
        lookback = max(30, min(lookback, 400))
        sample_count = max(3, min(sample_count, 20))

        parsed, name, df = fetch_daily_ohlcv(symbol, lookback_days=max(lookback, 120), force_refresh=force_refresh)
        hist_slice = df.iloc[-lookback:].reset_index(drop=True)

        x_df = hist_slice[["open", "high", "low", "close", "volume", "amount"]].copy()
        x_timestamp = pd.Series(pd.to_datetime(hist_slice["date"]))
        last_date = pd.Timestamp(hist_slice["date"].iloc[-1])
        from .market_quality import require_uncontested
        require_uncontested(parsed.canonical_key, str(last_date.date()))
        future_dates = future_sessions(last_date, max_h, verified=True)
        y_timestamp = pd.Series(future_dates)

        seed: int | None = None
        if deterministic:
            seed_key = (
                f"{parsed.canonical_key}|{last_date.strftime('%Y-%m-%d')}|"
                f"{lookback}|{sample_count}|{temperature}|{top_p}"
            )
            seed = int(hashlib.sha256(seed_key.encode("utf-8")).hexdigest()[:8], 16)

        with self._lock:
            predictor = self._load_predictor()
            if seed is not None:
                random.seed(seed)
                np.random.seed(seed)
                torch.manual_seed(seed)
                if torch.cuda.is_available():
                    torch.cuda.manual_seed_all(seed)
            pred_dfs = predictor.predict_batch(
                df_list=[x_df] * sample_count,
                x_timestamp_list=[x_timestamp] * sample_count,
                y_timestamp_list=[y_timestamp] * sample_count,
                pred_len=max_h,
                T=temperature,
                top_p=top_p,
                sample_count=1,
                verbose=False,
            )

        last_close = float(hist_slice["close"].iloc[-1])
        close_paths = np.stack([pdf["close"].to_numpy(dtype=np.float64) for pdf in pred_dfs], axis=0)
        p10_close = np.percentile(close_paths, 10, axis=0)
        med_close = np.percentile(close_paths, 50, axis=0)
        p90_close = np.percentile(close_paths, 90, axis=0)
        decimals = 3 if parsed.is_etf else 2

        horizon_results: list[dict[str, Any]] = []
        for h in clean_horizons:
            idx = h - 1
            h_closes = close_paths[:, idx]
            up_prob = float(np.mean(h_closes > last_close))
            med_ret = round((float(med_close[idx]) / last_close - 1.0) * 100.0, 2)
            p10_ret = round((float(p10_close[idx]) / last_close - 1.0) * 100.0, 2)
            p90_ret = round((float(p90_close[idx]) / last_close - 1.0) * 100.0, 2)
            sup = round(float(np.min(p10_close[:h])), decimals)
            res_p = round(float(np.max(p90_close[:h])), decimals)
            target_dt = future_dates[idx].strftime("%Y-%m-%d")

            direction = "neutral"
            if up_prob >= 0.55 and med_ret >= 0.0:
                direction = "bullish"
            elif up_prob <= 0.45 and med_ret <= 0.0:
                direction = "bearish"

            confidence = (
                "high"
                if (up_prob >= 0.70 or up_prob <= 0.30)
                else ("medium" if (up_prob >= 0.58 or up_prob <= 0.42) else "low")
            )
            rationale = (
                f"Kronos-base GPU 批量预测 ({sample_count}条采样 · {h}日周期): "
                f"上涨概率 {up_prob * 100:.1f}%, 中位预期 {med_ret:+.2f}%, P10~P90 {p10_ret:+.2f}%~{p90_ret:+.2f}%。"
            )
            h_cal: dict[str, Any] | None = None
            try:
                from .evolution_hub import calibrate_kronos_prediction

                h_cal = calibrate_kronos_prediction(
                    symbol=parsed.canonical_key,
                    horizon_days=h,
                    base_date=last_date.strftime("%Y-%m-%d"),
                    raw_expected_return_pct=med_ret,
                    raw_up_probability=round(up_prob, 4),
                )
            except Exception:
                h_cal = None
            horizon_results.append(
                {
                    "horizon_days": h,
                    "target_date": target_dt,
                    "direction": direction,
                    "confidence": confidence,
                    "up_probability": round(up_prob, 4),
                    "expected_return_pct": med_ret,
                    "p10_return_pct": p10_ret,
                    "p90_return_pct": p90_ret,
                    "support_price": sup,
                    "resistance_price": res_p,
                    "rationale": rationale,
                    "calibration": h_cal,
                }
            )

        return {
            "symbol": parsed.code,
            "canonical_key": parsed.canonical_key,
            "name": name,
            "is_etf": parsed.is_etf,
            "base_date": last_date.strftime("%Y-%m-%d"),
            "base_close": round(last_close, decimals),
            "sample_count": sample_count,
            "horizons": horizon_results,
            "fallback_bar": bool(df.attrs.get("fallback_bar")),
        }

    def resilient_forecast(self, symbol, *, horizons, sample_count, force_refresh):
        """Retry a CUDA allocation failure once before writing any forecast."""
        try:
            return self.forecast_multi_horizon(symbol, horizons=horizons, sample_count=sample_count,
                                               force_refresh=force_refresh)
        except torch.cuda.OutOfMemoryError:
            if sample_count <= 3:
                raise
        # Leave the exception block first so its traceback can release device tensors.
        from .research_session import present
        if not present() or not self.release_idle():
            raise RuntimeError("显存不足，已暂停本次预测")
        torch.cuda.empty_cache()
        return self.forecast_multi_horizon(symbol, horizons=horizons, sample_count=max(3,sample_count//2),
                                           force_refresh=force_refresh)

    def batch_forecast_watchlist(
        self,
        horizons: list[int] | None = None,
        auto_lock: bool = True,
        overwrite: bool = False,
        sample_count: int = 12,
        symbols: list[str] | None = None,
        required_base_date: str | None = None,
    ) -> dict[str, Any]:
        """Batch-forecast all watchlist (or specified) symbols across multiple horizons and optionally auto-lock."""
        from .review_db import DuplicatePredictionError, list_watchlist, record_prediction

        t0 = time.perf_counter()
        clean_horizons = sorted({max(1, min(int(h), 20)) for h in (horizons or [1, 2, 3, 5])})
        if not clean_horizons:
            clean_horizons = [1, 2, 3, 5]

        targets: list[tuple[str, str | None]] = []
        if symbols:
            for s in symbols:
                st = str(s).strip()
                if st:
                    targets.append((st, None))
        else:
            for w in list_watchlist():
                targets.append((w["canonical_key"], w.get("name")))

        items: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        locked_count = 0
        overwritten_count = 0
        skipped_dup = 0

        for sym, w_name in targets:
            try:
                res = self.resilient_forecast(
                    sym,
                    horizons=clean_horizons,
                    sample_count=sample_count,
                    force_refresh=bool(overwrite or (auto_lock and 2 in clean_horizons)),
                )
                disp_name = res["name"]
                if (not disp_name or disp_name == res["symbol"]) and w_name:
                    disp_name = w_name
                    res["name"] = disp_name

                horizon_statuses: list[dict[str, Any]] = []
                if auto_lock and res["fallback_bar"]:
                    raise ValueError("仅取得回退行情，跳过锁定预测")
                if required_base_date and res["base_date"] != required_base_date:
                    raise ValueError(f"行情日期 {res['base_date']} 未对齐 {required_base_date}，禁止入库")
                batch_key = uuid.uuid4().hex
                for h_item in res["horizons"]:
                    rec_status = "preview"
                    rec_id = None
                    if auto_lock:
                        payload = {
                            "symbol": res["canonical_key"],
                            "name": disp_name,
                            "base_date": res["base_date"],
                            "base_close": res["base_close"],
                            "horizon_days": h_item["horizon_days"],
                            "target_date": h_item["target_date"],
                            "direction": h_item["direction"],
                            "expected_return_pct": h_item["expected_return_pct"],
                            "up_probability": h_item["up_probability"],
                            "support_price": h_item["support_price"],
                            "resistance_price": h_item["resistance_price"],
                            "confidence": h_item["confidence"],
                            "source_engine": "Kronos-GPU",
                            "global_context": {
                                "schema": "kronos-lock-v1", "model": KRONOS_MODEL_ID,
                                "samples": res["sample_count"], "p10": h_item.get("p10_return_pct"),
                                "p90": h_item.get("p90_return_pct"), "calibration": h_item.get("calibration"),
                            },
                            "rationale": h_item["rationale"],
                            "overwrite": overwrite,
                        }
                        try:
                            saved = record_prediction(payload, batch_key=batch_key)
                            rec_id = saved.get("id")
                            if saved.get("overwritten"):
                                overwritten_count += 1
                                rec_status = "overwritten"
                            else:
                                locked_count += 1
                                rec_status = "locked"
                        except DuplicatePredictionError:
                            skipped_dup += 1
                            rec_status = "skipped_duplicate"
                    horizon_statuses.append({**h_item, "lock_status": rec_status, "record_id": rec_id})

                items.append(
                    {
                        "canonical_key": res["canonical_key"],
                        "name": disp_name,
                        "base_date": res["base_date"],
                        "base_close": res["base_close"],
                        "horizons": horizon_statuses,
                    }
                )
            except Exception as exc:
                errors.append({"symbol": sym, "error": str(exc)})

        elapsed_s = round(time.perf_counter() - t0, 2)
        return {
            "ok": True,
            "elapsed_s": elapsed_s,
            "total_symbols": len(targets),
            "horizons": clean_horizons,
            "forecasted_count": len(items),
            "locked_count": locked_count,
            "overwritten_count": overwritten_count,
            "skipped_duplicate_count": skipped_dup,
            "error_count": len(errors),
            "items": items,
            "errors": errors,
        }


kronos_service = KronosService()
