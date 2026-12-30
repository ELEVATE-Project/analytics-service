#!/usr/bin/env python3
"""
Writes an English copy of Google Forms response sheets (CSV) using Bhashini (Dhruva) translation + transliteration.

Standalone script, not a pytest test: it calls the Bhashini API, so it only runs when you start it. Nothing in
`tests/` (and so nothing in CI) imports it. Standard library only.

The ORIGINAL sheets are never opened for writing. For `<name>.csv` it writes, next to it:
  `<name> - translated.csv`                         same rows; after every question column a column "<question> [English]"
                                                    holds the English text. The original cell stays untouched; the English
                                                    cell is blank when the original was already English. Native headers are
                                                    replaced by the matching English header (the native text is in the audit).
  `_translation_audit/<name> - audit.csv`            one row per changed / flagged cell: original, English, method, status
A file already ending in " - translated.csv" is skipped as an input. An existing output is not overwritten without --force.
The audit files hold the respondents' original text: keep the data folders and the cache out of git.

What it does to a cell (the column Timestamp, Language and "Column N" are never touched):
  KNOWN bilingual option "English/ native"    -> the English part is kept as is (no API call), e.g. "No/ಇಲ್ಲ" -> "No"
                                                 (the native part is one of OPTION_OVERRIDES; any other bilingual cell is translated whole)
  native script only / mixed native + Latin  -> translation (src = the script; Devanagari: the row's / file's language,
                                                 Hindi by default; Bengali script: Assamese when the language says so)
  state / district columns, native script    -> transliteration (a name is spelled, not translated)
  Latin text that is Romanized Indic         -> transliteration Latin -> native, then translation native -> English
                                                 ("strong" signal: common Hindi / Marathi / Kannada / Telugu function words;
                                                 "weak" signal: mostly non-English words. A weak cell is converted too, but
                                                 kept as the original when the result is nearly identical to it, which means
                                                 it was English; every weak cell is marked "needs review". --no-weak skips them)
                                                 Emails and URLs are never treated as Romanized text.
  English text                               -> unchanged
Headers: a header in native script (or bilingual "English + native") is translated and aligned, in question order, to the
headers of the persona's English-launch sheet, and replaced by that exact English header when the match is close enough.

Modes:
  classify : local only, no network and no token. Counts cells, headers and Romanized candidates per file.
  smoke    : about 15 calls with made-up sentences (no respondent data) to prove the token, the languages and the parsing.
  run      : the real work (needs the token).

The token is read from the environment variable BHASHINI_TOKEN, or --token-file PATH (first line), or the Authorization
header of a Postman export (--token-from-postman PATH). It is only sent as the Authorization header; never printed.

  python3 tools/translate_gforms_csv.py --mode classify --in-dir 1MV-V1-GF-Responses --in-dir 1MV-V2-GF-Responses
  export BHASHINI_TOKEN=<token>
  python3 tools/translate_gforms_csv.py --mode smoke
  python3 tools/translate_gforms_csv.py --mode run --in-dir 1MV-V2-GF-Responses

Exit code: 0 ok, 1 some cells could not be translated (left as the original, status=error in the audit), 2 setup problem.
"""
import argparse
import collections
import csv
import difflib
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

csv.field_size_limit(10 ** 9)

PIPELINE_URL = "https://dhruva-api.bhashini.gov.in/services/inference/pipeline"
TRANSLATION_SERVICE = "bhashini/bodhan/Indic-trans-v4"
TRANSLITERATION_SERVICE = "ai4bharat/indicxlit--cpu-fsv2"
OUT_SUFFIX = " - translated"
ENGLISH_SUFFIX = " [English]"
AUDIT_DIR = "_translation_audit"
DEFAULT_CACHE = Path.home() / ".cache" / "1mv_bhashini_cache.json"

# Unicode block -> script name
SCRIPT_BLOCKS = [
    ("kn", 0x0C80, 0x0CFF), ("te", 0x0C00, 0x0C7F), ("or", 0x0B00, 0x0B7F), ("deva", 0x0900, 0x097F),
    ("beng", 0x0980, 0x09FF), ("pa", 0x0A00, 0x0A7F), ("gu", 0x0A80, 0x0AFF), ("ta", 0x0B80, 0x0BFF),
    ("ml", 0x0D00, 0x0D7F),
]
LANG_NAMES = {"hindi": "hi", "kannada": "kn", "marathi": "mr", "telugu": "te", "odia": "or", "odiya": "or", "oriya": "or",
              "gujarati": "gu", "tamil": "ta", "assamese": "as", "punjabi": "pa", "bengali": "bn", "malayalam": "ml",
              "english": "en"}
FILE_LANG_HINTS = [("kannada", "kn"), ("karnataka", "kn"), ("mysore", "kn"), ("hindi", "hi"), ("tamil", "ta"),
                   ("odiya", "or"), ("telugu", "te"), ("assamese", "as"), ("punjabi", "pa"), ("marathi", "mr")]
UNTOUCHED_HEADERS = {"timestamp", "language", "email address"}
LOCATION_WORDS = ("state", "district")

# Romanized Indic function words (lower case). Words that are also common English are left out on purpose.
ROMAN_MARKERS = {
    "hi": set("hai hain tha thi nahi nahin nhi kya ke ko ka ki aur mein mai hum humare hamare bahut accha acha achha acchi "
              "acche ache bache bacche bachhe samajh rojgar shikshak parivar jaruri zaruri jarurat mehnat sapne sapna rahe mile milna "
              "dena dene lena sakein unko unhe chahiye chahie karna karne kar sakte sakta sakti hona hota hoga wale wala wali lekin sab bacho bachon "
              "bachhon baccho padhai padhne shiksha mera meri mere apne apna unke unka bhi se liye kyunki jyada zyada "
              "thoda kuch koi sath sabhi jaise tarah ho hota hote bacchon school_ke paise paisa kaam naukri".split()),
    "mr": set("ahe aahe aahet mhanje kay pan ani mule mulanna shala shikshan pahije khup changle majhe maza tyala".split()),
    "kn": set("illa ide beku madi madabeku alli andre ond ondu hogi aagi annu mattu yenu nanna namma kalisu shaale maga "
              "makkalu chennagi chennagide tumba aaguva idhe ittu".split()),
    "te": set("ledu undi kavali cheyyali mariyu naaku naa meeru unnayi chala baaga pillalu bidda biddalu badi vidya anni cheyyadam "
              "manchi undali nerchukovali chaduvu alochana alochanalu nirnayaalu ishtam vaalla vallu kani ekkuva andaritho "
              "ippudu inka kuda nerpinchali andinchali ayina chestam telidu valla entha duram thelsina tharuvatha padutham "
              "saduvutharu unte cheseyyali jeevitham kosam idhi edhayina manam ekkada pampista saduvali bayapadithe".split()),
}
WORD_RE = re.compile(r"[A-Za-z]+")


def script_of(ch: str) -> Optional[str]:
    o = ord(ch)
    for name, lo, hi in SCRIPT_BLOCKS:
        if lo <= o <= hi:
            return name
    return None


def scripts_in(text: str) -> "collections.Counter[str]":
    c: "collections.Counter[str]" = collections.Counter()
    for ch in text:
        s = script_of(ch)
        if s is not None:
            c[s] += 1
    return c


def has_latin(text: str) -> bool:
    return any(ch.isascii() and ch.isalpha() for ch in text)


def load_english_words() -> set:
    """The word list of the service itself (the same file the translation step uses), so the result does not depend on the machine."""
    import gzip
    path = Path(__file__).resolve().parents[1] / "app" / "services" / "translation" / "data" / "english_words.txt.gz"
    if not path.exists():
        raise SystemExit(f"English word list not found: {path} (Romanized text cannot be told from English without it)")
    with gzip.open(path, "rt", encoding="ascii", errors="ignore") as handle:
        return {w.strip().lower() for w in handle if w.strip()}


ENGLISH = load_english_words()


def romanized_signal(text: str) -> Tuple[str, Optional[str]]:
    """('strong'|'weak'|'none', best language) for a Latin-only text."""
    low = text.lower()
    if "@" in low or "http" in low or "www." in low:
        return "none", None
    words = [w.lower() for w in WORD_RE.findall(text)]
    if len(words) == 0:
        return "none", None
    hits = {lang: sum(1 for w in words if w in ms) for lang, ms in ROMAN_MARKERS.items()}
    best, n = max(hits.items(), key=lambda kv: kv[1])
    if n >= 2 or (n >= 1 and n / len(words) >= 0.3):
        return "strong", best
    if ENGLISH and len(words) >= 3:
        unknown = sum(1 for w in words if len(w) > 2 and w not in ENGLISH)
        if unknown / len(words) >= 0.6:
            return "weak", None
    return "none", None


def bilingual_english(text: str) -> Optional[str]:
    """The English part of a text with the shape "English / native" (a slash form only; "School में शिक्षक नहीं हैं" has no
    slash and is free text); None when it does not have that shape."""
    t = text.strip()
    if "/" not in t:
        return None
    left, right = t.split("/", 1)
    if has_latin(left) and not scripts_in(left) and scripts_in(right) and not has_latin(right):
        return left.strip()
    return None


def known_bilingual_english(text: str, lang: Optional[str]) -> Optional[str]:
    """The English part of a bilingual option when the option is a KNOWN one (the native part is one of OPTION_OVERRIDES and its
    English is the English part: "No/ಇಲ್ಲ"), else None and the cell is translated whole, so that nothing of the native part is
    lost ("School / में शिक्षक नहीं हैं" has the shape, but says more than "School")."""
    english = bilingual_english(text)
    if english is None:
        return None
    native = text.strip().split("/", 1)[1].strip().rstrip(".").strip()
    known = OPTION_OVERRIDES.get(native)
    if known is None or " ".join(known.casefold().split()) != " ".join(english.casefold().split()).strip(" .,;:"):
        return None
    return english


# Single-word option labels that machine translation gets wrong or awkward. Only words checked by hand.
OPTION_OVERRIDES = {
    "पुरुष": "Male", "महिला": "Female", "स्त्री": "Female", "हाँ": "Yes", "हां": "Yes", "नहीं": "No", "होय": "Yes", "नाही": "No",
    "ಪುರುಷ": "Male", "ಮಹಿಳೆ": "Female", "ಗಂಡು": "Male", "ಹೆಣ್ಣು": "Female", "ಹೌದು": "Yes", "ಇಲ್ಲ": "No",
}


def tidy_short(original: str, english: str) -> Tuple[str, bool]:
    """Fixes the known awkward output of short option labels. Returns (text, changed)."""
    key = original.strip().rstrip(".").strip()
    if key in OPTION_OVERRIDES:
        return OPTION_OVERRIDES[key], OPTION_OVERRIDES[key] != english
    words = english.split()
    if len(original.strip()) <= 40 and 0 < len(words) <= 3 and words[0].lower() in ("the", "a"):
        rest = " ".join(words[1:])
        if rest:
            return rest[0].upper() + rest[1:], True
    return english, False


def row_language(value: str) -> Optional[str]:
    code = LANG_NAMES.get(value.strip().lower())
    return None if code in (None, "en") else code


def file_language(name: str) -> Optional[str]:
    low = name.lower()
    for hint, code in FILE_LANG_HINTS:
        if hint in low:
            return code
    return None


def native_source(script: str, lang: Optional[str]) -> str:
    if script == "deva":
        return lang if lang in ("hi", "mr") else "hi"
    if script == "beng":
        return lang if lang in ("as", "bn") else "bn"
    return script


def persona_of(name: str) -> Optional[str]:
    low = name.lower()
    for key, word in (("youth", "youth"), ("parents", "parent"), ("general", "general public")):
        if word in low:
            return key
    return None


# ------------------------------------------------------------------------------------------------ Bhashini client

class BhashiniError(Exception):
    pass


class Bhashini:
    def __init__(self, token: str, url: str = PIPELINE_URL, timeout: int = 90, pause: float = 0.3, retries: int = 3):
        self._token = token
        self._url = url
        self._timeout = timeout
        self._pause = pause
        self._retries = retries
        self.calls = 0

    def _post(self, task: Dict[str, Any], texts: Sequence[str]) -> Dict[str, Any]:
        body = json.dumps({"pipelineTasks": [task], "inputData": {"input": [{"source": t} for t in texts]}}).encode("utf-8")
        last = "no attempt"
        for attempt in range(self._retries):
            req = urllib.request.Request(self._url, data=body, method="POST", headers={
                "accept": "*/*", "content-type": "application/json", "Authorization": self._token})
            try:
                time.sleep(self._pause)
                self.calls += 1
                with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                    raw_body = resp.read()
                try:
                    return json.loads(raw_body.decode("utf-8"))
                except ValueError:            # not UTF-8 or not JSON (an HTML error page with HTTP 200)
                    last = "the response is not valid JSON"
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:300]
                last = f"HTTP {exc.code}: {detail}"
                if exc.code in (400, 401, 403, 404, 422):
                    raise BhashiniError(last)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = f"network: {exc}"
            time.sleep(2 ** attempt)
        raise BhashiniError(last)

    @staticmethod
    def _outputs(resp: Dict[str, Any], expected: int) -> List[str]:
        try:
            out = resp["pipelineResponse"][0]["output"]
        except (KeyError, IndexError, TypeError):
            raise BhashiniError(f"unexpected response shape: {json.dumps(resp)[:300]}")
        if not isinstance(out, list):
            raise BhashiniError(f"unexpected response shape: output is not a list: {json.dumps(resp)[:300]}")
        results = []
        for item in out:
            if not isinstance(item, dict):
                raise BhashiniError(f"output item is not an object: {json.dumps(item)[:200]}")
            target = item.get("target")
            if isinstance(target, list):
                target = target[0] if target else None
            if not isinstance(target, str) or target.strip() == "":
                # an empty text is no translation: it must not be cached as one
                raise BhashiniError(f"output item without a text target: {json.dumps(item)[:200]}")
            results.append(target)
        if len(results) != expected:
            raise BhashiniError(f"asked for {expected} outputs, got {len(results)}")
        return results

    def translate(self, texts: Sequence[str], src: str, tgt: str = "en") -> List[str]:
        task = {"taskType": "translation", "config": {"language": {"sourceLanguage": src, "targetLanguage": tgt},
                                                      "serviceId": TRANSLATION_SERVICE}}
        return self._outputs(self._post(task, texts), len(texts))

    def transliterate(self, texts: Sequence[str], src: str, tgt: str) -> List[str]:
        task = {"taskType": "transliteration", "config": {"language": {"sourceLanguage": src, "targetLanguage": tgt},
                                                          "serviceId": TRANSLITERATION_SERVICE}}
        return self._outputs(self._post(task, texts), len(texts))


def read_token(args: argparse.Namespace) -> str:
    if args.token_file:
        lines = [ln.strip() for ln in Path(args.token_file).read_text().splitlines() if ln.strip()]
        for ln in lines:
            if ln.lower().startswith("value:"):
                return ln.split(":", 1)[1].strip()
        return lines[0]
    if args.token_from_postman:
        data = json.loads(Path(args.token_from_postman).read_text(encoding="utf-8"))
        for item in data.get("item", []):
            for h in item.get("request", {}).get("header", []):
                if h.get("key", "").lower() == "authorization" and h.get("value"):
                    return h["value"].strip()
        raise SystemExit("no Authorization header found in the Postman export")
    token = os.environ.get("BHASHINI_TOKEN", "").strip()
    if len(token) == 0:
        raise SystemExit("set BHASHINI_TOKEN, or pass --token-file / --token-from-postman")
    return token


# ------------------------------------------------------------------------------------------------ cache

class Cache:
    def __init__(self, path: Path):
        self._path = path
        self._data: Dict[str, str] = {}
        if path.exists():
            self._data = json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def key(mode: str, src: str, tgt: str, text: str) -> str:
        return f"{mode}|{src}|{tgt}|{hashlib.sha256(text.encode('utf-8')).hexdigest()}"

    def get(self, k: str) -> Optional[str]:
        return self._data.get(k)

    def put(self, k: str, v: str) -> None:
        self._data[k] = v

    def save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._path)


# ------------------------------------------------------------------------------------------------ planning one file

class Plan:
    """What to do for one CSV: header handling and one action per cell."""

    def __init__(self, path: Path, header: List[str], rows: List[List[str]]):
        self.path = path
        self.header = header
        self.rows = rows
        self.lang_col = next((i for i, h in enumerate(header) if h.strip().lower() == "language"), None)
        self.file_lang = file_language(path.name)
        self.skip_cols = {i for i, h in enumerate(header) if h.strip().lower() in UNTOUCHED_HEADERS
                          or re.fullmatch(r"column \d+", h.strip().lower())}
        self.native_header = [i for i, h in enumerate(header) if i not in self.skip_cols and scripts_in(h)]
        # cell actions: (row index, col index) -> (mode, src, tgt, text, kind)
        self.actions: Dict[Tuple[int, int], Tuple[str, str, str, str, str]] = {}
        self.stats: "collections.Counter[str]" = collections.Counter()
        self.weak: List[Tuple[int, int, str, str]] = []
        self.direct: Dict[Tuple[int, int], str] = {}     # bilingual options: the English part, no API call

    def english_part(self, h: str) -> str:
        """The header with native-script text and the joining slash removed (for bilingual headers)."""
        kept = "".join(ch for ch in h if script_of(ch) is None)
        return re.sub(r"\s*/\s*$", "", re.sub(r"\s+", " ", kept)).strip()

    def is_location(self, col: int, resolved: Dict[int, str]) -> bool:
        h = resolved.get(col, self.header[col]).lower()
        return any(w in h for w in LOCATION_WORDS)

    def plan_cells(self, resolved_headers: Dict[int, str], include_weak: bool) -> None:
        for r, row in enumerate(self.rows):
            rl = row_language(row[self.lang_col]) if self.lang_col is not None and self.lang_col < len(row) else None
            lang = rl or self.file_lang
            for c, cell in enumerate(row):
                if c in self.skip_cols or len(cell.strip()) == 0:
                    continue
                sc = scripts_in(cell)
                if sc:
                    # a place name keeps its English half by the shape alone; any other cell only when the option is a known one
                    english = bilingual_english(cell) if self.is_location(c, resolved_headers) else known_bilingual_english(cell, lang)
                    if english is not None:
                        self.direct[(r, c)] = english
                        self.stats["bilingual_option"] += 1
                        continue
                    dominant = sc.most_common(1)[0][0]
                    src = native_source(dominant, lang)
                    if self.is_location(c, resolved_headers):
                        if "district" in resolved_headers.get(c, self.header[c]).lower():
                            self.actions[(r, c)] = ("transliterate", src, "en", cell, "native_location")
                        else:
                            self.actions[(r, c)] = ("translate", src, "en", cell, "native_location")
                        self.stats["native_location"] += 1
                    else:
                        kind = "mixed" if has_latin(cell) else "native"
                        self.actions[(r, c)] = ("translate", src, "en", cell, kind)
                        self.stats[kind] += 1
                    continue
                if self.is_location(c, resolved_headers):
                    self.stats["latin_location_kept"] += 1
                    continue
                signal, best = romanized_signal(cell)
                if signal == "none":
                    self.stats["english"] += 1
                    continue
                # the words decide the language; the row's / file's language only when the words do not say
                src = best if best is not None else (lang if lang in ROMAN_MARKERS else None)
                if signal == "strong":
                    self.actions[(r, c)] = ("romanized", src or "hi", "en", cell, "romanized_strong")
                    self.stats["romanized_strong"] += 1
                elif src is None:
                    # an unknown language would be guessed: not converted, listed for review
                    self.stats["romanized_weak"] += 1
                    self.weak.append((r, c, cell, "not converted (Romanized text of unknown language)"))
                elif include_weak:
                    self.stats["romanized_weak"] += 1
                    self.actions[(r, c)] = ("romanized", src, "en", cell, "romanized_weak")
                else:
                    self.stats["romanized_weak"] += 1
                    self.weak.append((r, c, cell, "not converted (--no-weak)"))


def read_csv(path: Path) -> Tuple[List[str], List[List[str]]]:
    with path.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    if not rows:
        raise SystemExit(f"{path} is empty")
    width = len(rows[0])
    return rows[0], [r + [""] * (width - len(r)) if len(r) < width else r for r in rows[1:]]


def input_files(dirs: Sequence[str]) -> List[Path]:
    files: List[Path] = []
    for d in dirs:
        files += [p for p in sorted(Path(d).glob("*.csv")) if not p.stem.endswith(OUT_SUFFIX)]
    return files


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", re.sub(r"\s+", " ", s.lower())).strip()


def align_headers(translated: Dict[int, str], targets: List[str], threshold: float = 0.45) -> Dict[int, Tuple[str, float]]:
    """Order-preserving alignment of translated headers to target headers (maximises the summed similarity)."""
    cols = sorted(translated)
    n, m = len(cols), len(targets)
    sim = [[difflib.SequenceMatcher(None, norm(translated[cols[i]]), norm(targets[j])).ratio() for j in range(m)] for i in range(n)]
    best = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            gain = sim[i - 1][j - 1] if sim[i - 1][j - 1] >= threshold else -1.0
            best[i][j] = max(best[i - 1][j], best[i][j - 1], best[i - 1][j - 1] + (gain if gain > 0 else 0.0))
    out: Dict[int, Tuple[str, float]] = {}
    i, j = n, m
    while i > 0 and j > 0:
        gain = sim[i - 1][j - 1]
        if gain >= threshold and abs(best[i][j] - (best[i - 1][j - 1] + gain)) < 1e-9:
            out[cols[i - 1]] = (targets[j - 1], gain)
            i, j = i - 1, j - 1
        elif best[i][j] == best[i - 1][j]:
            i -= 1
        else:
            j -= 1
    return out


def find_target_headers(path: Path) -> Optional[List[str]]:
    persona = persona_of(path.name)
    wanted = {"youth": "youth (english launch)", "parents": "parents (english launch)",
              "general": "general public (english launch)"}.get(persona or "")
    if wanted is None:
        return None
    for p in path.parent.glob("*.csv"):
        if wanted in p.name.lower() and not p.stem.endswith(OUT_SUFFIX):
            return read_csv(p)[0]
    return None


# ------------------------------------------------------------------------------------------------ modes

def mode_classify(files: List[Path], include_weak: bool, show: int) -> int:
    total: "collections.Counter[str]" = collections.Counter()
    jobs: set = set()
    print(f"{'file':64s} rows  hdr_native  bilingual  native  mixed  loc  roman_strong  roman_weak")
    for f in files:
        header, rows = read_csv(f)
        plan = Plan(f, header, rows)
        resolved = {c: plan.english_part(header[c]) for c in plan.native_header if len(plan.english_part(header[c])) >= 15}
        resolved.update({c: header[c] for c in range(len(header)) if c not in plan.native_header})
        plan.plan_cells(resolved, include_weak)
        s = plan.stats
        print(f"{f.name[:64]:64s} {len(rows):4d} {len(plan.native_header):10d} {s['bilingual_option']:10d} {s['native']:7d} {s['mixed']:6d} "
              f"{s['native_location']:4d} {s['romanized_strong']:13d} {s['romanized_weak']:11d}")
        total.update(s)
        total["hdr_native"] += len(plan.native_header)
        for (_r, _c), (mode, src, tgt, text, _k) in plan.actions.items():
            jobs.add((mode, src, text))
        if show > 0:
            for r, c, text, _reason in plan.weak[:show]:
                print(f"    weak sample r{r + 2} c{c}: {text[:50]!r}")
    chars = sum(len(t) for _m, _s, t in jobs)
    print(f"\nunique API jobs (cells) {len(jobs)}, characters {chars}; totals {dict(total)}")
    return 0


SMOKE = [
    ("hi", "मुझे पढ़ाई अच्छी लगती है"), ("mr", "मला शाळा आवडते"), ("kn", "ನನಗೆ ಶಾಲೆ ಇಷ್ಟ"), ("te", "నాకు పాఠశాల ఇష్టం"),
    ("or", "ମୋତେ ସ୍କୁଲ ଭଲ ଲାଗେ"), ("gu", "મને શાળા ગમે છે"), ("as", "মোৰ স্কুল ভাল লাগে"), ("ta", "எனக்கு பள்ளி பிடிக்கும்"),
]


def mode_smoke(client: Bhashini) -> int:
    bad = 0
    print("translation (native -> en), made-up sentences")
    for lang, text in SMOKE:
        try:
            print(f"  {lang}: ok  -> {client.translate([text], lang)[0]!r}")
        except BhashiniError as exc:
            bad += 1
            print(f"  {lang}: FAILED {exc}")
    print("transliteration")
    for lang, text in (("hi", "शिवहर जिला"), ("kn", "ಮೈಸೂರು"), ("te", "హైదరాబాద్"), ("or", "ଭୁବନେଶ୍ୱର")):
        try:
            print(f"  {lang}->en: ok -> {client.transliterate([text], lang, 'en')[0]!r}")
        except BhashiniError as exc:
            bad += 1
            print(f"  {lang}->en: FAILED {exc}")
    for lang, text in (("hi", "Ham log santusht nahin hain"), ("kn", "Nanage shaale ishta illa")):
        try:
            native = client.transliterate([text], "en", lang)[0]
            english = client.translate([native], lang)[0]
            print(f"  roman {lang}: ok -> {native!r} -> {english!r}")
        except BhashiniError as exc:
            bad += 1
            print(f"  roman {lang}: FAILED {exc}")
    print(f"\n{bad} failed call(s) of {client.calls}")
    return 1 if bad else 0


def resolve_jobs(client: Bhashini, cache: Cache, jobs: Dict[Tuple[str, str, str, str], None], batch: int,
                 errors: Dict[str, str]) -> None:
    """jobs: (mode, src, tgt, text). Fills the cache; failed texts are recorded in `errors` by cache key."""
    pending = [j for j in jobs if cache.get(Cache.key(j[0], j[1], j[2], j[3])) is None]
    groups: Dict[Tuple[str, str, str], List[str]] = collections.defaultdict(list)
    for mode, src, tgt, text in pending:
        groups[(mode, src, tgt)].append(text)
    done = 0
    for (mode, src, tgt), texts in sorted(groups.items()):
        for i in range(0, len(texts), batch):
            chunk = texts[i:i + batch]
            try:
                outs = _call(client, mode, src, tgt, chunk)
            except BhashiniError:
                outs = []
                for t in chunk:
                    try:
                        outs.append(_call(client, mode, src, tgt, [t])[0])
                    except BhashiniError as exc:
                        outs.append(None)
                        errors[Cache.key(mode, src, tgt, t)] = str(exc)[:200]
            for t, o in zip(chunk, outs):
                if o is not None:
                    cache.put(Cache.key(mode, src, tgt, t), o)
            cache.save()
            done += len(chunk)
            print(f"  {mode} {src}->{tgt}: {done}/{len(pending)} texts done", flush=True)


def _call(client: Bhashini, mode: str, src: str, tgt: str, texts: List[str]) -> List[str]:
    if mode == "translate":
        return client.translate(texts, src, tgt)
    if mode == "transliterate":
        return client.transliterate(texts, src, tgt)
    # romanized: Latin -> native script, then native -> English
    native = client.transliterate(texts, "en", src)
    return client.translate(native, src, tgt)


def clean_location(text: str) -> str:
    return " ".join(w.capitalize() for w in text.strip().split())


def mode_run(files: List[Path], client: Bhashini, cache: Cache, args: argparse.Namespace) -> int:
    plans: List[Plan] = []
    for f in files:
        header, rows = read_csv(f)
        plans.append(Plan(f, header, rows))
    # 1. headers: bilingual -> English part; pure native -> translate, then align to the English-launch headers
    header_jobs: Dict[Tuple[str, str, str, str], None] = {}
    for p in plans:
        for c in p.native_header:
            if len(p.english_part(p.header[c])) < 15:
                header_jobs[("translate", native_source(scripts_in(p.header[c]).most_common(1)[0][0], p.file_lang), "en", p.header[c].strip())] = None
    errors: Dict[str, str] = {}
    print(f"headers: {len(header_jobs)} native header texts")
    resolve_jobs(client, cache, header_jobs, args.batch, errors)
    resolved_by_file: Dict[Path, Dict[int, str]] = {}
    header_notes: Dict[Path, Dict[int, str]] = {}
    header_errors: Dict[Tuple[Path, int], str] = {}        # (file, column) -> why the native header could not be translated
    for p in plans:
        translated: Dict[int, str] = {}
        for c in p.native_header:
            eng = p.english_part(p.header[c])
            if len(eng) >= 15:
                translated[c] = eng
            else:
                src = native_source(scripts_in(p.header[c]).most_common(1)[0][0], p.file_lang)
                header_key = Cache.key("translate", src, "en", p.header[c].strip())
                t = cache.get(header_key)
                if t is None:
                    header_errors[(p.path, c)] = errors.get(header_key, "not resolved")
                translated[c] = t if t is not None else p.header[c]
        targets = find_target_headers(p.path)
        resolved = {c: p.header[c] for c in range(len(p.header)) if c not in p.native_header}
        notes: Dict[int, str] = {}
        matched = align_headers(translated, targets) if targets and translated else {}
        for c in p.native_header:
            if (p.path, c) in header_errors:
                resolved[c] = translated[c]          # the native header stays; the audit says so and the run counts it as failed
                notes[c] = "error: header translation failed (" + header_errors[(p.path, c)] + "); native header kept"
            elif c in matched:
                resolved[c] = matched[c][0]
                notes[c] = f"aligned to English-launch header (similarity {matched[c][1]:.2f})"
            else:
                resolved[c] = translated[c]
                notes[c] = "translated only, NOT matched to an English-launch header (review)"
        resolved_by_file[p.path] = resolved
        header_notes[p.path] = notes
        p.plan_cells(resolved, args.include_weak)
    # 2. cells
    cell_jobs: Dict[Tuple[str, str, str, str], None] = {}
    for p in plans:
        for (_r, _c), (mode, src, tgt, text, _k) in p.actions.items():
            cell_jobs[(mode, src, tgt, text)] = None
    print(f"cells: {len(cell_jobs)} unique texts to resolve (cache hits are skipped)")
    resolve_jobs(client, cache, cell_jobs, args.batch, errors)
    # 3. write
    failed = 0
    for p in plans:
        out = p.path.with_name(p.path.stem + OUT_SUFFIX + ".csv")
        audit_path = p.path.parent / AUDIT_DIR / f"{p.path.stem} - audit.csv"
        if (out.exists() or audit_path.exists()) and not args.force:
            print(f"SKIP {p.path.name}: {out.name} already exists (use --force to replace)")
            continue
        resolved = resolved_by_file[p.path]
        failed += sum(1 for note in header_notes[p.path].values() if note.startswith("error:"))
        new_header = [resolved.get(c, h) for c, h in enumerate(p.header)]
        audit: List[List[Any]] = []
        for c, note in header_notes[p.path].items():
            audit.append([0, c, "header", "header", "", p.header[c].strip(), new_header[c], note])
        english_rows = [[""] * len(p.header) for _ in p.rows]      # the English text per cell; blank = already English
        for (r, c), english in sorted(p.direct.items()):
            value = clean_location(english) if p.is_location(c, resolved) else english
            audit.append([r + 2, c, new_header[c], "bilingual_option", "english part kept", p.rows[r][c], value, "ok"])
            english_rows[r][c] = value
        for (r, c), (mode, src, tgt, text, kind) in sorted(p.actions.items()):
            k = Cache.key(mode, src, tgt, text)
            value = cache.get(k)
            if value is None:
                failed += 1
                audit.append([r + 2, c, new_header[c], kind, f"{mode} {src}->{tgt}", text, "", "error: " + errors.get(k, "not resolved")])
                continue
            status = "ok"
            if kind in ("native", "native_location") and len(text.strip()) <= 40:
                value, changed = tidy_short(text, value)
                if changed:
                    status = "ok (short label tidied)"
            if kind == "native_location":
                value = clean_location(value)
            elif kind == "romanized_weak":
                if difflib.SequenceMatcher(None, norm(text), norm(value)).ratio() >= 0.8:
                    audit.append([r + 2, c, new_header[c], kind, f"{mode} {src}->{tgt}", text, "", "kept original (result nearly identical, looks English)"])
                    continue
                status = "needs review"
            english_rows[r][c] = value
            audit.append([r + 2, c, new_header[c], kind, f"{mode} {src}->{tgt}", text, value, status])
        for r, c, text, reason in p.weak:
            audit.append([r + 2, c, new_header[c], "romanized_weak", "", text, "", reason])
        out.parent.mkdir(parents=True, exist_ok=True)
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            out_header: List[str] = []
            for c, h in enumerate(new_header):
                out_header.append(h)
                if c not in p.skip_cols:
                    out_header.append(h + ENGLISH_SUFFIX)
            w.writerow(out_header)
            for r, row in enumerate(p.rows):
                line: List[str] = []
                for c, cell in enumerate(row):
                    line.append(cell)
                    if c not in p.skip_cols:
                        line.append(english_rows[r][c])
                w.writerow(line)
        with audit_path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["sheet_row", "col_index", "column", "kind", "method", "original", "english", "status"])
            w.writerows(audit)
        print(f"wrote {out.name} ({len(p.rows)} rows, {len(p.actions)} cells translated)")
    print(f"\n{client.calls} API call(s); {failed} cell(s) or header(s) left as the original")
    return 1 if failed else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="English copy of Google Forms response CSVs via Bhashini")
    ap.add_argument("--mode", choices=["classify", "smoke", "run"], required=True)
    ap.add_argument("--in-dir", action="append", default=[], help="folder of CSVs (repeatable)")
    ap.add_argument("--no-weak", action="store_true", help="do not convert weak Romanized candidates (default: convert, mark needs review)")
    ap.add_argument("--show", type=int, default=0, help="classify: print this many weak samples per file")
    ap.add_argument("--batch", type=int, default=10, help="texts per API call")
    ap.add_argument("--pause", type=float, default=0.3, help="seconds between calls")
    ap.add_argument("--cache", default=str(DEFAULT_CACHE), help="translation cache (holds English text; keep out of git)")
    ap.add_argument("--force", action="store_true", help="replace an existing translated sheet")
    ap.add_argument("--token-file")
    ap.add_argument("--token-from-postman")
    args = ap.parse_args(argv)
    if args.mode != "smoke" and not args.in_dir:
        print("--in-dir is required", file=sys.stderr)
        return 2
    args.include_weak = not args.no_weak
    files = input_files(args.in_dir) if args.in_dir else []
    if args.mode == "classify":
        return mode_classify(files, args.include_weak, args.show)
    client = Bhashini(read_token(args), pause=args.pause)
    if args.mode == "smoke":
        return mode_smoke(client)
    return mode_run(files, client, Cache(Path(args.cache)), args)


if __name__ == "__main__":
    sys.exit(main())
