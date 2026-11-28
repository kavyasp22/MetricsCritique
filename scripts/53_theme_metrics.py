#!/usr/bin/env python3
"""Trend statistics for the production themes (D01..D09) and subtopics (D0x.Txx) -> data/theme_metrics_v1.parquet   (local files only)

Same primitives and parameters as metrics v2 (stage 07), applied to the daily post counts of each (theme or subtopic, platform) series, so a theme
carries the same columns a macro topic used to: surprise / alert_flag, burst_state, momentum, emergence_score.

    per series (theme x platform, or subtopic x platform): daily post count V over the platform-active days of the live window
    exposure     = all posts that platform had that day (every theme + unassigned), so a collection surge is not read as a theme surge
                   (07 uses distinct authors; a theme count is a share of the day's posts, so total posts is the matching exposure; same cap)
    surprise     NB baseline on the trailing 28 days (strictly earlier), exposure offset capped at 3x, drift adjusted -> exceedance p (stats_v2)
    alert_flag   surprise_q < 0.05, Benjamini-Hochberg over the series tested on that day (mid-p), as in 07
    burst_state  stats_v2.detect_bursts (Kleinberg, CUSUM fallback), series-level support gate
    momentum     EMA(7) - EMA(21) of the daily change in log(exposure-normalised rate), as in 07
    emergence    rank-combination of surprise (0.40) and accel_smooth (0.25), renormalised; needs both. 07 also uses novelty (text embeddings) and days to
                 threshold; those two are NOT computed here, so this score is not comparable with a macro-topic emergence score. Flag = top 10% and q < 0.05.
Below support (trailing 14 days, mean 0.5, V >= 3) every trend value is NULL, never 0. Rows are written for every series-day with the support counts.
Hybrid-source posts (our own assignment where production has no label) are included; theme_source is not split here.

    .venv/bin/python scripts/53_theme_metrics.py            # writes data/theme_metrics_v1.parquet
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import stats_v2 as S  # noqa: E402

DATA = HERE.parent / "data"
THEMES = DATA / "post_theme_prod_v1.parquet"
OUT = DATA / "theme_metrics_v1.parquet"
P = {"window_start": "2026-06-14", "baseline_window": 28, "baseline_min_days": 14, "baseline_min_mean": 0.5, "support_min_v": 3,
     "exposure_scale_cap": 3.0, "alpha_count": 1.0, "ema_fast": 7, "ema_slow": 21, "savgol_window": 5, "savgol_order": 2, "fdr_alpha": 0.05,
     "burst_s": 2.0, "burst_gamma": 1.0, "burst_cusum_h": 5.0, "burst_min_days": 21, "burst_min_total": 30, "burst_min_mean": 0.5,
     "w_surprise": 0.40, "w_accel": 0.25, "emergence_alert_pct": 0.90}


def ema(s: pd.Series, span: int) -> pd.Series:
    return s.ewm(span=span, adjust=False, min_periods=1).mean()


def series_stats(counts: np.ndarray, effort: np.ndarray) -> pd.DataFrame:
    n = len(counts)
    a = P["alpha_count"]
    log_rate = np.log(counts + a) - np.log(effort)
    growth = pd.Series(log_rate).diff()
    mom = ema(growth.fillna(0.0), P["ema_fast"]) - ema(growth.fillna(0.0), P["ema_slow"])
    accel = S.causal_savgol_deriv(log_rate, window=P["savgol_window"], order=P["savgol_order"], deriv=2)
    fits = S.trailing_baseline_fits(counts, window=P["baseline_window"], min_days=P["baseline_min_days"], min_mean=P["baseline_min_mean"])
    mu = np.full(n, np.nan); p_ex = np.full(n, np.nan); p_mid = np.full(n, np.nan); bdays = np.zeros(n, dtype=int); bmean = np.full(n, np.nan)
    for t, f in enumerate(fits):
        if f is None or not f.ok:
            continue
        lo = max(0, t - P["baseline_window"])
        e_base = float(np.nanmean(effort[lo:t])) if t > lo else np.nan
        scale = 1.0
        if np.isfinite(e_base) and e_base > 0:
            scale = float(np.clip(effort[t] / e_base, 1.0 / P["exposure_scale_cap"], P["exposure_scale_cap"]))
        scale *= S.drift_factor(counts[lo:t])
        fa = S.NBFit(f.mu * scale, f.theta * scale if np.isfinite(f.theta) else f.theta, f.dist, f.method, f.n, f.var)
        mu[t], bdays[t], bmean[t] = fa.mu, f.n, f.mu
        p_ex[t] = S.exceedance_p(counts[t], fa, midp=False)
        p_mid[t] = S.exceedance_p(counts[t], fa, midp=True)
    ok = (bdays >= P["baseline_min_days"]) & (bmean >= P["baseline_min_mean"]) & (counts >= P["support_min_v"])
    log_rate_ = log_rate
    burst_ok = n >= P["baseline_min_days"] and float(np.mean(counts)) >= P["baseline_min_mean"]
    if burst_ok:
        br = S.detect_bursts(counts, baseline_mu=mu, min_days_kleinberg=P["burst_min_days"], min_total_kleinberg=P["burst_min_total"],
                             min_mean_kleinberg=P["burst_min_mean"], s=P["burst_s"], gamma=P["burst_gamma"], cusum_h=P["burst_cusum_h"])
        bstate, bmethod, bint = np.asarray(br.state, dtype=float), br.method, np.asarray(br.intensity, dtype=float)
    else:
        bstate, bmethod, bint = np.full(n, np.nan), None, np.full(n, np.nan)
    return pd.DataFrame({"V": counts, "effort": effort, "baseline_mu": mu, "baseline_days": bdays, "surprise_p": p_ex, "_p_fdr": p_mid,
                         "surprise": S.surprise_from_p(p_ex), "momentum": mom.to_numpy(), "accel_smooth": accel, "support_ok": ok,
                         "burst_state": bstate, "burst_method": bmethod, "burst_intensity": bint, "log_rate": log_rate_})


def build(grain: str, base: pd.DataFrame, expo: dict, days_by_plat: dict) -> pd.DataFrame:
    key = "theme" if grain == "theme" else "subtopic"
    b = base[base[key].notna()]
    parts = []
    for (sid, plat), g in b.groupby([key, "platform"]):
        days = days_by_plat.get(plat)
        if not days:
            continue
        first = g.day.min()
        cal = [d for d in days if d >= first]
        if not cal:
            continue
        v = g.groupby("day").size().reindex(cal).fillna(0.0).to_numpy(dtype=float)
        ef = expo[plat].reindex(cal).to_numpy(dtype=float).clip(min=1.0)
        s = series_stats(v, ef)
        s.insert(0, "day", cal); s.insert(1, "topic_id", sid); s.insert(2, "platform", plat)
        parts.append(s)

    panel = pd.concat(parts, ignore_index=True)
    panel["surprise_q"] = np.nan
    gated = panel.support_ok & panel._p_fdr.notna()
    for d, idx in panel.loc[gated].groupby("day").groups.items():
        panel.loc[list(idx), "surprise_q"] = S.bh_qvalues(panel.loc[list(idx), "_p_fdr"].to_numpy(dtype=float))
    panel["alert_flag"] = (panel.surprise_q < P["fdr_alpha"]).fillna(False)
    for c in ["surprise", "surprise_p", "surprise_q", "accel_smooth", "momentum"]:
        panel.loc[~panel.support_ok, c] = np.nan
    r1, r2 = S.rank_pct(panel.surprise.to_numpy(dtype=float)), S.rank_pct(panel.accel_smooth.to_numpy(dtype=float))
    both = np.isfinite(r1) & np.isfinite(r2) & panel.support_ok.to_numpy()
    panel["emergence_score"] = np.where(both, (P["w_surprise"] * np.nan_to_num(r1) + P["w_accel"] * np.nan_to_num(r2)) / (P["w_surprise"] + P["w_accel"]), np.nan)
    thr = np.nanquantile(panel.emergence_score, P["emergence_alert_pct"])
    panel["emergence_flag"] = ((panel.emergence_score >= thr) & (panel.surprise_q < P["fdr_alpha"])).fillna(False)
    panel["grain"] = grain
    return panel.drop(columns=["_p_fdr", "log_rate"])


def main() -> int:
    t0 = time.time()
    con = duckdb.connect()
    con.execute(f"ATTACH '{(DATA / 'analytics.duckdb').as_posix()}' AS adb (READ_ONLY)")
    f = con.execute(f"""SELECT strftime(p.posted_at, '%Y-%m-%d') AS day, p.platform, t.theme, t.subtopic, t.tier
                        FROM read_parquet('{THEMES.as_posix()}') t JOIN adb.post_facts p ON p.post_uid = t.post_uid
                        WHERE p.posted_at IS NOT NULL AND strftime(p.posted_at, '%Y-%m-%d') >= '{P['window_start']}'""").fetchdf()
    con.close()
    expo_s = f.groupby(["platform", "day"]).size()            # exposure: every post of the platform-day, themed or not
    expo_by = {pl: expo_s.loc[pl] for pl in expo_s.index.get_level_values(0).unique()}
    days_by_plat = {pl: sorted(s.index) for pl, s in expo_by.items()}
    themed = f[f.tier.isin(["high", "medium"]) & f.theme.notna() & f.theme.ne("unassigned")]
    sub = themed[themed.subtopic.notna()]
    panels = []
    for grain, base in (("theme", themed), ("subtopic", sub)):
        pn = build(grain, base, expo_by, days_by_plat)
        print(f"{grain}: {pn.topic_id.nunique()} ids x platforms -> {len(pn):,} series-days | support_ok {int(pn.support_ok.sum()):,} | alert days {int(pn.alert_flag.sum()):,} | bursts {int((pn.burst_state == 1).sum()):,} | {time.time() - t0:.0f}s", flush=True)
        panels.append(pn)
    out = pd.concat(panels, ignore_index=True)
    tmp = OUT.with_suffix(".parquet.tmp")
    out.to_parquet(tmp, index=False)
    tmp.replace(OUT)
    print(f"wrote {OUT.name}: {len(out):,} rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
