import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("theme_tone", HERE / "54_theme_tone.py")
T = importlib.util.module_from_spec(spec)
spec.loader.exec_module(T)


def _frame(vals, theme="D01"):
    days = [str(d.date()) for d in pd.date_range("2026-07-01", periods=len(vals))]
    f = pd.DataFrame({"day": days, "platform": "twitter", "theme": theme, "subtopic": None, "tone_v": vals})
    f["tone_pos"] = np.where(f.tone_v.notna(), (f.tone_v > 0.15).astype(float), np.nan)
    f["tone_neg"] = np.where(f.tone_v.notna(), (f.tone_v < -0.15).astype(float), np.nan)
    f["tone_sq"] = f.tone_v.astype(float) ** 2
    f["virality_pct"] = np.nan; f["views_pos"] = np.nan; f["eng"] = 0.0
    return f


def test_counts_and_shares_below_min_are_null():
    c = T.cells_for(_frame([0.5, -0.5, 0.0]), "theme", "theme")
    assert (c.tone_n == 1).all() and c.tone_pos_share.isna().all() and c.net_sentiment_score.isna().all()   # one post a day < tone_min_n


def test_shares_sum_to_one_when_enough_posts():
    f = pd.concat([_frame([0.6, 0.7, -0.6, 0.0, 0.1, 0.9]).assign(day="2026-07-01")], ignore_index=True)
    c = T.cells_for(f, "theme", "theme").iloc[0]
    assert c.tone_n == 6 and abs(c.tone_pos_share + c.tone_neg_share + c.tone_neu_share - 1) < 1e-9 and abs(c.tone_pos_share - 3 / 6) < 1e-9


def test_a_sustained_tone_drop_is_flagged():
    rng = np.random.default_rng(3)
    days = pd.date_range("2026-07-01", periods=40)
    rows = []
    for i, d in enumerate(days):
        mu = 0.2 if i < 35 else -0.6
        for v in rng.normal(mu, 0.15, 30):
            rows.append((str(d.date()), "twitter", "D01", None, v))
    f = pd.DataFrame(rows, columns=["day", "platform", "theme", "subtopic", "tone_v"])
    f["tone_pos"] = (f.tone_v > 0.15).astype(float); f["tone_neg"] = (f.tone_v < -0.15).astype(float); f["tone_sq"] = f.tone_v ** 2; f["virality_pct"] = np.nan; f["views_pos"] = np.nan; f["eng"] = 0.0
    c = T.cells_for(f, "theme", "theme")
    assert c.loc[c.day >= "2026-08-05", "tone_drift_flag"].any() and not c.loc[c.day < "2026-07-30", "tone_drift_flag"].any()
