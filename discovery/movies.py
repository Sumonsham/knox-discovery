"""Knox TV — movies from the admin's official YouTube channels.

The YouTube key lives only in the GitHub secret YOUTUBE_API_KEY. This job
reads `movie_channels` (added in the admin app), fetches each channel's latest
uploads, keeps full movies (60+ minutes, embeddable) and writes the list to
`yt_movies/{channel doc id}`. Phones only read `yt_movies`; they never see a key.

Quota: 3 units per channel per run (channels + playlistItems + videos).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from dramas import YouTube, best_thumb

UTC = timezone.utc


def _channel_param(raw: str) -> dict | None:
    s = (raw or "").strip()
    m = re.search(r"(UC[\w-]{22})", s)
    if m:
        return {"id": m.group(1)}
    h = re.search(r"@([\w.-]+)", s)
    if h:
        return {"forHandle": "@" + h.group(1)}
    return {"forHandle": "@" + s} if s else None


def _minutes(iso: str) -> int:
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?", iso or "")
    if not m:
        return 0
    return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)


class MovieEngine:
    def __init__(self, db, yt: YouTube, log=print):
        from firebase_admin import firestore as fs
        self.db, self.yt, self.log = db, yt, log
        self.SERVER = fs.SERVER_TIMESTAMP

    def due(self, hours: int = 12) -> bool:
        d = self.db.collection("gh_meta").document("config").get()
        last = ((d.to_dict() or {}).get("lastRun") or {}).get("movies") if d.exists else None
        return last is None or datetime.now(UTC) - last >= timedelta(hours=hours) - timedelta(minutes=10)

    def _channel(self, raw: str, lang: str) -> tuple[str, list[dict]]:
        q = _channel_param(raw)
        if not q:
            return "", []
        ch = self.yt.get("channels", {"part": "contentDetails,snippet", **q})
        items = ch.get("items") or []
        if not items:
            return "", []
        uploads = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        title = items[0]["snippet"]["title"]
        pl = self.yt.get("playlistItems", {"part": "contentDetails", "maxResults": 50, "playlistId": uploads})
        ids = [it["contentDetails"]["videoId"] for it in pl.get("items") or []]
        if not ids:
            return title, []
        vids = self.yt.get("videos", {"part": "snippet,contentDetails,status", "id": ",".join(ids)})
        out = []
        for v in vids.get("items") or []:
            mins = _minutes(v.get("contentDetails", {}).get("duration", ""))
            if mins < 60:
                continue  # full movies only
            if (v.get("status") or {}).get("embeddable") is False:
                continue  # must play inside the app
            sn = v.get("snippet") or {}
            pub = sn.get("publishedAt") or ""
            out.append({
                "id": v["id"],
                "title": sn.get("title", ""),
                "poster": best_thumb(sn.get("thumbnails") or {}),
                "description": (sn.get("description") or "")[:600],  # keeps the document small
                "minutes": mins,
                "year": pub[:4] if len(pub) >= 4 else None,
                "published": pub,
            })
        out.sort(key=lambda m: m["published"], reverse=True)
        return title, out

    def run(self) -> str:
        channels = list(self.db.collection("movie_channels").stream())
        live, total, failed = set(), 0, 0
        for doc in channels:
            c = doc.to_dict() or {}
            lang = str(c.get("language") or "Other")
            try:
                title, movies = self._channel(str(c.get("channel") or ""), lang)
            except RuntimeError:
                raise  # quota used up: stop, try next run
            except Exception as e:  # one bad channel never stops the rest
                failed += 1
                self.log(f"[movies] {c.get('name')}: {str(e)[:120]}")
                continue
            self.db.collection("yt_movies").document(doc.id).set({
                "name": c.get("name") or title,
                "channel": title,
                "language": lang,
                "movies": movies,
                "updatedAt": self.SERVER,
            })
            live.add(doc.id)
            total += len(movies)
            self.log(f"[movies] {c.get('name')}: {len(movies)} movies")
        # Channels the admin removed: drop their lists.
        for d in self.db.collection("yt_movies").stream():
            if d.id not in {x.id for x in channels}:
                d.reference.delete()
        return f"{len(live)} channels, {total} movies, {failed} failed, {self.yt.units} YouTube units"
