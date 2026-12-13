"""Entry point for the GitHub Actions workflow.

Reads the Firebase service-account JSON from the FIREBASE_SERVICE_ACCOUNT
secret, runs every job that is due (intervals come from the admin panel:
gh_meta/config), or the one job named in the JOB input.
"""
import json
import os
import sys

import firebase_admin
from firebase_admin import credentials, firestore

sys.path.insert(0, os.path.dirname(__file__))
from engine import Engine, GitHub  # noqa: E402
from dramas import DramaEngine, YouTube  # noqa: E402
from health import run_health  # noqa: E402
from merge import run_merge  # noqa: E402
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
    sample = int(cfg.get("sample", 6))

    job = (os.environ.get("JOB") or "due").strip()
    jobs = ["discovery", "activity", "playlists", "recheck"]
    if job == "all":
        todo = jobs
    elif job in jobs:
        todo = [job]
    elif job in ("health", "dramas", "merge"):
        todo = []  # only that job
    else:
        todo = [j for j in jobs if engine.due(cfg, j)]

    if not todo:
        print("Nothing due.")
        engine.db.collection("gh_meta").document("config").set(
            {"runner": "github-actions", "runnerSeenAt": firestore.SERVER_TIMESTAMP}, merge=True)
    for j in todo:
        engine.run(j, sample)

    # Dead-channel report from all phones: hide for everyone / show again,
    # and search GitHub for new links (every run; it is cheap).
    if job in ("due", "all", "health"):
        from datetime import datetime, timezone
        started = datetime.now(timezone.utc)
        try:
            summary, ok = run_health(engine, sample, now), True
        except Exception as e:  # logged, never crashes the run
            summary, ok = str(e)[:200], False
        engine.history("health", started, ok, summary)
        print(f"[health] {summary}")

    # One classified, numbered playlist for all phones and TVs (after the
    # playlist sync, so new playlists are inside). Every 6 h, or when asked.
    if job in ("all", "merge") or (job == "due" and engine.due(cfg, "merge")):
        from datetime import datetime, timezone
        started = datetime.now(timezone.utc)
        try:
            summary, ok = run_merge(engine), True
        except Exception as e:  # logged, never crashes the run
            summary, ok = str(e)[:200], False
        engine.history("merge", started, ok, summary)
        print(f"[merge] {summary}")

    # Short dramas (needs the YOUTUBE_API_KEY secret).
    yt_key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    if yt_key and job in ("due", "all", "dramas"):
        de = DramaEngine(db, YouTube(yt_key))
        _, _, _, hours = de.config()
        if job != "due" or de.due(hours):
            from datetime import datetime, timezone
            started = datetime.now(timezone.utc)
            try:
                summary = de.run()
                ok = True
            except Exception as e:  # logged, never crashes the run
                summary, ok = str(e)[:200], False
            engine.history("dramas", started, ok, summary)
            print(f"[dramas] {summary}")
    elif job == "dramas":
        print("YOUTUBE_API_KEY secret is missing — see README.md")
    gh.save()
    print(f"GitHub requests used: {gh.sent}")


if __name__ == "__main__":
    main()
