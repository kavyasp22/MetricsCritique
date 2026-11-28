import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("theme_metrics", HERE / "53_theme_metrics.py")
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)


def _panel(counts, effort=None):
    n = len(counts)
    days = [str(d.date()) for d in pd.date_range("2026-07-01", periods=n)]
    base = pd.DataFrame({"day": days, "platform": "twitter", "theme": "D01", "subtopic": None, "tier": "high"})
    rows = base.loc[base.index.repeat(np.asarray(counts, dtype=int))]
    expo = {"twitter": pd.Series(np.full(n, 1000.0) if effort is None else effort, index=days)}
    return M.build("theme", rows, expo, {"twitter": days})


def test_spike_is_flagged_and_flat_is_not():
    rng = np.random.default_rng(1)
    flat = rng.poisson(20, 60)
    spiked = flat.copy(); spiked[50] = 120
    assert not _panel(flat).alert_flag.any()
    p = _panel(spiked)
    assert bool(p.loc[p.day == "2026-08-20", "alert_flag"].iloc[0])


def test_collection_surge_is_not_a_theme_surge():
    rng = np.random.default_rng(2)
    eff = np.full(60, 1000.0); eff[50:] = 3000.0
    c = rng.poisson(20, 60).astype(float); c[50:] = rng.poisson(60, 10)      # the theme grows exactly with the platform's collection
    assert not _panel(c, eff).alert_flag.iloc[50:].any()


def test_below_support_is_null_not_zero():
    p = _panel(np.full(10, 1))
    assert p.surprise.isna().all() and p.momentum.isna().all() and not p.support_ok.any()
