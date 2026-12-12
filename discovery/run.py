"""Entry point for the GitHub Actions workflow.

Reads the Firebase service-account JSON from the FIREBASE_SERVICE_ACCOUNT
secret, runs every job that is due (intervals come from the admin panel:
gh_meta/config), or the one job named in the JOB input.
"""
import json
import os
import sys
import time

import firebase_admin
from firebase_admin import credentials, firestore

sys.path.insert(0, os.path.dirname(__file__))
from engine import Engine, GitHub  # noqa: E402
from dramas import DramaEngine, YouTube  # noqa: E402
from movies import MovieEngine  # noqa: E402
from health import run_health  # noqa: E402
from engine import now  # noqa: E402


def main():
    raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
    if not raw:
        print("FIREBASE_SERVICE_ACCOUNT secret is missing — see README.md")
        sys.exit(1)
    firebase_admin.initialize_app(credentials.Certificate(json.loads(raw)))
    db = firestore.client()

    gh = GitHub(os.environ.get("GITHUB_TOKEN"), os.path.join(".cache", "etags.json"))
    engine = Engine(db, gh)
    cfg = engine.config()
    sample = min(max(int(cfg.get("sample", 3)), 1), 3)
    auto = engine.config().get("autoApproveFree", True) is not False
    print(f"[startup] auto-approval: {'ON for free-only playlists (paid ones wait for the admin)' if auto else 'OFF'}", flush=True)
    print(f"[startup] stream validation sample per repository: {sample}", flush=True)

    job = (os.environ.get("JOB") or "due").strip()
    jobs = ["discovery", "activity", "playlists", "recheck"]
    if job == "all":
        todo = jobs
    elif job in jobs:
        todo = [job]
    elif job in ("health", "dramas", "movies", "logos", "merge"):
        todo = []  # only that job
    else:
        todo = [j for j in jobs if engine.due(cfg, j)]

    if not todo:
        print("Nothing due.")
        engine.db.collection("gh_meta").document("config").set(
            {"runner": "github-actions", "runnerSeenAt": firestore.SERVER_TIMESTAMP}, merge=True)
    for index, j in enumerate(todo, 1):
        started_at = time.monotonic()
        print(f"[runner] starting job {index}/{len(todo)}: {j}", flush=True)
        engine.run(j, sample)
        elapsed = time.monotonic() - started_at
        print(f"[runner] finished job {j} in {elapsed:.1f}s", flush=True)

    # Dead-channel report from all phones / TVs: hide for everyone or show
    # again, and once a day search GitHub for new links (cheap: every run).
    if job in ("due", "all", "health"):
        from datetime import datetime, timezone
        started = datetime.now(timezone.utc)
        print("[health] adding up the phones' dead-channel reports", flush=True)
        try:
            summary, ok = run_health(engine, sample, now), True
        except Exception as e:  # logged, never crashes the run
            summary, ok = str(e)[:200], False
        engine.history("health", started, ok, summary)
        print(f"[health] {summary}", flush=True)

    # One merged playlist of all free GitHub playlists (every 6 h): phones and
    # TVs load one file instead of hundreds.
    if job in ("due", "all", "merge"):
        import merge
        if job != "due" or merge.due(db):
            from datetime import datetime, timezone
            started = datetime.now(timezone.utc)
            try:
                summary, ok = merge.run(db, firestore.SERVER_TIMESTAMP), True
            except Exception as e:  # logged, never crashes the run
                summary, ok = str(e)[:200], False
            engine.history("merge", started, ok, summary)
            print(f"[merge] {summary}", flush=True)

    # Real channel logos, once a week (iptv-org open logo database).
    if job in ("due", "all", "logos"):
        import logos
        if job != "due" or logos.due(db):
            from datetime import datetime, timezone
            started = datetime.now(timezone.utc)
            try:
                summary, ok = logos.run(db, firestore.SERVER_TIMESTAMP), True
            except Exception as e:  # logged, never crashes the run
                summary, ok = str(e)[:200], False
            engine.history("logos", started, ok, summary)
            print(f"[logos] {summary}", flush=True)

    # Short dramas (needs the YOUTUBE_API_KEY secret).
    yt_key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    if yt_key and job in ("due", "all", "dramas"):
        de = DramaEngine(db, YouTube(yt_key))
        _, _, _, hours = de.config()
        if job != "due" or de.due(hours):
            from datetime import datetime, timezone
            started = datetime.now(timezone.utc)
            try:
                print("[dramas] starting YouTube drama discovery", flush=True)
                summary = de.run()
                ok = True
            except Exception as e:  # logged, never crashes the run
                summary, ok = str(e)[:200], False
            engine.history("dramas", started, ok, summary)
            print(f"[dramas] {summary}")
    elif job == "dramas":
        print("YOUTUBE_API_KEY secret is missing — see README.md")

    # Movies from the admin's official YouTube channels (key stays here,
    # phones only read the finished list in yt_movies).
    if yt_key and job in ("due", "all", "movies"):
        me = MovieEngine(db, YouTube(yt_key))
        if job != "due" or me.due(12):
            from datetime import datetime, timezone
            started = datetime.now(timezone.utc)
            try:
                print("[movies] fetching the official movie channels", flush=True)
                summary, ok = me.run(), True
            except Exception as e:  # logged, never crashes the run
                summary, ok = str(e)[:200], False
            engine.history("movies", started, ok, summary)
            print(f"[movies] {summary}", flush=True)
        # Once a day: channels that upload Indian full movies, for the admin to add.
        if job != "due" or me.due(24, "movie_suggest"):
            from datetime import datetime, timezone
            started = datetime.now(timezone.utc)
            try:
                summary, ok = me.suggest(), True
            except Exception as e:
                summary, ok = str(e)[:200], False
            engine.history("movie_suggest", started, ok, summary)
            print(f"[movies] suggestions: {summary}", flush=True)
    elif job == "movies":
        print("YOUTUBE_API_KEY secret is missing — see README.md")
    gh.save()
    print(f"GitHub requests used: {gh.sent}", flush=True)


if __name__ == "__main__":
    main()
