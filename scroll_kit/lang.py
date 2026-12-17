# GENERATED — do not edit here.
# Source: base-images/shared/scroll_lang.py  sha256:68f19794b956fed7
# Change it there and run base-images/shared/sync.sh.

"""Language codes, one table for the services that need them.

Every source states a language differently — IA writes 639-2/B or a full English
name, Calibre writes 639-1 or 639-2 or the string "C", Anna's writes 639-1 — and
`books.language` is an ISO 639-3 array with a CHECK that only enforces "at least
three characters". So the check will happily accept `C`→`C` shaped junk if the
caller does not normalise, and two services normalising separately is how the
column ends up holding both `ger` and `deu` for the same book.

Extracted from ia-dl, which had it first and had it alone.
"""

from __future__ import annotations

__all__ = ["to_iso3", "ISO1_TO_ISO3", "ISO2B_TO_ISO3", "LANG_NAME_TO_ISO3"]

#: Values that are a language field being empty rather than a language.
_JUNK = frozenset({
    "c", "und", "unknown", "unk", "none", "null", "n/a", "xx", "zxx", "mul",
})

# ISO 639-2/B → ISO 639-3 for the codes that differ.
# IA uses 639-2/B (bibliographic); most are identical to 639-3 but ~20 differ.
ISO2B_TO_ISO3: dict[str, str] = {
    "alb": "sqi", "arm": "hye", "baq": "eus", "bur": "mya", "chi": "zho",
    "cze": "ces", "dut": "nld", "fre": "fra", "geo": "kat", "ger": "deu",
    "gre": "ell", "ice": "isl", "mac": "mkd", "mao": "mri", "may": "msa",
    "per": "fas", "rum": "ron", "slo": "slk", "tib": "bod", "wel": "cym",
}

# ISO 639-1 (2-letter) → ISO 639-3 (3-letter) — IA sometimes uses these too
ISO1_TO_ISO3: dict[str, str] = {
    "aa": "aar", "ab": "abk", "af": "afr", "ak": "aka", "am": "amh",
    "an": "arg", "ar": "ara", "as": "asm", "av": "ava", "ay": "aym",
    "az": "aze", "ba": "bak", "be": "bel", "bg": "bul", "bh": "bih",
    "bi": "bis", "bm": "bam", "bn": "ben", "bo": "bod", "br": "bre",
    "bs": "bos", "ca": "cat", "ce": "che", "ch": "cha", "co": "cos",
    "cr": "cre", "cs": "ces", "cu": "chu", "cv": "chv", "cy": "cym",
    "da": "dan", "de": "deu", "dv": "div", "dz": "dzo", "ee": "ewe",
    "el": "ell", "en": "eng", "eo": "epo", "es": "spa", "et": "est",
    "eu": "eus", "fa": "fas", "ff": "ful", "fi": "fin", "fj": "fij",
    "fo": "fao", "fr": "fra", "fy": "fry", "ga": "gle", "gd": "gla",
    "gl": "glg", "gn": "grn", "gu": "guj", "gv": "glv", "ha": "hau",
    "he": "heb", "hi": "hin", "ho": "hmo", "hr": "hrv", "ht": "hat",
    "hu": "hun", "hy": "hye", "hz": "her", "ia": "ina", "id": "ind",
    "ie": "ile", "ig": "ibo", "ii": "iii", "ik": "ipk", "io": "ido",
    "is": "isl", "it": "ita", "iu": "iku", "ja": "jpn", "jv": "jav",
    "ka": "kat", "kg": "kon", "ki": "kik", "kj": "kua", "kk": "kaz",
    "kl": "kal", "km": "khm", "kn": "kan", "ko": "kor", "kr": "kau",
    "ks": "kas", "ku": "kur", "kv": "kom", "kw": "cor", "ky": "kir",
    "la": "lat", "lb": "ltz", "lg": "lug", "li": "lim", "ln": "lin",
    "lo": "lao", "lt": "lit", "lu": "lub", "lv": "lav", "mg": "mlg",
    "mh": "mah", "mi": "mri", "mk": "mkd", "ml": "mal", "mn": "mon",
    "mr": "mar", "ms": "msa", "mt": "mlt", "my": "mya", "na": "nau",
    "nb": "nob", "nd": "nde", "ne": "nep", "ng": "ndo", "nl": "nld",
    "nn": "nno", "no": "nor", "nr": "nbl", "nv": "nav", "ny": "nya",
    "oc": "oci", "oj": "oji", "om": "orm", "or": "ori", "os": "oss",
    "pa": "pan", "pi": "pli", "pl": "pol", "ps": "pus", "pt": "por",
    "qu": "que", "rm": "roh", "rn": "run", "ro": "ron", "ru": "rus",
    "rw": "kin", "sa": "san", "sc": "srd", "sd": "snd", "se": "sme",
    "sg": "sag", "si": "sin", "sk": "slk", "sl": "slv", "sm": "smo",
    "sn": "sna", "so": "som", "sq": "sqi", "sr": "srp", "ss": "ssw",
    "st": "sot", "su": "sun", "sv": "swe", "sw": "swa", "ta": "tam",
    "te": "tel", "tg": "tgk", "th": "tha", "ti": "tir", "tk": "tuk",
    "tl": "tgl", "tn": "tsn", "to": "ton", "tr": "tur", "ts": "tso",
    "tt": "tat", "tw": "twi", "ty": "tah", "ug": "uig", "uk": "ukr",
    "ur": "urd", "uz": "uzb", "ve": "ven", "vi": "vie", "vo": "vol",
    "wa": "wln", "wo": "wol", "xh": "xho", "yi": "yid", "yo": "yor",
    "za": "zha", "zh": "zho", "zu": "zul",
}


# Full English language name → ISO 639-3.
# IA frequently uses these instead of codes (e.g. "Latin", "French", "English").
LANG_NAME_TO_ISO3: dict[str, str] = {
    "afrikaans": "afr", "albanian": "sqi", "amharic": "amh", "arabic": "ara",
    "armenian": "hye", "azerbaijani": "aze", "basque": "eus", "belarusian": "bel",
    "bengali": "ben", "bosnian": "bos", "breton": "bre", "bulgarian": "bul",
    "burmese": "mya", "catalan": "cat", "cebuano": "ceb", "cherokee": "chr",
    "chinese": "zho", "coptic": "cop", "croatian": "hrv", "czech": "ces",
    "danish": "dan", "dutch": "nld", "english": "eng", "esperanto": "epo",
    "estonian": "est", "faroese": "fao", "finnish": "fin", "french": "fra",
    "galician": "glg", "georgian": "kat", "german": "deu", "greek": "ell",
    "gujarati": "guj", "haitian": "hat", "hausa": "hau", "hebrew": "heb",
    "hindi": "hin", "hungarian": "hun", "icelandic": "isl", "indonesian": "ind",
    "interlingua": "ina", "irish": "gle", "italian": "ita", "japanese": "jpn",
    "javanese": "jav", "kannada": "kan", "kazakh": "kaz", "khmer": "khm",
    "korean": "kor", "kurdish": "kur", "lao": "lao", "latin": "lat",
    "latvian": "lav", "lithuanian": "lit", "luxembourgish": "ltz",
    "macedonian": "mkd", "malay": "msa", "malayalam": "mal", "maltese": "mlt",
    "maori": "mri", "marathi": "mar", "mongolian": "mon", "nepali": "nep",
    "norwegian": "nor", "occitan": "oci", "oriya": "ori", "panjabi": "pan",
    "pashto": "pus", "persian": "fas", "polish": "pol", "portuguese": "por",
    "punjabi": "pan", "romanian": "ron", "romansh": "roh", "russian": "rus",
    "sanskrit": "san", "scottish gaelic": "gla", "serbian": "srp", "sindhi": "snd",
    "sinhala": "sin", "sinhalese": "sin", "slovak": "slk", "slovenian": "slv",
    "somali": "som", "spanish": "spa", "sundanese": "sun", "swahili": "swa",
    "swedish": "swe", "tagalog": "tgl", "tamil": "tam", "tatar": "tat",
    "telugu": "tel", "thai": "tha", "tibetan": "bod", "tigrinya": "tir",
    "turkish": "tur", "turkmen": "tuk", "ukrainian": "ukr", "urdu": "urd",
    "uzbek": "uzb", "vietnamese": "vie", "welsh": "cym", "yiddish": "yid",
    "yoruba": "yor", "zulu": "zul",
    # Common IA variants
    "ancient greek": "grc", "middle english": "enm", "old english": "ang",
    "middle french": "frm", "old french": "fro", "classical greek": "grc",
    "modern greek": "ell",
}


def to_iso3(value: str | list[str] | None) -> list[str]:
    """Normalise whatever a source calls a language into ISO 639-3 codes.

    Accepts a code, a full English name, a comma- or semicolon-separated list,
    or an already-split list. Junk placeholders are dropped rather than passed
    through: a two-letter code that maps to nothing is dropped too, because the
    column's CHECK would reject it and take the whole write down with it.
    """
    if not value:
        return []
    parts = value if isinstance(value, list) else [value]
    result: list[str] = []
    for chunk in parts:
        if not chunk:
            continue
        for code in str(chunk).replace(";", ",").split(","):
            code = code.strip().lower()
            if not code or code in _JUNK:
                continue
            if code in LANG_NAME_TO_ISO3:
                out = LANG_NAME_TO_ISO3[code]
            elif len(code) == 2:
                out = ISO1_TO_ISO3.get(code, "")
            elif len(code) == 3:
                out = ISO2B_TO_ISO3.get(code, code)
            else:
                out = code if "-" not in code else code.split("-")[0]
                if len(out) == 2:
                    out = ISO1_TO_ISO3.get(out, "")
            if len(out) >= 3 and out not in result:
                result.append(out)
    return result
