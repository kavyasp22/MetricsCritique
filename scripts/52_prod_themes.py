#!/usr/bin/env python3
"""
Production themes and subtopics -> data/post_theme_prod_v1.parquet   (READ-ONLY on production; writes one local file)

The production database already labels every post with a security theme (`topic`, e.g. "D05 - Military & Defence") and a subtopic
(`subtopic`, e.g. "D05.T02 - Defence Capabilities & Acquisition"). This stage reads those two columns and the post's native id from each
platform table, turns the native id into our `post_uid` with the SAME rule stage 01 uses (the id expression is taken from stage 01's own SQL,
so it cannot drift), and writes a file shaped like the old `post_theme_v1.parquet` (post_uid, theme, tier) plus the subtopic, so the theme
consumers (build_dashboard, api_server) can read production's labels instead of our zero-shot / nearest-neighbour assignment.

HYBRID BY DEFAULT. Production labels only some platforms so far (today: Twitter, YouTube, TikTok, Facebook, a few Instagram; Reddit, Telegram, Snapchat,
Mastodon, LinkedIn and others are NULL), so for each post:
    production assigned a D theme              -> that theme (theme_source 'prod', tier 'high')
    production says Not Relevant / Needs Review -> theme 'not_relevant' / 'needs_review' (an explicit production decision; our assignment does not override it; the dashboard hides them unless asked)
    production has no label (NULL / a search keyword / post not found) -> our own assignment from post_theme_v1.parquet (theme_source 'local', old tier)
`--prod-only` leaves those last posts unassigned instead (use it once production has labelled everything). The nearest-neighbour file is written
too, restricted to the 'local' posts, so a neighbour vote never overrides a production label.

theme    D01..D09, 'not_relevant', 'needs_review', or 'unassigned' (no production label and no local one)
tier     'high' / 'medium' as in post_theme_v1 for local rows, 'high' for production themes, '' otherwise (same values the consumers already read)
status   production's state: theme | not_relevant | needs_review | unlabelled (topic NULL) | other (e.g. a search keyword) | not_in_prod
Every post in analytics.duckdb post_facts gets one row, so 'unassigned' stays the "everything else" bucket.

    .venv/bin/python scripts/52_prod_themes.py            # writes data/post_theme_prod_v1.parquet and post_theme_knn_prod_v1.parquet
    .venv/bin/python scripts/52_prod_themes.py --prod-only
    .venv/bin/python scripts/52_prod_themes.py --dry-run  # reads and reports only
Needs the .env production settings (read-only); no secret or host is written anywhere.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib.pg import read_only_snapshot  # noqa: E402

DATA = HERE.parent / "data"
ANALYTICS = DATA / "analytics.duckdb"
OUT = DATA / "post_theme_prod_v1.parquet"
OUT_KNN = DATA / "post_theme_knn_prod_v1.parquet"
OLD_THEME = DATA / "post_theme_v1.parquet"
OLD_KNN = DATA / "post_theme_knn_v1.parquet"
META = DATA / "post_theme_prod_v1_meta.json"

_TOPIC = re.compile(r"^\s*(D\d{2})\s*-\s*(.*?)\s*$")
_SUB = re.compile(r"^\s*(D\d{2}\.T\d{2})\s*-\s*(.*?)\s*$")


def load_stage01():
    spec = importlib.util.spec_from_file_location("stage01", HERE / "01_extract_base.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def platform_specs(stage01, wanted: set[str]) -> list[tuple[str, str, str, str]]:
    """[(stage-01 key, platform label, prod table, native-id SQL expression)] read from stage 01's own SQL, for the platforms in post_facts."""
    out = []
    for key, sql in stage01.PLATFORM_SQL.items():
        label = re.search(r"'([a-z_]+)'::text AS platform", sql)
        nid = re.search(r"\n\s*([^\n]*?)\s+AS native_id", sql)
        table = stage01.SOURCE_TABLE.get(key)
        if label and nid and table and label.group(1) in wanted:
            out.append((key, label.group(1), table, nid.group(1).strip().rstrip(",")))
    return out


def parse(topic, subtopic) -> dict:
    t = _TOPIC.match(topic or "")
    s = _SUB.match(subtopic or "")
    if t:
        status, theme = "theme", t.group(1)
    elif topic is None:
        status, theme = "unlabelled", "unassigned"
    elif topic.strip().lower().startswith("not relevant"):
        status, theme = "not_relevant", "not_relevant"
    elif topic.strip().lower().startswith("needs review"):
        status, theme = "needs_review", "needs_review"
    else:
        status, theme = "other", "unassigned"
    return {"theme": theme, "tier": "high" if status in ("theme", "not_relevant", "needs_review") else "", "status": status, "theme_name": t.group(2) if t else None,
            "subtopic": s.group(1) if (s and status == "theme") else None, "subtopic_name": s.group(2) if (s and status == "theme") else None}


def main() -> int:
    dry = "--dry-run" in sys.argv
    prod_only = "--prod-only" in sys.argv
    t0 = time.time()
    con = duckdb.connect(str(ANALYTICS), read_only=True)
    facts = con.execute("SELECT post_uid, platform FROM post_facts").fetchdf()
    con.close()
    uids = dict(zip(facts.post_uid, facts.platform))
    print(f"post_facts: {len(uids):,} posts on {facts.platform.nunique()} platforms", flush=True)
    stage01 = load_stage01()
    specs = platform_specs(stage01, set(facts.platform))
    found: dict[str, dict] = {}
    with read_only_snapshot() as (conn, cur, snapshot_ts):
        for key, label, table, nid in specs:
            try:
                cur.execute(f"SELECT {nid} AS native_id, topic, subtopic FROM {table}")
            except Exception as e:                                                   # one platform failing must not hide the others
                conn.rollback()
                print(f"  !! {label:16s} {table}: {type(e).__name__}: {str(e)[:90]}", flush=True)
                continue
            n_rows = n_match = 0
            while True:
                rows = cur.fetchmany(100_000)
                if not rows:
                    break
                for native_id, topic, subtopic in rows:
                    n_rows += 1
                    if native_id is None or str(native_id).strip() == "":
                        continue
                    uid = stage01._uid(label, str(native_id))
                    if uid not in uids:
                        continue
                    n_match += 1
                    rec = parse(topic, subtopic)
                    old = found.get(uid)
                    if old is None or (old["status"] != "theme" and rec["status"] == "theme"):     # a tweet in both tables: keep the copy that has a theme
                        rec.update({"post_uid": uid, "platform": label, "prod_topic": topic, "prod_subtopic": subtopic, "source_table": table})
                        found[uid] = rec
            print(f"  {label:16s} {table:24s} prod rows {n_rows:>9,} | matched to post_facts {n_match:>7,}", flush=True)
        conn.rollback()
    miss = [u for u in uids if u not in found]
    for u in miss:
        found[u] = {"post_uid": u, "platform": uids[u], "theme": "unassigned", "tier": "", "status": "not_in_prod", "theme_name": None, "subtopic": None,
                    "subtopic_name": None, "prod_topic": None, "prod_subtopic": None, "source_table": None}
    df = pd.DataFrame(found.values())
    df["theme_source"] = "prod"
    # --- hybrid: where production has no label, use our own assignment (unless --prod-only)
    old = pd.read_parquet(OLD_THEME)[["post_uid", "theme", "tier", "cue_hits", "zs_best_score", "is_first"]].rename(columns={"theme": "old_theme", "tier": "old_tier"}) if OLD_THEME.exists() else None
    df = df.merge(old, on="post_uid", how="left") if old is not None else df.assign(old_theme=None, old_tier=None, cue_hits=None, zs_best_score=None, is_first=None)
    no_prod_label = df.status.isin(["unlabelled", "other", "not_in_prod"])
    use_local = (~pd.Series(prod_only, index=df.index)) & no_prod_label & df.old_theme.notna()
    df.loc[use_local, ["theme", "tier"]] = df.loc[use_local, ["old_theme", "old_tier"]].to_numpy()
    df.loc[use_local, "theme_source"] = "local"
    df.loc[~use_local & df.status.eq("theme"), ["cue_hits", "zs_best_score", "is_first"]] = None      # production rows carry none of our scoring columns
    df = df[["post_uid", "platform", "theme", "tier", "cue_hits", "zs_best_score", "is_first", "status", "theme_source", "theme_name", "subtopic", "subtopic_name",
             "prod_topic", "prod_subtopic", "source_table"]]
    df["read_at"] = datetime.now(timezone.utc).isoformat()
    isD = df.theme.str.match(r"^D\d{2}$") & df.tier.isin(["high", "medium"])
    cov = df.groupby("platform").apply(lambda g: pd.Series({"posts": len(g), "found_in_prod": int((g.status != "not_in_prod").sum()),
                                                            "prod_theme": int((g.status == "theme").sum()), "not_relevant": int((g.status == "not_relevant").sum()),
                                                            "needs_review": int((g.status == "needs_review").sum()),
                                                            "no_prod_label": int(g.status.isin(["unlabelled", "other"]).sum()),
                                                            "themed_now": int((isD[g.index]).sum()), "of_which_local": int(((g.theme_source == "local") & isD[g.index]).sum())}))
    cov["found_pct"] = (100 * cov.found_in_prod / cov.posts).round(1)
    cov["themed_pct"] = (100 * cov.themed_now / cov.posts).round(1)
    print("\ncoverage of our posts in production, and how they are themed now" + (" (prod-only)" if prod_only else " (hybrid)") + ":")
    print(cov.sort_values("posts", ascending=False).to_string())
    print(f"\nposts with a D theme: {int(isD.sum()):,} of {len(df):,} ({100 * isD.mean():.1f}%) | from production {int((isD & (df.theme_source == 'prod')).sum()):,}, from our own assignment {int((isD & (df.theme_source == 'local')).sum()):,}")
    print(f"theme counts: {df[isD].theme.value_counts().sort_index().to_dict()}")
    print(f"posts without a production match (not_in_prod): {len(miss):,}; subtopics assigned: {int(df.subtopic.notna().sum()):,}; finished in {time.time() - t0:.0f}s")
    if dry:
        print("dry run: nothing written")
        return 0
    tmp = OUT.with_suffix(".parquet.tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, OUT)
    if OLD_KNN.exists():                    # neighbour votes only for posts that keep OUR assignment, so a vote never overrides a production label
        knn = pd.read_parquet(OLD_KNN)
        local_uids = set(df.loc[df.theme_source == "local", "post_uid"])
        k = knn[knn.post_uid.isin(local_uids)]
        tk = OUT_KNN.with_suffix(".parquet.tmp")
        k.to_parquet(tk, index=False)
        os.replace(tk, OUT_KNN)
        print(f"wrote {OUT_KNN.name} ({len(k):,} of {len(knn):,} neighbour rows kept)")
    META.write_text(json.dumps({"built_at": datetime.now(timezone.utc).isoformat(), "posts": int(len(df)), "by_status": df.status.value_counts().to_dict(),
                                "by_theme": df.theme.value_counts().to_dict(), "by_source": df.theme_source.value_counts().to_dict(), "prod_only": prod_only}, indent=1), encoding="utf-8")
    print(f"wrote {OUT.name} ({len(df):,} rows) and {META.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
