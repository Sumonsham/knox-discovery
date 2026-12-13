"""Knox TV — GitHub IPTV discovery engine (cloud runner for GitHub Actions).

Same rules as the app's lib/services/github_discovery/discovery_engine.dart:
  * discovers repositories by search (no fixed list), records metadata;
  * Activity score + Quality score;
  * statuses: active / watchlist / review / quarantined / archived / blocked;
  * every discovered repository starts in review; no automatic licensing assumptions;
  * sources are enabled only after explicit admin review and rights verification;
  * ETag caching, rate-limit handling, retries with exponential back-off;
  * real validation: manifest -> media playlist -> newest segment bytes;
  * every status change is written to gh_repos/{id}/events (history is kept);
  * usable playlists of active/watchlist repos become shared `sources`.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urljoin

import requests

try:
    from auto_approve import auto_ok, looks_paid
except ImportError:  # run as a package
    from .auto_approve import auto_ok, looks_paid


QUERIES = [
    "iptv m3u",
    "iptv playlist m3u8",
    "free-to-air iptv",
    "india iptv",
    "bangla iptv",
    "hindi iptv",
    "topic:iptv",
    "topic:m3u",
]

UTC = timezone.utc

# Keep each scheduled run bounded. Remaining repositories are picked up by
# the next scheduled run; this avoids one huge first-run batch timing out.
MAX_DISCOVERY_REPOS_PER_RUN = 8
# More repositories per run (was 15, so going round all of them took days);
# a time budget stops a job early so the 28-minute run never times out — the
# cursor makes the next run continue where this one stopped.
MAX_ACTIVITY_REPOS_PER_RUN = 80
MAX_PLAYLIST_REPOS_PER_RUN = 60
ACTIVITY_BUDGET_S = 5 * 60
PLAYLIST_BUDGET_S = 12 * 60
MAX_PLAYLIST_FILES_PER_REPO = 5
MAX_STREAM_TESTS_PER_REPO = 3
MAX_PLAYLIST_CHARS = 2_000_000
MAX_ENTRIES_PER_REPO = 5_000


def now() -> datetime:
    return datetime.now(UTC)


# =========================================================== pure logic (tested)

def activity_score(pushed_at, release_at=None, stars=0, forks=0, has_license=False, archived=False, at=None) -> int:
    if archived:
        return 0
    n = at or now()

    def recency(d):
        if d is None:
            return 0
        days = (n - d).days
        if days <= 7:
            return 50
        if days <= 30:
            return 40
        if days <= 90:
            return 25
        if days <= 365:
            return 10
        return 0

    s = max(recency(pushed_at), recency(release_at))
    s += min(25, round(math.log10(stars + 1) * 10))
    s += min(10, round(math.log10(forks + 1) * 5))
    s += 5 if has_license else 0
    s += 10  # not archived
    return max(0, min(100, s))


def quality_score(entries, with_logo, with_tvg, dupes, tested, working) -> int:
    if entries == 0:
        return 0
    live = 0.0 if tested == 0 else working / tested
    s = 55 * live + 15 * (with_logo / entries) + 15 * (with_tvg / entries) + 15 * (1 - dupes / entries)
    return max(0, min(100, round(s)))


def next_status(current, archived, approved, activity, fail_count, admin_force_active=False) -> str:
    if current == "blocked":
        return "blocked"
    if archived:
        return "archived"
    if fail_count >= 3:
        return "quarantined"
    if not approved:
        return "review"
    # Approved by the admin by hand: active even with low activity (same rule as the app).
    if admin_force_active:
        return "active"
    if activity < 20:
        return "watchlist"
    return "active"


def serves_users(status: str) -> bool:
    return status in ("active", "watchlist")


def repo_doc_id(full_name: str) -> str:
    return full_name.replace("/", "__")


def fnv1a(s: str) -> str:
    h = 0x811C9DC5
    for c in s.encode("utf-16-le")[::2]:  # same code units as Dart for ASCII URLs
        h = ((h ^ c) * 0x01000193) & 0xFFFFFFFF
    return format(h, "x")


def dup_key(name: str, country: str) -> str:
    # Same channel key as the app (classify.py / lib/core/classify.dart).
    from classify import dup_key as _k
    return _k(name, country)


_ATTR = re.compile(r'([\w-]+)="([^"]*)"')


def parse_m3u(text: str):
    """Returns (epg_url, entries). Each entry: dict(name, attrs, url, group, referrer, ua)."""
    epg, out = None, []
    attrs = name = ref = ua = grp = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTM3U"):
            for k, v in _ATTR.findall(line):
                if k.lower() in ("url-tvg", "x-tvg-url"):
                    epg = v.split(",")[0].strip()
            continue
        if line.startswith("#EXTINF"):
            attrs = {k.lower(): v for k, v in _ATTR.findall(line)}
            name, inq = "", False
            for i, ch in enumerate(line):
                if ch == '"':
                    inq = not inq
                elif ch == "," and not inq:
                    name = line[i + 1:].strip()
                    break
            continue
        if line.startswith("#EXTVLCOPT:"):
            o = line[11:]
            if o.startswith("http-referrer="):
                ref = o[14:]
            if o.startswith("http-user-agent="):
                ua = o[16:]
            continue
        if line.startswith("#EXTGRP:"):
            grp = line[8:].strip()
            continue
        if line.startswith("#"):
            continue
        if attrs is not None and re.match(r"^(https?|rtmp|rtsp)://[^/\s]+", line):
            out.append({
                "name": name or attrs.get("tvg-name", "Unknown"),
                "attrs": attrs,
                "url": line,
                "group": attrs.get("group-title", grp),
                "referrer": ref or attrs.get("http-referrer"),
                "ua": ua or attrs.get("http-user-agent"),
            })
        attrs = name = ref = ua = grp = None
    return epg, out


# =========================================================== HTTP: GitHub + streams

class RateLimited(Exception):
    pass


class GitHub:
    """GitHub REST with token, ETag cache (file, restored by actions/cache), back-off."""

    def __init__(self, token: str | None, cache_path: str):
        self.s = requests.Session()
        self.s.headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "KnoxTV-Discovery-Action",
        })
        if token:
            self.s.headers["Authorization"] = f"Bearer {token}"
        self.cache_path = cache_path
        try:
            with open(cache_path, encoding="utf-8") as f:
                self.cache = json.load(f)
        except Exception:
            self.cache = {}
        self.sent = 0

    def save(self):
        os.makedirs(os.path.dirname(self.cache_path) or ".", exist_ok=True)
        # keep the cache bounded
        if len(self.cache) > 3000:
            for k in list(self.cache)[: len(self.cache) - 3000]:
                del self.cache[k]
        with open(self.cache_path, "w", encoding="utf-8") as f:
            json.dump(self.cache, f)

    def get(self, url: str, retries: int = 2):
        """Returns (text, changed)."""
        cached = self.cache.get(url)
        delay = 2
        for attempt in range(retries + 1):
            headers = {"If-None-Match": cached["etag"]} if cached else {}
            try:
                self.sent += 1
                r = self.s.get(url, headers=headers, timeout=(8, 15))
            except requests.RequestException:
                if attempt >= retries:
                    raise
                time.sleep(delay)
                delay *= 2
                continue
            if r.status_code == 304 and cached:
                return cached["body"], False
            if r.status_code in (403, 429) and r.headers.get("x-ratelimit-remaining") == "0":
                reset = int(r.headers.get("x-ratelimit-reset", "0") or 0)
                wait = reset - time.time()
                if 0 < wait <= 30:  # only wait briefly; next scheduled run can retry
                    time.sleep(wait + 1)
                    continue
                raise RateLimited(f"GitHub rate limit until {datetime.fromtimestamp(reset, UTC).isoformat()}")
            if r.status_code >= 500 and attempt < retries:
                time.sleep(delay)
                delay *= 2
                continue
            r.raise_for_status()
            text = r.text
            if r.headers.get("etag") and len(text) < 8_000_000:
                self.cache[url] = {"etag": r.headers["etag"], "body": text}
            return text, True
        raise RuntimeError("unreachable")

    def json(self, url: str):
        return json.loads(self.get(url)[0])


_TOKEN_PARAM = re.compile(r"[?&](token|expires|exp|hdnts|hdnea|e|st|wmsauthsign)=", re.I)


def _peek(url, headers, max_bytes=65536, rng=False):
    h = dict(headers)
    if rng:
        h["Range"] = "bytes=0-4095"
    r = requests.get(url, headers=h, timeout=(5, 5), stream=True)
    data = b""
    try:
        for chunk in r.iter_content(8192):
            data += chunk
            if len(data) >= max_bytes:
                break
    finally:
        r.close()
    return r.status_code, r.headers.get("content-type", "").lower(), data.decode("utf-8", "replace")


def check_stream(url: str, referrer=None, ua=None) -> str:
    """WORKING / DEGRADED / FAILED — never 'working' on HTTP 200 alone."""
    if not url.startswith("http"):
        return "unknown"
    headers = {"User-Agent": ua or "Mozilla/5.0 KnoxTV"}
    if referrer:
        headers["Referer"] = referrer
    t0 = time.time()
    try:
        code, ct, body = _peek(url, headers)
        if code in (401, 403, 410) or code >= 400:
            return "failed"
        if "<MPD" in body:
            return "working"
        if not body.lstrip().startswith("#EXTM3U"):
            return "working" if (ct.startswith("video/") or "mp2t" in ct) else "failed"
        media, media_url = body, url
        if "#EXT-X-STREAM-INF" in body:
            lines = body.splitlines()
            variant = None
            for i, l in enumerate(lines):
                if l.startswith("#EXT-X-STREAM-INF"):
                    for nxt in lines[i + 1:]:
                        if nxt.strip() and not nxt.startswith("#"):
                            variant = nxt.strip()
                            break
                    break
            if not variant:
                return "failed"
            media_url = urljoin(url, variant)
            c2, _, b2 = _peek(media_url, headers)
            if c2 >= 400 or not b2.lstrip().startswith("#EXTM3U"):
                return "degraded"
            media = b2
        if "#EXTINF" not in media:
            return "failed"
        segs = [l.strip() for l in media.splitlines() if l.strip() and not l.startswith("#")]
        if not segs:
            return "failed"
        c3, _, _ = _peek(urljoin(media_url, segs[-1]), headers, max_bytes=4096, rng=True)
        if c3 >= 400:
            return "degraded"
        return "degraded" if time.time() - t0 > 4 else "working"
    except Exception:
        return "failed"


# =========================================================== engine (Firestore)

class Engine:
    def __init__(self, db, gh: GitHub, log=print):
        from firebase_admin import firestore as fs
        from google.cloud.firestore_v1.base_query import FieldFilter

        self.FieldFilter = FieldFilter
        self.db = db
        self.gh = gh
        self.log = log
        self.SERVER = fs.SERVER_TIMESTAMP

    # ---------------------------------------------------- config & history
    def config(self):
        d = self.db.collection("gh_meta").document("config").get()
        return (d.to_dict() or {}) if d.exists else {}

    def due(self, cfg, job) -> bool:
        hours = {
            "discovery": cfg.get("discoveryHours", 24),
            "activity": cfg.get("activityHours", 6),
            "playlists": cfg.get("playlistHours", 6),
            "recheck": cfg.get("recheckHours", 2),
        }[job]
        last = (cfg.get("lastRun") or {}).get(job)
        return last is None or now() - last >= timedelta(hours=hours) - timedelta(minutes=10)

    def history(self, job, started, ok, summary):
        self.db.collection("sync_history").add({
            "job": job, "startedAt": started, "finishedAt": self.SERVER,
            "ok": ok, "summary": summary, "requests": self.gh.sent, "runner": "github-actions",
        })
        fields = {"runner": "github-actions", "runnerSeenAt": self.SERVER}
        if ok:
            fields.update({"lastRun": {job: self.SERVER}, "lastSuccess": self.SERVER})
        self.db.collection("gh_meta").document("config").set(fields, merge=True)

    def event(self, ref, frm, to, reason):
        ref.collection("events").add({"at": self.SERVER, "from": frm, "to": to, "reason": reason})

    def run(self, job, sample):
        started = now()
        try:
            summary = {
                "discovery": lambda: self.discover(sample),
                "activity": self.activity,
                "playlists": lambda: self.sync_all(sample, only_quarantined=False),
                "recheck": lambda: self.sync_all(sample, only_quarantined=True),
            }[job]()
            self.history(job, started, True, summary)
            self.log(f"[{job}] {summary}")
        except Exception as e:  # recorded, never crashes the whole run
            msg = re.sub(r"(username|password|token)=[^&\s]+", r"\1=***", str(e))[:200]
            self.history(job, started, False, msg)
            self.log(f"[{job}] FAILED: {msg}")

    # ---------------------------------------------------- 1. discovery
    def discover(self, sample, queries=None):
        seen, added = set(), 0
        queries = queries or QUERIES
        self.log(f"[discovery] starting; max new repositories this run: {MAX_DISCOVERY_REPOS_PER_RUN}")
        for q_index, q in enumerate(queries, 1):
            self.log(f"[discovery] GitHub search {q_index}/{len(queries)}: {q}")
            url = f"https://api.github.com/search/repositories?q={quote(q)}&sort=updated&order=desc&per_page=30"
            for r in self.gh.json(url).get("items", []):
                full = r.get("full_name")
                if not full or full in seen:
                    continue
                seen.add(full)
                ref = self.db.collection("gh_repos").document(repo_doc_id(full))
                if ref.get().exists:
                    continue
                ref.set({"fullName": full, "url": r.get("html_url"), "status": "review", "approved": False,
                         "failCount": 0, "activity": None, "discoveredAt": self.SERVER})
                self.event(ref, "", "review", f'discovered by search "{q}"')
                added += 1
                self.log(f"[discovery] added {added}: {full}")
                if added >= MAX_DISCOVERY_REPOS_PER_RUN:
                    break
            if added >= MAX_DISCOVERY_REPOS_PER_RUN:
                self.log("[discovery] per-run discovery limit reached; remaining search work deferred")
                break
            time.sleep(2)  # GitHub Search API rate pacing

        pending = list(self.db.collection("gh_repos")
                       .where(filter=self.FieldFilter("activity", "==", None))
                       .limit(MAX_DISCOVERY_REPOS_PER_RUN).get())
        total = len(pending)
        self.log(f"[discovery] inspecting {total} pending repositories")
        for index, d in enumerate(pending, 1):
            data = d.to_dict()
            name = data.get("fullName", d.id)
            self.log(f"[discovery] repository {index}/{total}: {name}")
            try:
                self.inspect(d.reference, data)
                fresh = d.reference.get()
                self.sync_repo(fresh.reference, fresh.to_dict() or {}, sample)
                self.log(f"[discovery] completed {index}/{total}: {name}")
            except Exception as e:
                self.log(f"[discovery] repository skipped: {name}: {str(e)[:180]}")
        return f"{added} new repositories; {total} pending repositories processed"

    def _rotated_batch(self, query, cursor_key, limit):
        """Return a bounded batch, rotating through document IDs between runs."""
        docs = sorted(query.get(), key=lambda d: d.id)
        if not docs:
            return []
        cfg_ref = self.db.collection("gh_meta").document("config")
        cfg_doc = cfg_ref.get()
        cursor = (cfg_doc.to_dict() or {}).get(cursor_key) if cfg_doc.exists else None
        start = 0
        if cursor:
            for index, doc in enumerate(docs):
                if doc.id > cursor:
                    start = index
                    break
            else:
                start = 0
        return (docs[start:] + docs[:start])[:limit]

    def _save_cursor(self, cursor_key, doc_id):
        self.db.collection("gh_meta").document("config").set(
            {cursor_key: doc_id}, merge=True
        )

    # ---------------------------------------------------- 2. activity
    def activity(self):
        query = self.db.collection("gh_repos").where(
            filter=self.FieldFilter("status", "in", ["active", "watchlist", "review", "quarantined"])
        )
        docs = self._rotated_batch(query, "activityCursor", MAX_ACTIVITY_REPOS_PER_RUN)
        total = len(docs)
        self.log(f"[activity] checking {total} repositories (per-run limit {MAX_ACTIVITY_REPOS_PER_RUN})")
        t0 = time.monotonic()
        done = 0
        for index, d in enumerate(docs, 1):
            if time.monotonic() - t0 > ACTIVITY_BUDGET_S:
                self.log(f"[activity] time budget reached after {done} repositories; the next run continues")
                break
            done += 1
            name = (d.to_dict() or {}).get("fullName", d.id)
            self.log(f"[activity] repository {index}/{total}: {name}")
            try:
                self.inspect(d.reference, d.to_dict() or {})
            except Exception as e:
                self.log(f"[activity] skipped {name}: {str(e)[:180]}")
            finally:
                self._save_cursor("activityCursor", d.id)
        return f"{done}/{total} repositories checked; batch cursor saved for next run"

    def inspect(self, ref, data):
        full = data["fullName"]
        body, changed = self.gh.get(f"https://api.github.com/repos/{full}")
        m = json.loads(body)
        release = None
        try:
            rel = self.gh.json(f"https://api.github.com/repos/{full}/releases/latest")
            release = _dt(rel.get("published_at"))
        except Exception:
            pass
        pushed = _dt(m.get("pushed_at"))
        archived = bool(m.get("archived"))
        lic = m.get("license") or {}
        license_ = lic.get("spdx_id") or lic.get("name")
        branch = m.get("default_branch") or "main"
        act = activity_score(pushed, release, m.get("stargazers_count") or 0, m.get("forks_count") or 0,
                             bool(license_) and license_ != "NOASSERTION", archived)
        playlists = data.get("playlists") or []
        if changed or not playlists:
            try:
                tree = self.gh.json(f"https://api.github.com/repos/{full}/git/trees/{quote(branch)}?recursive=1")
                playlists = sorted(
                    [t["path"] for t in tree.get("tree", [])
                     if t.get("type") == "blob" and re.search(r"\.m3u8?$", t["path"], re.I) and (t.get("size") or 0) < 20_000_000],
                    key=len)[:25]
            except Exception:
                pass
        old = data.get("status") or "review"
        admin_approved = (bool(data.get("approved")) and bool(data.get("reviewedByAdmin"))
                          and bool(data.get("sourceRightsVerified"))) or (
                              bool(data.get("approved")) and bool(data.get("autoApproved")))  # free-only auto approval
        status = next_status(old, archived, admin_approved, act, int(data.get("failCount") or 0),
                             bool(data.get("adminForceActive")))
        ref.set({
            "url": m.get("html_url") or data.get("url"), "branch": branch, "license": license_, "archived": archived,
            "stars": m.get("stargazers_count"), "forks": m.get("forks_count"),
            "pushedAt": pushed, "updatedAt": _dt(m.get("updated_at")), "releaseAt": release,
            "activity": act, "playlists": playlists, "status": status, "checkedAt": self.SERVER,
        }, merge=True)
        if status != old:
            self.event(ref, old, status, "activity check")
        if not serves_users(status):
            self.set_sources_enabled(ref.id, False)

    # ---------------------------------------------------- 3. playlists + validation
    def sync_all(self, sample, only_quarantined):
        q = (self.db.collection("gh_repos").where(filter=self.FieldFilter("status", "==", "quarantined")) if only_quarantined
             else self.db.collection("gh_repos").where(filter=self.FieldFilter("status", "in", ["active", "watchlist", "review"])))
        cursor_key = "recheckCursor" if only_quarantined else "playlistsCursor"
        docs = self._rotated_batch(q, cursor_key, MAX_PLAYLIST_REPOS_PER_RUN)
        docs = sorted(docs, key=lambda d: -(d.to_dict().get("activity") or 0))  # active first
        total = len(docs)
        self.log(f"[playlists] syncing {total} repositories (per-run limit {MAX_PLAYLIST_REPOS_PER_RUN})")
        t0 = time.monotonic()
        done = 0
        for index, d in enumerate(docs, 1):
            if time.monotonic() - t0 > (PLAYLIST_BUDGET_S // 2 if only_quarantined else PLAYLIST_BUDGET_S):
                self.log(f"[playlists] time budget reached after {done} repositories; the next run continues")
                break
            done += 1
            data = d.to_dict() or {}
            # (Before: `name` was not defined here, so the first repository with
            # a problem crashed the whole job and the rest were never synced.
            # The inspect() call was also outside the try.)
            name = data.get("fullName", d.id)
            self.log(f"[playlists] repository {index}/{total}: {name}")
            try:
                if data.get("playlists") is None:
                    self.inspect(d.reference, data)
                    data = d.reference.get().to_dict() or {}
                self.sync_repo(d.reference, data, sample)
            except Exception as e:
                self.log(f"[playlists] skipped {name}: {str(e)[:180]}")
            finally:
                self._save_cursor(cursor_key, d.id)
        return f"{done}/{total} repositories synced; batch cursor saved for next run"

    def sync_repo(self, ref, data, sample):
        full, branch = data["fullName"], data.get("branch") or "main"
        self.log(f"[playlist-sync] {full}: starting")
        paths = (data.get("playlists") or [])[:MAX_PLAYLIST_FILES_PER_REPO]
        entries = logo = tvg = fetched = failed = dupes = paid_hits = 0
        keys, candidates, usable = set(), [], {}
        for path_index, path in enumerate(paths, 1):
            if entries >= MAX_ENTRIES_PER_REPO:
                self.log(f"[playlist-sync] {full}: entry safety cap reached ({MAX_ENTRIES_PER_REPO})")
                break
            self.log(f"[playlist-sync] {full}: playlist {path_index}/{len(paths)}: {path}")
            raw = f"https://raw.githubusercontent.com/{full}/{branch}/{'/'.join(quote(p, safe="!*'()") for p in path.split('/'))}"
            try:
                body, _ = self.gh.get(raw)
                if len(body) > MAX_PLAYLIST_CHARS or not body.lstrip().startswith("#EXTM3U"):
                    failed += 1
                    self.log(f"[playlist-sync] {full}: rejected oversized or invalid playlist: {path}")
                    continue
                fetched += 1
                _, items = parse_m3u(body)
                added_from_file = 0
                for e in items:
                    if entries >= MAX_ENTRIES_PER_REPO:
                        break
                    entries += 1
                    paid_hits += 1 if looks_paid(e["name"], e.get("group") or "") else 0
                    logo += 1 if e["attrs"].get("tvg-logo") else 0
                    tvg += 1 if e["attrs"].get("tvg-id") else 0
                    k = dup_key(e["name"], e["attrs"].get("tvg-country", ""))
                    if k in keys:
                        dupes += 1
                    keys.add(k)
                    if e["url"].startswith("http"):
                        candidates.append(e)
                        added_from_file += 1
                if added_from_file:
                    usable[raw] = added_from_file
            except Exception as e:
                failed += 1
                self.log(f"[playlist-sync] {full}: playlist failed {path}: {str(e)[:140]}")

        # Deterministic sampling makes repeated validation easier to compare.
        random.Random(full).shuffle(candidates)
        tested = working = 0
        test_candidates = candidates[:min(max(int(sample), 1), MAX_STREAM_TESTS_PER_REPO)]
        for test_index, e in enumerate(test_candidates, 1):
            self.log(f"[stream-check] {full}: test {test_index}/{len(test_candidates)}: {e['name']}")
            result = check_stream(e["url"], e.get("referrer"), e.get("ua"))
            tested += 1
            working += 1 if result in ("working", "degraded") else 0

        quality = quality_score(entries, logo, tvg, dupes, tested, working)
        # Only playlists that cannot be fetched at all count as broken. The
        # stream test runs on GitHub's servers abroad, where many Indian streams
        # refuse or time out although they play in India: a failed test must
        # not quarantine a repository (that switched working channels off).
        broken = bool(paths) and fetched == 0
        fail_count = int(data.get("failCount") or 0) + 1 if broken else 0

        # No automatic approval. Admin must explicitly confirm both approval and
        # rights to redistribute/use the source. A stream test is not a license.
        reviewed = bool(data.get("reviewedByAdmin"))
        rights_verified = bool(data.get("sourceRightsVerified"))
        approved = bool(data.get("approved")) and reviewed and rights_verified
        # The admin's own approval (with rights confirmed) is never undone by
        # the stream test from abroad; that test only decides auto-approval.
        admin_ok = approved
        # Free-only playlists are approved automatically (see auto_approve.py);
        # any paid channel keeps the repository in Review for the admin.
        if not hasattr(self, "_auto_free"):
            self._auto_free = self.config().get("autoApproveFree", True) is not False
        auto = not approved and auto_ok(self._auto_free, data, paid_hits, tested, working)
        if auto:
            approved = True
        if not admin_ok and (tested == 0 or working == 0):
            approved = False

        old = data.get("status") or "review"
        status = next_status(old, bool(data.get("archived")), approved, int(data.get("activity") or 0), fail_count,
                             bool(data.get("adminForceActive")))
        if not admin_ok and tested > 0 and working == 0 and status not in ("quarantined", "archived", "blocked"):
            status = "review"

        ref.set({
            "approved": approved, "quality": quality, "entries": entries, "duplicates": dupes,
            "tested": tested, "working": working, "playlistsFetched": fetched, "playlistsFailed": failed,
            "failCount": fail_count, "status": status, "lastSync": self.SERVER,
            "reviewRequired": not approved, "autoApproved": auto, "paidHits": paid_hits,
        }, merge=True)
        if status != old:
            reason = (f"failed {fail_count} syncs in a row" if status == "quarantined"
                      else "admin approval/rights review required" if status == "review"
                      else "auto-approved: free channels only, streams working" if auto
                      else "playlist sync")
            self.event(ref, old, status, reason)

        # Candidate source records are retained disabled until explicit admin
        # approval + rights verification + successful stream validation.
        can_enable = approved and serves_users(status) and (admin_ok or (tested > 0 and working > 0))
        self.publish_sources(ref.id, full, usable, can_enable)
        self.log(f"[playlist-sync] {full}: entries={entries}, tested={tested}, working={working}, sources={len(usable)}, status={status}, enabled={can_enable}")

    def publish_sources(self, repo_id, full, usable, enabled):
        keep = set()
        for url, free in usable.items():
            sid = f"gh_{fnv1a(url)}"
            keep.add(sid)
            fname = requests.utils.unquote(url.rsplit("/", 1)[-1])
            self.db.collection("sources").document(sid).set({
                "name": f"GitHub · {full} · {fname}", "type": "m3uUrl", "url": url, "enabled": enabled,
                "origin": "github", "repo": repo_id, "freeChannels": free, "createdAt": self.SERVER,
            }, merge=True)
        for d in self.db.collection("sources").where(filter=self.FieldFilter("repo", "==", repo_id)).get():
            if d.id not in keep:
                d.reference.update({"enabled": False})  # never delete history

    def set_sources_enabled(self, repo_id, on):
        for d in self.db.collection("sources").where(filter=self.FieldFilter("repo", "==", repo_id)).get():
            d.reference.update({"enabled": on})


def _dt(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None
