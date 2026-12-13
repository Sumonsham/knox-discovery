"""Channel classification shared by the cloud (this file) and the app
(lib/core/classify.dart is generated from the same tables, see
tool/gen_classify.py). Same input -> same language, category and channel key
on every phone, TV and in the cloud.

* language: tvg-language -> well-known channel name -> group title -> words /
  script of the channel name.
* category (genre): group title first; else the longest matching word in the
  channel name; Indian channels with a known language default to
  Entertainment, the rest to Other.
* channel key: same channel from different playlists = same key.
"""
from __future__ import annotations

import re

GENRES = ["News", "Entertainment", "Movies", "Music", "Sports", "Kids",
          "Devotional", "Documentary", "Educational", "Other"]

LANG_ORDER = ["Bengali", "Hindi", "English", "Odia", "Assamese", "Tamil", "Telugu",
              "Kannada", "Malayalam", "Marathi", "Gujarati", "Punjabi", "Bhojpuri",
              "Urdu", "Nepali"]

# Words / codes that name a language (tvg-language and group titles).
LANG_WORDS = {
    "bengali": "Bengali", "bangla": "Bengali", "hindi": "Hindi", "english": "English",
    "tamil": "Tamil", "telugu": "Telugu", "malayalam": "Malayalam", "kannada": "Kannada",
    "marathi": "Marathi", "gujarati": "Gujarati", "punjabi": "Punjabi", "odia": "Odia",
    "oriya": "Odia", "assamese": "Assamese", "urdu": "Urdu", "bodo": "Bodo", "dogri": "Dogri",
    "kashmiri": "Kashmiri", "konkani": "Konkani", "maithili": "Maithili", "manipuri": "Manipuri",
    "meitei": "Manipuri", "nepali": "Nepali", "sanskrit": "Sanskrit", "santali": "Santali",
    "santhali": "Santali", "sindhi": "Sindhi", "bhojpuri": "Bhojpuri",
    "chhattisgarhi": "Chhattisgarhi", "haryanvi": "Haryanvi", "khasi": "Khasi", "mizo": "Mizo",
    "rajasthani": "Rajasthani", "marwari": "Rajasthani", "tulu": "Tulu",
}
LANG_CODES = {
    "ben": "Bengali", "bn": "Bengali", "hin": "Hindi", "hi": "Hindi", "eng": "English", "en": "English",
    "tam": "Tamil", "ta": "Tamil", "tel": "Telugu", "te": "Telugu", "mal": "Malayalam", "ml": "Malayalam",
    "kan": "Kannada", "kn": "Kannada", "mar": "Marathi", "mr": "Marathi", "guj": "Gujarati", "gu": "Gujarati",
    "pan": "Punjabi", "pa": "Punjabi", "ori": "Odia", "ory": "Odia", "or": "Odia", "asm": "Assamese",
    "as": "Assamese", "urd": "Urdu", "ur": "Urdu", "nep": "Nepali", "ne": "Nepali", "bho": "Bhojpuri",
}

# Well-known channel names -> language (whole words; the longest match wins,
# so "zee bangla cinema" beats "zee cinema").
LANG_BRANDS = {
    "Bengali": [
        "star jalsha", "jalsha movies", "zee bangla", "zee bangla cinema", "colors bangla", "sun bangla",
        "aakash aath", "akash aath", "ruposhi bangla", "sangeet bangla", "enterr10 bangla", "dd bangla",
        "abp ananda", "zee 24 ghanta", "24 ghanta", "news18 bangla", "tv9 bangla", "kolkata tv",
        "calcutta news", "r plus news", "khushboo bangla", "ekattor", "somoy tv", "jamuna tv",
        "channel i", "atn bangla", "atn news", "independent tv", "maasranga", "boishakhi", "deepto",
        "nagorik", "gazi tv", "desh tv", "mohona tv", "bijoy tv", "ekushey", "banglavision", "dbc news",
        "duronto", "gaan bangla", "btv world", "sangsad tv", "ntv bangla", "rtv bangla", "nexus tv",
    ],
    "Hindi": [
        "star plus", "star bharat", "star gold", "star utsav", "sony sab", "sab tv", "sony tv",
        "sony entertainment", "set india", "sony max", "sony pal", "sony wah", "colors tv", "colors rishtey",
        "colors cineplex", "zee tv", "zee anmol", "zee cinema", "zee action", "zee classic", "zee bollywood",
        "and tv", "and pictures", "aaj tak", "abp news", "ndtv india", "zee news", "india tv",
        "news18 india", "republic bharat", "tv9 bharatvarsh", "news nation", "dd national", "dd news",
        "sahara one", "dangal", "shemaroo tv", "b4u movies", "b4u music", "goldmines", "manoranjan",
        "big magic", "ishara tv", "enterr10", "sansad tv", "news 24", "good news today", "zee hindustan",
        "zee business", "cnbc awaaz", "aastha", "sanskar", "sadhna", "satsang", "9xm", "9x jalwa", "zing",
        "mastiii", "dd kisan", "dd bharati", "dd urdu", "star utsav movies", "sony max 2", "zee bharat",
        "news18 up", "news18 mp", "ibc24", "bharat 24", "tv100", "times now navbharat", "zee salaam",
    ],
    "English": [
        "ndtv 24x7", "times now", "cnn news18", "india today", "wion", "republic tv", "mirror now",
        "et now", "cnbc tv18", "movies now", "romedy now", "mn+", "star movies", "sony pix", "zee cafe",
        "comedy central", "dd india", "travelxp", "news9 live",
    ],
    "Tamil": [
        "sun tv", "ktv", "sun music", "sun news", "star vijay", "vijay tv", "zee tamil", "colors tamil",
        "kalaignar", "polimer", "thanthi tv", "puthiya thalaimurai", "news7 tamil", "raj tv", "jaya tv",
        "makkal tv", "captain tv", "vasanth tv", "mega tv", "adithya tv", "chutti tv", "sirippoli",
        "news18 tamil", "zee thirai", "isaiaruvi",
    ],
    "Telugu": [
        "etv", "gemini tv", "gemini movies", "gemini music", "star maa", "maa tv", "zee telugu",
        "tv9 telugu", "ntv telugu", "tv5", "abn andhra", "sakshi tv", "v6 news", "hmtv", "t news",
        "10tv", "etv plus", "etv cinema", "zee cinemalu", "news18 telugu",
    ],
    "Kannada": [
        "udaya tv", "udaya movies", "zee kannada", "colors kannada", "star suvarna", "suvarna news",
        "public tv", "tv9 kannada", "news18 kannada", "kasturi tv", "colors super",
    ],
    "Malayalam": [
        "asianet", "surya tv", "surya movies", "mazhavil manorama", "manorama news", "mathrubhumi",
        "kairali", "flowers tv", "amrita tv", "media one", "reporter tv", "janam tv", "kaumudy",
        "24 news kerala", "zee keralam",
    ],
    "Marathi": [
        "zee marathi", "star pravah", "colors marathi", "sony marathi", "abp majha", "tv9 marathi",
        "saam tv", "news18 lokmat", "zee 24 taas", "lokshahi", "zee yuva", "zee talkies",
    ],
    "Gujarati": ["zee 24 kalak", "tv9 gujarati", "gstv", "sandesh news", "vtv gujarati", "abp asmita", "colors gujarati"],
    "Punjabi": ["ptc punjabi", "ptc news", "ptc chak de", "zee punjabi", "pitaara", "chardikla"],
    "Odia": [
        "otv", "odisha tv", "tarang", "zee sarthak", "colors odia", "sidharth tv", "kanak news",
        "naxatra news", "alankar tv", "prarthana", "kalinga tv", "news18 odia", "manjari tv",
    ],
    "Assamese": ["rengoni", "prag news", "dy365", "news live", "pratidin time", "northeast live", "ramdhenu", "jonack"],
    "Bhojpuri": ["bhojpuri cinema", "dangal bhojpuri", "big ganga", "anjan tv"],
    "Nepali": ["kantipur", "himalaya tv", "image channel", "ap1 hd", "nepal television"],
}

# Category (genre) words. Matched at the start of a word (so "sport" also
# matches "sports"); the longest match wins; ties go to the earlier genre in
# GENRE_PRIORITY.
GENRE_WORDS = {
    "Kids": [
        "kids", "kid", "cartoon", "pogo", "nick", "nickelodeon", "sonic", "chintu", "chutti", "kushi tv",
        "hungama", "disney junior", "disney channel", "discovery kids", "baby", "junior", "toons",
        "animation", "children", "gubbare", "bal bharat", "zoo moo", "cbeebies",
    ],
    "Devotional": [
        "devotional", "bhakti", "aastha", "sanskar", "sadhna", "satsang", "god tv", "peace tv", "qtv",
        "madani", "iskcon", "darshan", "katha", "shubh", "arihant", "jinvani", "paras tv", "divya",
        "svbc", "bhaktimay", "gurbani", "religious", "spiritual", "church", "christian", "islam",
        "quran", "tirupati", "ishwar", "vedic", "dharma", "krishna", "jesus", "gospel", "bible",
        "prarthana", "hare krishna", "sai baba", "makkah", "madina", "sri sankara", "shraddha",
    ],
    "Music": [
        "music", "musix", "songs", "song", "9xm", "9x jalwa", "zing", "mastiii", "mtv", "vh1",
        "sangeet", "gaan", "hits", "radio", "fm", "isaiaruvi", "jalwa", "tunes", "beats", "b4u music",
    ],
    "Sports": [
        "sport", "cricket", "football", "soccer", "ten 1", "ten 2", "ten 3", "sony ten", "star sports",
        "dd sports", "eurosport", "willow", "wwe", "fight", "racing", "golf", "nba", "nfl", "espn",
        "bein", "dazn", "fancode", "kabaddi", "tennis", "f1", "motorsport", "olympic", "t sports",
    ],
    "News": [
        "news", "samachar", "khabar", "ghanta", "taas", "abp ananda", "aaj tak", "times now", "wion",
        "ndtv", "republic", "tv9", "ntv", "tv5", "abn", "sakshi", "v6", "majha", "lokmat", "asmita",
        "kalak", "otv", "kalinga", "prag", "dy365", "thanthi", "puthiya thalaimurai", "sansad",
        "lok sabha", "rajya sabha", "cnbc", "et now", "mirror now", "india today", "24x7",
        "bharatvarsh", "business", "awaaz", "kolkata tv", "calcutta news", "somoy", "jamuna",
        "ekattor", "dbc", "independent tv", "channel 24", "al jazeera", "bbc world", "cnn", "sky news",
        "france 24", "dw", "euronews", "headlines", "breaking", "polimer", "public tv", "suvarna news",
        "saam tv", "lokshahi", "ibc24", "zee hindustan", "news live", "pratidin", "reporter tv",
        "media one", "janam", "legislative", "parliament", "weather",
    ],
    "Movies": [
        "movie", "cinema", "cine", "film", "flix", "pix", "max", "gold", "talkies", "picture",
        "cineplex", "action", "hbo", "cinemax", "mn+", "utv", "jalsha movies", "ktv", "classic",
        "anmol", "filmy", "bollywood", "hollywood", "dhamaka", "thirai", "cinemalu", "box office",
        "manoranjan", "b4u", "goldmines", "zee bollywood", "showbox",
    ],
    "Documentary": [
        "documentary", "discovery", "nat geo", "national geographic", "history", "animal planet",
        "tlc", "travel", "travelxp", "nature", "science", "wild", "fyi", "outdoor", "culture",
    ],
    "Educational": [
        "education", "educational", "learning", "gyan", "vidya", "swayam", "shiksha", "kisan",
        "evidya", "study", "school", "university", "ncert", "dd bharati",
    ],
    "Entertainment": [
        "entertainment", "general", "series", "serial", "lifestyle", "comedy", "family", "drama",
        "star jalsha", "zee bangla", "colors", "star plus", "sony", "sab", "and tv", "star bharat",
        "sun tv", "vijay", "gemini", "star maa", "maa tv", "udaya", "asianet", "surya", "mazhavil",
        "flowers", "zee tv", "star pravah", "aakash aath", "ruposhi bangla", "enterr10", "dangal",
        "big magic", "shemaroo", "ishara", "sun bangla", "zee tamil", "zee telugu", "zee kannada",
        "zee marathi", "zee keralam", "zee sarthak", "tarang", "rengoni", "etv", "zee anmol",
        "star utsav", "rishtey", "sony pal", "atn bangla", "channel i", "ntv bangla", "maasranga",
        "deepto", "boishakhi", "desh tv", "cooking", "food", "shop", "reality", "kairali", "amrita",
        "kasturi", "zee yuva", "sony marathi", "colors super", "pitaara", "sidharth", "alankar",
        "manjari", "khushboo", "sahara one", "sony wah", "colors rishtey", "zee cafe", "comedy central",
    ],
}
GENRE_PRIORITY = ["Kids", "Devotional", "Music", "Sports", "News", "Movies", "Documentary",
                  "Educational", "Entertainment"]

_SCRIPTS = [  # (first, last, language): a channel name written in that script
    (0x0980, 0x09FF, "Bengali"), (0x0900, 0x097F, "Hindi"), (0x0B80, 0x0BFF, "Tamil"),
    (0x0C00, 0x0C7F, "Telugu"), (0x0C80, 0x0CFF, "Kannada"), (0x0D00, 0x0D7F, "Malayalam"),
    (0x0A80, 0x0AFF, "Gujarati"), (0x0A00, 0x0A7F, "Punjabi"), (0x0B00, 0x0B7F, "Odia"),
    (0x0600, 0x06FF, "Urdu"),
]

_HD = re.compile(r"(^|[^a-z0-9])(hd|sd|fhd|uhd|4k|live)(?![a-z0-9])")
_BRACKETS = re.compile(r"\(.*?\)|\[.*?\]")


def words(s: str | None) -> str:
    """Lower case; every run of non letters/digits becomes one space; padded with spaces."""
    if not s:
        return " "
    out, prev_space = [], True
    for ch in s.lower():
        if ch == "+":  # keep "mn+"
            out.append(ch)
            prev_space = False
        elif ch.isalpha() or ch.isnumeric():
            out.append(ch)
            prev_space = False
        elif not prev_space:
            out.append(" ")
            prev_space = True
    return " " + "".join(out).strip() + " "


def dup_key(name: str, country: str) -> str:
    """Same channel from different playlists -> same key (also in the app)."""
    n = (name or "").lower()
    n = _BRACKETS.sub(" ", n)
    n = _HD.sub(" ", n)
    n = "".join(ch for ch in n if ch.isalpha() or ch.isnumeric())
    return f"{n}|{(country or '').upper()}"


def _lang_word(raw: str | None, strict: bool) -> str | None:
    for p in words(raw).split():
        w = LANG_WORDS.get(p) or (None if strict else LANG_CODES.get(p))
        if w:
            return w
    return None


def _longest(text: str, table: dict, prefix: bool) -> str | None:
    """Key of the table whose pattern (whole word, or word start when [prefix]) is the longest hit."""
    best, best_len = None, 0
    for key, pats in table.items():
        for p in pats:
            needle = " " + p + ("" if prefix else " ")
            if len(p) > best_len and needle in text:
                best, best_len = key, len(p)
    return best


def _script(name: str) -> str | None:
    for ch in name or "":
        o = ord(ch)
        for a, b, lang in _SCRIPTS:
            if a <= o <= b:
                return lang
    return None


def language(name: str, tvg_language: str | None = None, group: str | None = None) -> str | None:
    return (_lang_word(tvg_language, False)
            or _longest(words(name), LANG_BRANDS, False)
            or _lang_word(group, True)
            or _lang_word(name, True)
            or _script(name))


def _genre_in(text: str) -> str | None:
    """A real genre word (news, movies, ...) beats an entertainment channel
    brand: "Asianet News" is News, "Zee Bangla Cinema" is Movies."""
    best, best_len = None, 0
    for g in GENRE_PRIORITY:
        if g == "Entertainment":
            continue
        for p in GENRE_WORDS[g]:
            if len(p) > best_len and (" " + p) in text:
                best, best_len = g, len(p)
    if best:
        return best
    for p in GENRE_WORDS["Entertainment"]:
        if (" " + p) in text:
            return "Entertainment"
    return None


def category(name: str, group: str | None = None, lang: str | None = None) -> str:
    """Genre from the group title, else the channel name."""
    g = _genre_in(words(group)) or _genre_in(words(name))
    if g:
        return g
    return "Entertainment" if lang and lang != "English" else "Other"
