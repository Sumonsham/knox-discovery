"""Dead-channel report, run in the cloud (no admin phone needed).

Every Knox TV phone / TV uploads health/{uid}: the channels that do not play
on it. Here they are added up across all phones (last 3 days):
* a channel dead on >= 80% of reporting phones (and on at least 3) is hidden
  for everyone (config/hidden_channels.auto); it comes back by itself when it
  drops below 50%. Channels the admin hid by hand (".manual") are kept.
* once a day GitHub is searched for new playlists carrying the auto-hidden
  channels; new repositories go to Review for the admin to approve.
Same rules as the admin app's Insights tab.
"""
from datetime import timedelta

from engine import check_stream

AUTO_SHARE = 0.8
AUTO_MIN = 3
BACK_SHARE = 0.5


def run_health(engine, sample, now):
    db = engine.db
    since = now() - timedelta(days=3)
    reports = list(db.collection("health").where("at", ">", since).get())
    n = len(reports)
    phones, names, urls = {}, {}, {}
    for d in reports:
        for e in (d.to_dict() or {}).get("dead") or []:
            if not isinstance(e, dict) or not isinstance(e.get("k"), str):
                continue
            k = e["k"]
            phones[k] = phones.get(k, 0) + 1
            names.setdefault(k, str(e.get("n") or k))
            u = e.get("u")
            if isinstance(u, str) and u.startswith("http"):
                urls.setdefault(k, set()).add(u)

    ref = db.collection("config").document("hidden_channels")
    snap = ref.get()
    cfg = (snap.to_dict() or {}) if snap.exists else {}
    manual = set(cfg.get("manual") or cfg.get("keys") or [])
    old_auto = set(cfg.get("auto") or [])

    # A channel is hidden for everyone only when the cloud ALSO cannot play
    # it: phones' checks can be wrong (a server that refuses a test but plays
    # in the player), and a working channel must never disappear. Reports
    # without a link (older app versions) never hide anything.
    def really_dead(k) -> bool:
        tried = list(urls.get(k) or [])[:3]
        if not tried:
            return False
        return all(check_stream(u) == "failed" for u in tried)

    auto, kept = set(), 0
    if n > 0:
        for k, c in phones.items():
            share = c / n
            if (c >= AUTO_MIN and share >= AUTO_SHARE) or (k in old_auto and share >= BACK_SHARE):
                if really_dead(k):
                    auto.add(k)
                else:
                    kept += 1
    if auto != old_auto:
        ref.set({"manual": sorted(manual), "auto": sorted(auto), "keys": sorted(manual | auto)})

    # Once a day: look on GitHub for new links of the auto-hidden channels.
    searched = ""
    meta = engine.config()
    last = meta.get("deadfixAt")
    if auto and (last is None or now() - last >= timedelta(hours=23)):
        top = sorted(auto, key=lambda k: -phones.get(k, 0))[:5]
        queries = [q for k in top for q in (f'"{names[k]}" m3u', f"{names[k]} iptv m3u8")]
        searched = " · " + engine.discover(sample, queries=queries) + " (dead-channel search)"
        db.collection("gh_meta").document("config").set({"deadfixAt": engine.SERVER}, merge=True)

    return (f"{n} phones reported, {len(phones)} channels not playing somewhere, {len(auto)} hidden for everyone, "
            f"{kept} kept visible (still play from the cloud){searched}")
