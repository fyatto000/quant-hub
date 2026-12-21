"""Offline checks for deferred loading, device isolation and batched factor calculations."""
import subprocess
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd
from scipy.stats import rankdata

from backend.kronos_service import KronosService
from backend.kronos_worker import InferenceOOM
from backend.validation_gate import compute_fast_rank_ic


class ResourceTests(unittest.TestCase):
    def test_import_does_not_preload_compute_libraries(self):
        subprocess.run([sys.executable, "-c",
                        "import sys, backend.app; "
                        "heavy = {'torch','model','akshare','yfinance','lightgbm','scipy.stats'}; "
                        "assert not heavy.intersection(sys.modules), heavy.intersection(sys.modules)"],
                       check=True, timeout=60)

    def test_probe_and_idle_release(self):
        service = KronosService()
        with patch("backend.kronos_service.PredictorProcess") as constructor:
            worker = constructor.return_value
            worker.info = ("cpu", None)
            self.assertEqual(service.device_info(), ("cpu", None))
            self.assertEqual(service.device, "cpu")
            self.assertFalse(service.is_loaded)
            worker.close.assert_called_once()
            self.assertEqual(constructor.call_count, 1)
            worker.predict_batch.return_value = ["result"]
            with patch("backend.kronos_service.time.monotonic", return_value=5000):
                self.assertEqual(service._predict(5), ["result"])
                service._predict(6)
                self.assertFalse(service.release_idle(600))
            self.assertEqual(constructor.call_count, 2)
            with patch("backend.kronos_service.time.monotonic", return_value=5600):
                self.assertTrue(service.release_idle(600))
                self.assertFalse(service.is_loaded)
            self.assertEqual(worker.close.call_count, 2)

    def test_pressure_releases_only_idle_workers_and_rechecks_actual_headroom(self):
        from backend import research_session as rs
        service = KronosService()
        with patch("backend.kronos_service.kronos_service", service), \
             patch("backend.kronos_service.PredictorProcess") as constructor:
            worker = service._predictor = constructor.return_value
            with service._lock, patch.object(rs, "available_mb", return_value=420):
                with self.assertRaises(rs.MemoryPressure):
                    rs.check_memory("screen", intraday=True)
                self.assertFalse(rs.release_predictor_if_needed(service, batch_finished=True))
            worker.close.assert_not_called()
            with patch.object(rs, "available_mb", side_effect=[420, 1550]):
                rs.check_memory("screen", intraday=True)
            worker.close.assert_called_once()
            self.assertFalse(service.is_loaded)
            service._predictor = worker
            with patch.object(rs, "available_mb", side_effect=[470, 500]):
                with self.assertRaisesRegex(rs.MemoryPressure, "500 MB"):
                    rs.check_memory("kronos", intraday=True)
            self.assertFalse(service.is_loaded)

    def test_batch_cleanup_responds_to_memory_without_always_cold_starting(self):
        from backend import research_session as rs
        service = KronosService()
        with patch("backend.kronos_service.PredictorProcess") as constructor, \
             patch.object(rs, "available_mb", side_effect=[5000, 490]):
            service._predictor = constructor.return_value
            self.assertFalse(rs.release_predictor_if_needed(service, batch_finished=True))
            self.assertTrue(service.is_loaded)
            self.assertTrue(rs.release_predictor_if_needed(service, batch_finished=True))
            self.assertFalse(service.is_loaded)

    def test_dead_worker_without_pipe_eof_cannot_hang_forecasts(self):
        from backend.kronos_worker import PredictorProcess
        from unittest.mock import Mock
        worker = object.__new__(PredictorProcess)
        worker.process = Mock()
        worker.pipe = Mock()
        with patch("backend.kronos_worker.wait", return_value=[worker.process.sentinel]):
            worker.pipe.poll.return_value = False
            with self.assertRaisesRegex(RuntimeError, "预测进程已退出"):
                worker._receive()
            worker.pipe.recv.assert_not_called()
            worker.pipe.poll.return_value = True
            worker.pipe.recv.return_value = ("oom", "OOM")
            with self.assertRaises(InferenceOOM):
                worker._receive()

    def test_out_of_memory_discards_worker_before_retry(self):
        service = KronosService()
        with patch("backend.kronos_service.PredictorProcess") as constructor:
            worker = constructor.return_value
            worker.predict_batch.side_effect = InferenceOOM("test")
            with self.assertRaises(InferenceOOM):
                service._predict(2)
            worker.close.assert_called_once()
            self.assertFalse(service.is_loaded)

    def test_batched_rank_matches_per_date_with_ties_and_missing_values(self):
        rng = np.random.default_rng(55)
        x, y = rng.integers(-4, 5, size=(2, 520, 25)).astype(float)
        x[::3, :8] = np.nan
        y[::4, 1:4] = np.inf
        x[0] = 1
        x[256] = np.nan
        y[257, 4:] = np.nan
        ix = pd.date_range("2023-01-01", periods=len(x))
        expected = {}
        for d, a, b in zip(ix, x, y):
            mask = np.isfinite(a) & np.isfinite(b)
            if mask.sum() < 5 or min(np.std(a[mask]), np.std(b[mask])) < 1e-12:
                continue
            left, right = rankdata(a[mask]), rankdata(b[mask])
            left -= left.mean()
            right -= right.mean()
            expected[d] = (left @ right) / np.sqrt((left @ left) * (right @ right))
        result = compute_fast_rank_ic(pd.DataFrame(x,index=ix), pd.DataFrame(y,index=ix))
        pd.testing.assert_series_equal(result, pd.Series(expected), check_exact=True)
