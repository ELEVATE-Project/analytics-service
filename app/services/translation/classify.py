"""
Local (no network) classification of one answer text, ported from the offline translate_gforms_csv tool.

Pure functions: script detection, bilingual options, the Romanized-Indic signal and the short-label tidy rules. The engine
(app/services/translation/engine.py) decides what to do with the result.
"""
import collections
import difflib
import gzip
import re
from pathlib import Path
from typing import AbstractSet, Callable, Collection, Counter, Dict, Mapping, Optional, Tuple

# Unicode block -> script name
SCRIPT_BLOCKS = (
    ("kn", 0x0C80, 0x0CFF), ("te", 0x0C00, 0x0C7F), ("or", 0x0B00, 0x0B7F), ("deva", 0x0900, 0x097F),
    ("beng", 0x0980, 0x09FF), ("pa", 0x0A00, 0x0A7F), ("gu", 0x0A80, 0x0AFF), ("ta", 0x0B80, 0x0BFF),
    ("ml", 0x0D00, 0x0D7F),
)

# The danda and the double danda sit in the Devanagari block but are the full stop of Odia, Bengali, Gujarati and others too:
# they say nothing about the script of the text.
_SHARED_PUNCTUATION = frozenset((0x0964, 0x0965))

SIGNAL_STRONG = "strong"
SIGNAL_WEAK = "weak"
SIGNAL_NONE = "none"

# Romanized Indic function words (lower case). Words that are also common English are left out on purpose (ache, mile, hum,
# pan, mule, kay, mai, ka, mere, ho ... collided with "back ache", "1 mile", "Pan card").
ROMAN_MARKERS: Dict[str, AbstractSet[str]] = {
    "hi": frozenset(
        "hai hain tha thi nahi nahin nhi kya ke ko ki aur mein humare hamare bahut accha acha achha acchi "
        "acche bache bacche bachhe samajh rojgar shikshak parivar jaruri zaruri jarurat mehnat sapne sapna rahe milna "
        "dena dene lena sakein unko unhe chahiye chahie karna karne kar sakte sakta sakti hona hota hoga wale wala wali lekin sab bacho bachon "
        "bachhon baccho padhai padhne shiksha mera meri apne apna unke unka bhi se liye kyunki jyada zyada "
        "thoda kuch koi sath sabhi jaise tarah hota hote bacchon paise paisa kaam naukri".split()),
    "mr": frozenset("ahe aahe aahet mhanje ani mulanna shala shikshan pahije khup changle majhe maza tyala".split()),
    "kn": frozenset(
        "illa ide beku madi madabeku alli andre ond ondu hogi aagi annu mattu yenu nanna namma kalisu shaale maga "
        "makkalu chennagi chennagide tumba aaguva idhe ittu".split()),
    "te": frozenset(
        "ledu undi kavali cheyyali mariyu naaku naa meeru unnayi chala baaga pillalu bidda biddalu badi vidya anni cheyyadam "
        "manchi undali nerchukovali chaduvu alochana alochanalu nirnayaalu ishtam vaalla vallu kani ekkuva andaritho "
        "ippudu inka kuda nerpinchali andinchali ayina chestam telidu valla entha duram thelsina tharuvatha padutham "
        "saduvutharu unte cheseyyali jeevitham kosam idhi edhayina manam ekkada pampista saduvali bayapadithe".split()),
}
WORD_RE = re.compile(r"[A-Za-z]+")

# A single marker hit counts as a strong signal on its own only for these words, which are not English in any reading
# (a one-word answer such as "Hum", "Pan" or "Kay" is English / a name, not Romanized Indic). Any other single hit
# needs a text of at least 2 words.
UNAMBIGUOUS_MARKERS = frozenset(
    "nahi nahin nhi hai hain kya aur bahut accha acha achha acchi acche illa ledu undi beku ahe aahe aahet".split())

# Single-word option labels that machine translation gets wrong or awkward. Only words checked by hand.
OPTION_OVERRIDES = {
    "पुरुष": "Male", "महिला": "Female", "स्त्री": "Female", "हाँ": "Yes", "हां": "Yes", "नहीं": "No", "होय": "Yes", "नाही": "No",
    "ಪುರುಷ": "Male", "ಮಹಿಳೆ": "Female", "ಗಂಡು": "Male", "ಹೆಣ್ಣು": "Female", "ಹೌದು": "Yes", "ಇಲ್ಲ": "No",
}

SHORT_LABEL_MAX_CHARS = 40
WEAK_SAME_AS_ORIGINAL_RATIO = 0.8

# "English / native" option form: the English part has at most this many words ...
BILINGUAL_MAX_ENGLISH_WORDS = 6
# ... and the native part is at most this many times as long as the English part (non-blank characters), but never
# stricter than BILINGUAL_MIN_NATIVE_CHARS: native scripts spend several code points per syllable ("No/ಇಲ್ಲ" is 2 vs 4), so
# a short label needs room; a long native sentence after a slash is free text, not an option label.
BILINGUAL_MAX_NATIVE_RATIO = 3
BILINGUAL_MIN_NATIVE_CHARS = 12
_WORDLIST_PATH = Path(__file__).parent / "data" / "english_words.txt.gz"


# ------------------------------------------------------------------------------------------------ English word list

def load_english_words() -> frozenset:
    """Reads the English word list shipped in the package (lower-case alphabetic words of /usr/share/dict/words, gzip)."""
    with gzip.open(_WORDLIST_PATH, "rt", encoding="ascii") as fh:
        return frozenset(line.strip() for line in fh if line.strip() != "")


_english_loader: Callable[[], Collection[str]] = load_english_words
_english_words: Optional[AbstractSet[str]] = None


def get_english_words() -> AbstractSet[str]:
    """The English word set, loaded once (lazily)."""
    global _english_words
    if _english_words is None:
        _english_words = frozenset(_english_loader())
    return _english_words


def set_english_words_loader(loader: Optional[Callable[[], Collection[str]]]) -> None:
    """Replaces how the word list is loaded (tests inject a tiny set); None restores the packaged list. Drops the cache."""
    global _english_loader, _english_words
    _english_loader = load_english_words if loader is None else loader
    _english_words = None


# ------------------------------------------------------------------------------------------------ scripts

def script_of(ch: str) -> Optional[str]:
    """The Indic script name of one character, or None."""
    o = ord(ch)
    if o in _SHARED_PUNCTUATION:
        return None
    for name, lo, hi in SCRIPT_BLOCKS:
        if lo <= o <= hi:
            return name
    return None


def scripts_in(text: str) -> Counter:
    """Count of the characters of each Indic script in the text."""
    c: Counter = collections.Counter()
    for ch in text:
        s = script_of(ch)
        if s is not None:
            c[s] += 1
    return c


def has_latin(text: str) -> bool:
    """True when the text holds at least one ASCII letter."""
    return any(ch.isascii() and ch.isalpha() for ch in text)


def normalise_language_hint(hint: Optional[str]) -> Optional[str]:
    """The submission's language code in lower case; None for no hint or English (English tells nothing about the source)."""
    if hint is None:
        return None
    code = hint.strip().lower()
    if code == "" or code == "en":
        return None
    return code


def native_source(script: str, hint: Optional[str]) -> str:
    """Bhashini source language of a script. Devanagari: Hindi or Marathi (hint decides, Hindi default); Bengali script:
    Bengali or Assamese (hint decides, Bengali default)."""
    if script == "deva":
        return hint if hint in ("hi", "mr") else "hi"
    if script == "beng":
        return hint if hint in ("as", "bn") else "bn"
    return script


# ------------------------------------------------------------------------------------------------ Romanized Indic

# (suffix, what to put back) of the regular English inflections: teachers, studies, schools' meetings, studied, making
_INFLECTIONS = (("ies", "y"), ("es", ""), ("s", ""), ("ings", ""), ("ings", "e"), ("ing", ""), ("ing", "e"), ("ed", ""), ("d", ""))


def _is_english_word(word: str, english: AbstractSet[str]) -> bool:
    """The word list holds base forms only: teachers, schools, exams, meetings, studies, studied and making are English too."""
    if word in english:
        return True
    return any(word.endswith(suffix) and len(word) > len(suffix) + 1 and word[:-len(suffix)] + back in english
               for suffix, back in _INFLECTIONS)


def romanized_signal(text: str, english_words: Optional[AbstractSet[str]] = None) -> Tuple[str, Optional[str]]:
    """(SIGNAL_STRONG | SIGNAL_WEAK | SIGNAL_NONE, language) for a Latin-only text.

    Strong: at least two function words of one language, or one function word making 30% of a text of at least 2 words, or a
    single-word text that is one of UNAMBIGUOUS_MARKERS; the language is returned.
    Weak: at least 60% of the words (3 or more words) are not English words; the language is None (the caller falls back to
    the row's language). Emails and URLs are never Romanized. With an empty word list no weak signal exists."""
    low = text.lower()
    if "@" in low or "http" in low or "www." in low:
        return SIGNAL_NONE, None
    words = [w.lower() for w in WORD_RE.findall(text)]
    if len(words) == 0:
        return SIGNAL_NONE, None
    hits = {lang: sum(1 for w in words if w in ms) for lang, ms in ROMAN_MARKERS.items()}
    best, n = max(hits.items(), key=lambda kv: kv[1])
    if n >= 2:
        return SIGNAL_STRONG, best
    if n == 1 and n / len(words) >= 0.3:
        hit = next(w for w in words if w in ROMAN_MARKERS[best])
        if len(words) >= 2 or hit in UNAMBIGUOUS_MARKERS:
            return SIGNAL_STRONG, best
    english = get_english_words() if english_words is None else english_words
    if len(english) > 0 and len(words) >= 3:
        unknown = sum(1 for w in words if len(w) > 2 and not _is_english_word(w, english))
        if unknown / len(words) >= 0.6:
            return SIGNAL_WEAK, None
    return SIGNAL_NONE, None


def roman_language(best: Optional[str], hint: Optional[str]) -> Optional[str]:
    """Language of a Romanized text: the marker words decide, the hint only when the words do not say. The hint counts only
    for languages that have a marker list (the detector was tuned on those)."""
    if best is not None:
        return best
    if hint in ROMAN_MARKERS:
        return hint
    return None


# ------------------------------------------------------------------------------------------------ options and labels

def _non_blank_len(text: str) -> int:
    return sum(1 for ch in text if not ch.isspace())


def bilingual_english(text: str) -> Optional[str]:
    """The English part of a bilingual option "English / native" such as "No/ಇಲ್ಲ"; None when it is not one.

    Only the slash form counts. Text without a slash ("I like teaching ಮಕ್ಕಳಿಗೆ ಕಲಿಸುವುದು ಇಷ್ಟ") is free text with a native half
    and must be translated, never cut down to its English words. Also free text: an English part of more than
    BILINGUAL_MAX_ENGLISH_WORDS words, or a native part longer than max(BILINGUAL_MAX_NATIVE_RATIO x the English part,
    BILINGUAL_MIN_NATIVE_CHARS) non-blank characters."""
    t = text.strip()
    if "/" not in t:
        return None
    left, right = t.split("/", 1)
    if not (has_latin(left) and len(scripts_in(left)) == 0 and len(scripts_in(right)) > 0 and not has_latin(right)):
        return None
    english = left.strip()
    if len(english.split()) > BILINGUAL_MAX_ENGLISH_WORDS:
        return None
    native_limit = max(BILINGUAL_MAX_NATIVE_RATIO * _non_blank_len(english), BILINGUAL_MIN_NATIVE_CHARS)
    if _non_blank_len(right) > native_limit:
        return None
    return english


def _label_key(text: str) -> str:
    """A label for comparison: case-folded, one space between words, no end punctuation."""
    return " ".join(text.casefold().split()).strip(" .,;:")


def known_bilingual_english(text: str, hint: Optional[str], option_dictionary: Mapping[str, Mapping[str, str]]) -> Optional[str]:
    """
    The English part of a bilingual option "English / native" when that option is KNOWN, else None (the answer is then
    translated whole, so no word of it is lost). Known: the text has the bilingual shape (`bilingual_english`) AND its native part
    is a label of the persona's `option_dictionary` for that language, or one of OPTION_OVERRIDES ("ಇಲ್ಲ", "ಹೌದು", "पुरुष" ...),
    whose English is the English part ("No/ಇಲ್ಲ" -> "No"). The shape alone does not tell that the two halves say the same:
    "School / में शिक्षक नहीं हैं" has the shape, and is a sentence with more in it than "School".
    """
    english = bilingual_english(text)
    if english is None:
        return None
    native = text.strip().split("/", 1)[1].strip()
    src = native_source(scripts_in(native).most_common(1)[0][0], hint)
    labels = {**OPTION_OVERRIDES, **option_dictionary.get(src, {})}
    known_english = labels.get(native.rstrip(".").strip())
    if known_english is None or _label_key(known_english) != _label_key(english):
        return None
    return english


def tidy_short(original: str, english: str) -> Tuple[str, bool]:
    """Fixes the known awkward output of short option labels. Returns (text, changed)."""
    key = original.strip().rstrip(".").strip()
    if key in OPTION_OVERRIDES:
        return OPTION_OVERRIDES[key], OPTION_OVERRIDES[key] != english
    words = english.split()
    # Only "the": "a" is part of the meaning of "A lot", "A little", "A few" (and "Little" says the opposite of "A little").
    if len(original.strip()) <= SHORT_LABEL_MAX_CHARS and 0 < len(words) <= 3 and words[0].lower() == "the":
        rest = " ".join(words[1:])
        if rest != "":
            return rest[0].upper() + rest[1:], True
    return english, False


_LOWER_WORD_START_RE = re.compile(r"(?:^|(?<=[(\-/]))[a-z]")


def clean_location(text: str) -> str:
    """
    Tidy-case of a state / district name: the first letter of each all-lower-case word is capitalised, also after a hyphen,
    a slash or an opening bracket (Bhashini transliteration comes back lower case). A word that already has a capital is left
    exactly as it is, so YSR, SPSR, NTR and Y.S.R. stay as typed.
    """
    words = []
    for word in text.strip().split():
        words.append(word if word != word.lower() else _LOWER_WORD_START_RE.sub(lambda m: m.group(0).upper(), word))
    return " ".join(words)


def normalise_for_compare(s: str) -> str:
    """Lower case, single spaces, only letters, digits and spaces."""
    return re.sub(r"[^a-z0-9 ]", "", re.sub(r"\s+", " ", s.lower())).strip()


def nearly_identical(original: str, converted: str) -> bool:
    """True when a weak Romanized conversion came back (almost) the same as the original: the text was English."""
    ratio = difflib.SequenceMatcher(None, normalise_for_compare(original), normalise_for_compare(converted)).ratio()
    return ratio >= WEAK_SAME_AS_ORIGINAL_RATIO
