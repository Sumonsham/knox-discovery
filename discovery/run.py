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
    else:
        todo = [j for j in jobs if engine.due(cfg, j)]

    if not todo:
        print("Nothing due.")
        engine.db.collection("gh_meta").document("config").set(
            {"runner": "github-actions", "runnerSeenAt": firestore.SERVER_TIMESTAMP}, merge=True)
    for j in todo:
        engine.run(j, sample)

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
