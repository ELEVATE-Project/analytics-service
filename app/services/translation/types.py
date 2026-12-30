"""
Shared contract of the Google Forms translation step (docs/feedback-translation-plan.md).

Everything the engine (classification + TaaS calls), the Temporal step and the tests agree on lives here. No I/O.

Language codes are the Bhashini / ISO-639 codes: hi mr kn te or gu ta as pa bn ml, and en for English (or None when unknown).
"""
from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Protocol, Sequence

# --- what kind of text an answer is (AnswerResult.kind) -------------------------------------------------------------
KIND_ENGLISH = "english"                      # English / Latin text, nothing to do
KIND_BILINGUAL_OPTION = "bilingual_option"    # "No/ಇಲ್ಲ": the English part is used, no API call
KIND_DICTIONARY = "dictionary"                # native option label found in the config's option_dictionary, no API call
KIND_NATIVE = "native"                        # native script only
KIND_MIXED = "mixed"                          # native script and Latin letters together
KIND_NATIVE_LOCATION = "native_location"      # state / district question (config `location`), native script
KIND_ROMANIZED_STRONG = "romanized_strong"    # Romanized Indic with a clear signal (function words)
KIND_ROMANIZED_WEAK = "romanized_weak"        # Latin text that is mostly not English words, language from the row
KIND_ROMANIZED_UNKNOWN = "romanized_unknown"  # looks Romanized but the language cannot be told: never guessed
KIND_UNSUPPORTED_SCRIPT = "unsupported_script"  # letters of a script the step does not translate (Urdu, Chinese ...): finished as skipped, never taken for English

# --- outcome (AnswerResult.status) ----------------------------------------------------------------------------------
STATUS_OK = "ok"                    # finished; `translated` is the English text, or None when the answer needs none
STATUS_NEEDS_REVIEW = "needs_review"  # finished and stored, but a person should look (weak Romanized conversion)
STATUS_SKIPPED = "skipped"          # finished WITHOUT a translation on purpose (unknown-language Romanized text; a weak
                                    # conversion that came back nearly identical, i.e. the text was English)
STATUS_FAILED = "failed"            # not finished; retryable (service down, bad output after the retries)
FINISHED_STATUSES = (STATUS_OK, STATUS_NEEDS_REVIEW, STATUS_SKIPPED)

# --- why a call failed (AnswerResult.error_kind) ------------------------------------------------------------------------
ERROR_AUTH = "auth"              # HTTP 401 / 403: the token is wrong or expired. A setup problem, not the submission's fault.
ERROR_BAD_REQUEST = "bad_request"  # another 4xx for this text (too long, unsupported): deterministic, retrying the same text is futile.
                                 # The client raises it for the whole batch; the engine then isolates the failing text(s).
ERROR_SERVICE = "service"        # network, timeout, 5xx / 429 after the client's retries, malformed output: may work later
ERROR_EMPTY = "empty"            # the service answered with an empty text

# --- what the TaaS glossary did to an answer (AnswerResult.glossary, ConvertedText.glossary) -------------------------------
GLOSSARY_CORRECTED = "corrected"   # a wrong word of the model was replaced by the recorded English term (glossary mode "replace")
GLOSSARY_FLAGGED = "flagged"       # the text was left as the model wrote it, a recorded term needs a person's look
GLOSSARY_MODES = ("off", "flag", "replace")   # TranslationConfig.glossary; "off" is the default

# --- how it was converted (AnswerResult.method) -----------------------------------------------------------------------
METHOD_TRANSLATE = "translate"
METHOD_TRANSLITERATE = "transliterate"
METHOD_ROMANIZED = "romanized"        # Latin -> native script (transliteration), then native -> English (translation); one call
                                      # when the client has transliterate_translate (TaaS), else the two calls one after the other
METHOD_DICTIONARY = "dictionary"
METHOD_ENGLISH_PART = "english_part"

LOCATION_TRANSLATE = "translate"
LOCATION_TRANSLITERATE = "transliterate"
WEAK_CONVERT_CHECKED = "convert_checked"   # convert, keep the original when the result is nearly identical
WEAK_SKIP = "skip"                         # do not convert weak candidates (they are finished as `skipped`)


@dataclass(frozen=True)
class AnswerIn:
    """One answer row of a submission (feedbacks row with parent_id set)."""
    sequence: int
    question_key: Optional[str]
    text: str                       # feedbacks.message, the original text, never changed
    language_hint: Optional[str]    # the submission's language code (feedbacks.language); 'en' or None = unknown


@dataclass(frozen=True)
class AnswerResult:
    """What the engine decided for one answer (same order and `sequence` as the input)."""
    sequence: int
    kind: str
    status: str
    translated: Optional[str]       # English text for feedbacks.translated_message; None = store nothing
    method: Optional[str]
    src: Optional[str]              # source language code used for the call, when there was one
    error: Optional[str] = None     # short, SAFE reason when status == failed (never respondent text)
    error_kind: Optional[str] = None  # ERROR_* when status == failed: lets the step tell a setup problem (auth) from a service problem
    glossary: Optional[str] = None  # GLOSSARY_CORRECTED / GLOSSARY_FLAGGED when the TaaS glossary acted on the answer, else None


# --- which service runs the calls (TranslationConfig.service) ---------------------------------------------------------------
SERVICE_TAAS = "taas"   # Translation as a Service: a separate HTTP service in front of Bhashini and Google (docs/translation-service-plan.md); the only service


@dataclass(frozen=True)
class TranslationConfig:
    """The `translation` block of a persona's upload config (feedback_upload, source google_forms).

    `translation_provider` / `translation_model` and `transliteration_provider` / `transliteration_model` are required in a parsed
    block: the provider and the model id sent to TaaS for each task."""
    service: str = SERVICE_TAAS
    translation_model: Optional[str] = None      # model of the translation task; REQUIRED in a parsed block
    transliteration_model: Optional[str] = None  # model of the transliteration task; REQUIRED in a parsed block
    location: Mapping[str, str] = field(default_factory=dict)            # question_key -> LOCATION_TRANSLATE | LOCATION_TRANSLITERATE
    option_dictionary: Mapping[str, Mapping[str, str]] = field(default_factory=dict)   # language code -> {native label: English}
    romanized_weak: str = WEAK_CONVERT_CHECKED
    max_attempts: int = 3           # how many times the step may run for one submission before it needs a manual retry (1..4:
                                    # the manual / sweep retry in app/database/operations.py stops at retry_attempt < 5)
    translation_provider: Optional[str] = None      # TaaS provider of the translation task; REQUIRED in a parsed block
    transliteration_provider: Optional[str] = None  # TaaS provider of the transliteration task; REQUIRED in a parsed block
    glossary: str = "off"           # TaaS glossary mode: "off", "flag" or "replace"; the entries live in TaaS


class ConvertedText(str):
    """A converted text that also says what the TaaS glossary did to it (`glossary`: GLOSSARY_CORRECTED, GLOSSARY_FLAGGED or
    None). It is a plain str everywhere else (comparison, strip, storage), so a client that knows nothing of the glossary
    just returns str."""
    glossary: Optional[str]

    def __new__(cls, text: str, glossary: Optional[str] = None):
        obj = super().__new__(cls, text)
        obj.glossary = glossary
        return obj


class TranslatorClient(Protocol):
    """What the engine needs from the translation service. The real one is app.services.translation.taas.TaaSClient
    (the TaaS service); tests pass a fake.

    Both calls take a batch and return one output per input, same order. They raise TranslationServiceError when the
    batch could not be done (after the client's own retries).

    A client may also offer the one-call conversion of Romanized text (TaaS does): `supports_transliterate_translate` is True and
    `transliterate_translate(texts, src, tgt="en")` takes Latin-letter text of language `src` and returns the English text. The
    engine uses it when present and otherwise makes the two calls itself."""
    async def translate(self, texts: Sequence[str], src: str, tgt: str = "en") -> List[str]: ...
    async def transliterate(self, texts: Sequence[str], src: str, tgt: str) -> List[str]: ...


class TranslationServiceError(Exception):
    """The service (TaaS) could not do a call (network, 5xx after retries, 4xx, malformed output). The message is safe to log:
    it never contains respondent text. `kind` is one of the ERROR_* constants."""

    def __init__(self, message: str, kind: str = ERROR_SERVICE):
        super().__init__(message)
        self.kind = kind
