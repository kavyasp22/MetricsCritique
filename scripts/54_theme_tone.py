#!/usr/bin/env python3
"""Tone (sentiment) per production theme (D01..D09) and subtopic (D0x.Txx) x platform x day -> data/theme_tone_v1.parquet   (local files only)

Replaces the macro-topic tone cells of metrics v2 for Explore > Sentiment. Same definitions as stage 07, reusing its code where it has a function:
    tone_v        post_scores.tone_score where tone_valid (the stored multilingual tone score)
    pos / neg     tone_v above +0.15 / below -0.15 (PARAMS tone_class_threshold)
    tone_n        posts with a valid tone score;  tone_mean = their mean
    tone_eb       empirical-Bayes shrunk mean (stats_v2.estimate_eb_k / eb_shrink; parent mean = the theme over all platforms, else the platform)
    tone_drift_*  07.add_tone_drift: today's mean against the prior 14 days of the same series, Benjamini-Hochberg per day, flag = significant DROP
Posts only (themes do not apply to YouTube comments).
The cells also carry the Viral Posts breakout columns: virality_pct / virality_n (stored post_virality.parquet percentile), observed_views (summed views where
a counter exists) and engagement_proxy = ln(1 + likes + comments + shares), as in 07. 07's audience-normalised reach is NOT computed for themes. Unweighted post counts, as in 07's default. Below tone_min_n (5) shares are not formed (NULL).
Rebuilt from the production-theme file, so it follows production labels; when metrics are recomputed on the production database this stage
changes only its input.
    .venv/bin/python scripts/54_theme_tone.py
"""
from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import stats_v2 as S  # noqa: E402

spec = importlib.util.spec_from_file_location("m07", HERE / "07_metrics_v2.py")
M07 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M07)
P = M07.PARAMS
DATA = HERE.parent / "data"
VIRALITY = DATA / "post_virality.parquet"
THEMES = DATA / "post_theme_prod_v1.parquet"
OUT = DATA / "theme_tone_v1.parquet"


def eb_tone(cells: pd.DataFrame) -> pd.Series:
    n = cells.tone_n.astype(float)
    m = cells.tone_mean.astype(float)
    num = float(np.nansum(cells.tone_ss - n * m ** 2))
    den = float(np.nansum(np.where(n > 1, n - 1, 0)))
    within = num / den if den > 0 else float(np.nanvar(m))
    if not np.isfinite(within) or within <= 0:
        within = 1.0
    ok = n > 0
    k, _ = S.estimate_eb_k(m[ok].to_numpy(), n[ok].to_numpy(), within)
    sumv = (m * n).fillna(0)
    glob = float(sumv.sum() / max(n.sum(), 1e-9))
    gm = cells.assign(_s=sumv, _n=n).groupby("topic_id")[["_s", "_n"]].sum()
    pm = cells.assign(_s=sumv, _n=n).groupby("platform")[["_s", "_n"]].sum()
    gmean = (gm._s / gm._n).where(gm._n >= P["eb_min_parent_n"])
    pmean = (pm._s / pm._n).where(pm._n >= P["eb_min_parent_n"])
    out = []
    for tid, pl, mm, nn in zip(cells.topic_id, cells.platform, m, n):
        v = gmean.get(tid, np.nan)
        if not np.isfinite(v):
            v = pmean.get(pl, np.nan)
        if not np.isfinite(v):
            v = glob
        out.append(S.eb_shrink(mm, nn, v, k) if nn > 0 else np.nan)
    return pd.Series(out, index=cells.index)


def cells_for(f: pd.DataFrame, col: str, grain: str) -> pd.DataFrame:
    b = f[f[col].notna()]
    th = P["tone_class_threshold"]
    g = b.groupby([col, "platform", "day"]).agg(
        V=("tone_v", "size"), tone_n=("tone_v", "count"), tone_sum=("tone_v", "sum"),
        tone_pos_n=("tone_pos", "sum"), tone_neg_n=("tone_neg", "sum"), tone_ss=("tone_sq", "sum"),
        virality_n=("virality_pct", "count"), vir_sum=("virality_pct", "sum"), views_sum=("views_pos", "sum"), eng_sum=("eng", "sum")).reset_index().rename(columns={col: "topic_id"})
    g["virality_pct"] = (g.vir_sum / g.virality_n.replace(0, np.nan))
    g["observed_views"] = g.views_sum.where(g.views_sum > 0)
    g["engagement_proxy"] = np.log1p(g.eng_sum.fillna(0))
    g["tone_mean"] = g.tone_sum / g.tone_n.replace(0, np.nan)
    ok = g.tone_n >= P["tone_min_n"]
    tn = g.tone_n.replace(0, np.nan)
    g["tone_pos_share"] = (g.tone_pos_n / tn).where(ok)
    g["tone_neg_share"] = (g.tone_neg_n / tn).where(ok)
    g["tone_neu_share"] = (1.0 - g.tone_pos_share - g.tone_neg_share).where(ok)
    g["net_sentiment_score"] = (100.0 * (g.tone_pos_share - g.tone_neg_share)).where(ok)
    g["tone_eb"] = eb_tone(g)
    g["in_window"] = True
    g = M07.add_tone_drift(g, P)
    g["grain"] = grain
    return g


def main() -> int:
    t0 = time.time()
    con = duckdb.connect()
    con.execute(f"ATTACH '{(DATA / 'analytics.duckdb').as_posix()}' AS adb (READ_ONLY)")
    f = con.execute(f"""SELECT strftime(p.posted_at, '%Y-%m-%d') AS day, p.platform, t.theme, t.subtopic,
                               CASE WHEN s.tone_valid THEN s.tone_score END AS tone_v, v.virality_pct, p.views,
                               coalesce(p.likes, 0) + coalesce(p.comments, 0) + coalesce(p.shares, 0) AS eng
                        FROM read_parquet('{THEMES.as_posix()}') t JOIN adb.post_facts p ON p.post_uid = t.post_uid
                        LEFT JOIN adb.post_scores s ON s.post_uid = t.post_uid
                        LEFT JOIN read_parquet('{VIRALITY.as_posix()}') v ON v.post_uid = t.post_uid
                        WHERE t.tier IN ('high', 'medium') AND t.theme LIKE 'D0%' AND p.posted_at IS NOT NULL
                          AND strftime(p.posted_at, '%Y-%m-%d') >= '{M07.PARAMS['window_start']}'""").fetchdf()
    con.close()
    th = P["tone_class_threshold"]
    f["tone_pos"] = np.where(f.tone_v.notna(), (f.tone_v > th).astype(float), np.nan)
    f["tone_neg"] = np.where(f.tone_v.notna(), (f.tone_v < -th).astype(float), np.nan)
    f["tone_sq"] = f.tone_v.astype(float) ** 2
    f["views_pos"] = f.views.where(f.views > 0)
    parts = [cells_for(f, "theme", "theme"), cells_for(f, "subtopic", "subtopic")]
    for p_ in parts:
        print(f"{p_.grain.iloc[0]}: {len(p_):,} cells | tone_n>={P['tone_min_n']}: {int((p_.tone_n >= P['tone_min_n']).sum()):,} | drift flags {int(p_.tone_drift_flag.sum())} | {time.time() - t0:.0f}s", flush=True)
    out = pd.concat(parts, ignore_index=True)
    tmp = OUT.with_suffix(".parquet.tmp")
    out.to_parquet(tmp, index=False)
    tmp.replace(OUT)
    print(f"wrote {OUT.name}: {len(out):,} rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
