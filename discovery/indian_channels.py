"""Metadata-only Indian channel and access-tier classification.

Host country is deliberately not used to reject a candidate. Signals are
heuristics; the Admin review flow remains the final approval point.
"""
from __future__ import annotations

import re
from paid_filter import is_paid_channel

LANGUAGE_ALIASES = {
    "assamese": ("assamese", "asm", "as"),
    "bengali": ("bengali", "bangla", "ben", "bn"),
    "bodo": ("bodo", "brx"),
    "dogri": ("dogri", "doi"),
    "gujarati": ("gujarati", "guj", "gu"),
    "hindi": ("hindi", "hin", "hi"),
    "kannada": ("kannada", "kan", "kn"),
    "kashmiri": ("kashmiri", "kas", "ks"),
    "konkani": ("konkani", "kok"),
    "maithili": ("maithili", "mai"),
    "malayalam": ("malayalam", "mal", "ml"),
    "manipuri": ("manipuri", "meitei", "mni"),
    "marathi": ("marathi", "mar", "mr"),
    "nepali": ("nepali", "nep", "ne"),
    "odia": ("odia", "oriya", "ori", "ory", "or"),
    "punjabi": ("punjabi", "panjabi", "pan", "pa"),
    "rajasthani": ("rajasthani", "marwari"),
    "sanskrit": ("sanskrit", "san", "sa"),
    "santali": ("santali", "santhali", "sat"),
    "sindhi": ("sindhi", "snd", "sd"),
    "tamil": ("tamil", "tam", "ta"),
    "telugu": ("telugu", "tel", "te"),
    "urdu": ("urdu", "urd", "ur"),
    "bhojpuri": ("bhojpuri", "bho"),
    "chhattisgarhi": ("chhattisgarhi", "chhattisgarhi", "hne"),
    "haryanvi": ("haryanvi",),
    "khasi": ("khasi", "kha"),
    "mizo": ("mizo", "lus"),
    "tulu": ("tulu", "tcy"),
    "english": ("english", "eng", "en"),
}
_LANGUAGE_LOOKUP = {alias: language.title() for language, aliases in LANGUAGE_ALIASES.items() for alias in aliases}
_WORD = re.compile(r"[^a-z0-9]+")
_NETWORK = re.compile(
    r"\b(zee|star|jiostar|jiohotstar|hotstar|colors?|sony|sun tv|sun nxt|asianet|etv|maa tv|gemini tv|vijay tv|surya tv|udaya tv|dd|doordarshan|aaj tak|abp|ndtv|news18|republic bharat|tv9|india today|shemaroo|hoichoi|aha|manorama|mathrubhumi|kairali|mazhavil|ptc punjabi|sadhna|sanskar|dangal|b4u|wion|raj tv|kalaignar|polimer|puthiya thalaimurai|thanthi|prag news|dy365|rengoni|tarang|odisha tv|otv)\b",
    re.I,
)
_INDIA = re.compile(r"\b(india|indian|bharat|desi)\b", re.I)
_FREE = re.compile(r"\b(free|fta|free.to.air|public)\b", re.I)
_PAID = re.compile(r"\b(paid|premium|subscription|pay.tv|pay.per.view|ppv|encrypted|scrambled)\b", re.I)
_PAID_BRAND = re.compile(
    r"\b(star plus|star bharat|star gold|star movies|star sports|colors?|mtv|nick|sonic|vh1|sports18|zee|zee5|sony|sonyliv|set max|sab tv|sun tv|sun nxt|gemini|surya tv|udaya|ktv|discovery|animal planet|tlc|nat geo|history tv18|hbo|cinemax|warner|cartoon network|pogo|disney|hungama|eurosport|ten sports|ptc punjabi|bein|sky sports|tnt sports|espn|dazn|willow)\b",
    re.I,
)


def normalize_indian_language(raw: str | None, *, strict: bool = False) -> str | None:
    if not raw:
        return None
    for token in _WORD.split(raw.lower()):
        if token in _LANGUAGE_LOOKUP and (not strict or len(token) > 3):
            return _LANGUAGE_LOOKUP[token]
    return None


def classify_channel(name: str, attrs: dict[str, str] | None = None, group: str = "", *,
                    public_index: bool = False, licensed_subscription: bool = False) -> dict[str, object]:
    attrs = attrs or {}
    tvg_id = attrs.get("tvg-id", "")
    country_codes = re.split(r"[^A-Z]+", attrs.get("tvg-country", "").upper())
    text = " ".join((name, attrs.get("tvg-name", ""), attrs.get("tvg-network", ""), group, tvg_id,
                      attrs.get("tvg-country", ""))).lower()
    language = (normalize_indian_language(attrs.get("tvg-language"))
                or normalize_indian_language(group, strict=True)
                or normalize_indian_language(name, strict=True))
    indian = (
        "IN" in country_codes
        or bool(re.search(r"(^|[.@_-])in([.@_-]|$)", tvg_id, re.I))
        or bool(_INDIA.search(text))
        or bool(_NETWORK.search(text))
        or (language is not None and language != "English")
    )
    declared_tier = (attrs.get("knox-tier") or attrs.get("access-tier") or "").strip().lower()
    if licensed_subscription:
        tier = "paid"
    elif declared_tier in ("free", "paid", "unknown"):
        tier = declared_tier
    elif public_index:
        tier = "free"
    elif _PAID.search(text):
        tier = "paid"
    elif _FREE.search(text) or "doordarshan" in text:
        tier = "free"
    elif _PAID_BRAND.search(text) or is_paid_channel(name, group):
        tier = "paid"
    else:
        tier = "unknown"
    return {"isIndian": indian, "language": language, "accessTier": tier}
