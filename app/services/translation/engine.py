"""
Classification + conversion of the answers of one submission (docs/feedback-translation-plan.md, section 6).

Decision order per answer (rules ported from the offline translate_gforms_csv tool):
  1. empty text                                -> english, nothing to store
  2. KNOWN bilingual option "English/ native"  -> the English part, no call (a location answer: by its shape; any other
       bilingual text is translated whole, see classify.known_bilingual_english)
  3. native option label in the option dictionary (language of the answer) -> the dictionary English, no call
  4. state / district question (config.location)
       native text -> translate or transliterate, then tidy-case; Latin text stays untouched (never Romanized)
  5. native or mixed script                    -> translate (source language from the script and the language hint)
  6. Latin text                                -> Romanized-Indic signal: strong -> one transliterate-translate call when the client
       has it (TaaS), else transliterate en->src then translate src->en;
       weak -> per config (convert and check, or skip); language unknown -> skipped, never guessed
  7. any other Latin text                      -> english, nothing to store
Calls are grouped by (method, source language) and identical texts inside a group are sent once. No call at all when
nothing needs one.

Glossary: when the client applies the TaaS glossary, a converted text arrives as a ConvertedText; "flagged" finishes the answer as
needs_review (the text is stored as the model wrote it) and the result carries the marker, "corrected" only the marker.

Failures: a group call that fails marks the group's answers `failed` (error_kind auth / service / empty), except a
bad_request failure (a 4xx for the batch) of a group with several texts: those texts are then retried one at a time so only
the failing text(s) fail. A text longer than MAX_TEXT_CHARS is failed (bad_request) without a call. The client is created by
the caller and passed in: the Temporal activity checks the TaaS settings first (fail fast) even for a submission that
ends up needing no call, so this module never decides about the token.
"""
import logging
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple, Union

from app.services.translation import classify
from app.services.translation.types import (
    KIND_BILINGUAL_OPTION, KIND_DICTIONARY, KIND_ENGLISH, KIND_MIXED, KIND_NATIVE, KIND_NATIVE_LOCATION,
    KIND_ROMANIZED_STRONG, KIND_ROMANIZED_UNKNOWN, KIND_ROMANIZED_WEAK, KIND_UNSUPPORTED_SCRIPT, LOCATION_TRANSLATE,
    LOCATION_TRANSLITERATE,
    ERROR_AUTH, ERROR_BAD_REQUEST, ERROR_EMPTY, ERROR_SERVICE, GLOSSARY_FLAGGED, ConvertedText,
    METHOD_DICTIONARY, METHOD_ENGLISH_PART, METHOD_ROMANIZED, METHOD_TRANSLATE, METHOD_TRANSLITERATE, STATUS_FAILED,
    STATUS_NEEDS_REVIEW, STATUS_OK, STATUS_SKIPPED, WEAK_CONVERT_CHECKED, WEAK_SKIP, AnswerIn, AnswerResult,
    TranslationConfig, TranslationServiceError, TranslatorClient)

logger = logging.getLogger(__name__)

MAX_ERROR_CHARS = 200
ERROR_EMPTY_OUTPUT = "service returned an empty text"
MAX_TEXT_CHARS = 5000               # a longer text is failed (bad_request) without a call
ERROR_TOO_LONG = f"text is longer than {MAX_TEXT_CHARS} characters"
LOCATION_MAX_WORDS = 4              # a translated state / district longer than this, or with the characters below, needs review
LOCATION_ODD_CHARS = frozenset(",;:()0123456789")


@dataclass(frozen=True)
class _Pending:
    """An answer that needs a call: how to call and how to finish the result once the English text is back."""
    position: int
    answer: AnswerIn
    kind: str
    method: str
    src: str
    text: str                       # what is sent (the answer, stripped)


# one call set: (method, source language) -> unique texts in first-seen order
_GroupKey = Tuple[str, str]
# per text: the converted text, or an error string
_Outcome = Union[str, "_Failure"]


@dataclass(frozen=True)
class _Failure:
    reason: str
    kind: str = ERROR_SERVICE


def _result(answer: AnswerIn, kind: str, status: str, translated: Optional[str], method: Optional[str],
            src: Optional[str], error: Optional[str] = None, error_kind: Optional[str] = None,
            glossary: Optional[str] = None) -> AnswerResult:
    return AnswerResult(sequence=answer.sequence, kind=kind, status=status, translated=translated, method=method, src=src,
                        error=error, error_kind=error_kind, glossary=glossary)


def _classify(position: int, answer: AnswerIn, config: TranslationConfig) -> Union[AnswerResult, _Pending]:
    """The local decision for one answer: a finished AnswerResult, or a _Pending that needs a TaaS call."""
    text = answer.text.strip()
    if text == "":
        return _result(answer, KIND_ENGLISH, STATUS_OK, None, None, None)
    hint = classify.normalise_language_hint(answer.language_hint)
    is_location = answer.question_key is not None and answer.question_key in config.location
    scripts = classify.scripts_in(text)

    if len(scripts) > 0:
        # a place name is kept in its English half by the shape alone (a location answer is no sentence); any other answer
        # only when the option is a known one, so that no meaning of the native half is dropped
        english_part = (classify.bilingual_english(text) if is_location
                        else classify.known_bilingual_english(text, hint, config.option_dictionary))
        if english_part is not None:
            if is_location:
                english_part = classify.clean_location(english_part)
            return _result(answer, KIND_BILINGUAL_OPTION, STATUS_OK, english_part, METHOD_ENGLISH_PART, None)
        src = classify.native_source(scripts.most_common(1)[0][0], hint)
        labels = config.option_dictionary.get(src)
        if labels is not None and text in labels:
            return _result(answer, KIND_DICTIONARY, STATUS_OK, labels[text], METHOD_DICTIONARY, src)
        if is_location:
            wanted = config.location[answer.question_key]
            method = METHOD_TRANSLITERATE if wanted == LOCATION_TRANSLITERATE else METHOD_TRANSLATE
            if wanted not in (LOCATION_TRANSLATE, LOCATION_TRANSLITERATE):
                raise ValueError(f"config.location[{answer.question_key!r}] must be {LOCATION_TRANSLATE!r} or "
                                 f"{LOCATION_TRANSLITERATE!r}, got {wanted!r}")
            return _Pending(position, answer, KIND_NATIVE_LOCATION, method, src, text)
        kind = KIND_MIXED if classify.has_latin(text) else KIND_NATIVE
        return _Pending(position, answer, kind, METHOD_TRANSLATE, src, text)

    if not classify.has_latin(text) and any(ch.isalpha() for ch in text):
        # letters, but none Latin and none of the supported scripts (Urdu, Chinese ...): not English, and not translated
        return _result(answer, KIND_UNSUPPORTED_SCRIPT, STATUS_SKIPPED, None, None, None)
    if is_location:
        # a Latin name is already readable: kept as typed, never Romanized
        return _result(answer, KIND_ENGLISH, STATUS_OK, None, None, None)
    signal, best = classify.romanized_signal(text)
    if signal == classify.SIGNAL_NONE:
        return _result(answer, KIND_ENGLISH, STATUS_OK, None, None, None)
    src_roman = classify.roman_language(best, hint)
    if signal == classify.SIGNAL_STRONG:
        if src_roman is None:
            raise ValueError("a strong Romanized signal always names its language")
        return _Pending(position, answer, KIND_ROMANIZED_STRONG, METHOD_ROMANIZED, src_roman, text)
    if src_roman is None:
        return _result(answer, KIND_ROMANIZED_UNKNOWN, STATUS_SKIPPED, None, None, None)
    if config.romanized_weak == WEAK_SKIP:
        return _result(answer, KIND_ROMANIZED_WEAK, STATUS_SKIPPED, None, None, src_roman)
    if config.romanized_weak != WEAK_CONVERT_CHECKED:
        raise ValueError(f"config.romanized_weak must be {WEAK_CONVERT_CHECKED!r} or {WEAK_SKIP!r}, got {config.romanized_weak!r}")
    return _Pending(position, answer, KIND_ROMANIZED_WEAK, METHOD_ROMANIZED, src_roman, text)


def _safe_error(method: str, src: str, exc: TranslationServiceError) -> str:
    """The error text stored per answer: where it failed and the service's own safe message, short."""
    return f"{method} {src}: {str(exc)}"[:MAX_ERROR_CHARS]


async def _convert(client: TranslatorClient, method: str, src: str, texts: List[str]) -> List[str]:
    """One call set. Romanized text is converted in one call when the client can (TaaS), else it is first written in the native
    script and then translated."""
    if method == METHOD_TRANSLATE:
        return await client.translate(texts, src, "en")
    if method == METHOD_TRANSLITERATE:
        return await client.transliterate(texts, src, "en")
    if method == METHOD_ROMANIZED:
        if getattr(client, "supports_transliterate_translate", False) is True:
            return await client.transliterate_translate(texts, src, "en")     # type: ignore[attr-defined]
        native = await client.transliterate(texts, "en", src)
        _check_count(native, texts)
        failed_at = {i for i, n in enumerate(native) if n.strip() == ""}
        if len(failed_at) == 0:
            return await client.translate(native, src, "en")
        # an empty transliteration is not sent on: that text fails alone, the others go through
        keep = [i for i in range(len(texts)) if i not in failed_at]
        converted = await client.translate([native[i] for i in keep], src, "en") if len(keep) > 0 else []
        _check_count(converted, keep)
        out = [""] * len(texts)
        for i, value in zip(keep, converted):
            out[i] = value
        return out
    raise ValueError(f"unknown method {method!r}")


def _check_count(outputs: Sequence[str], inputs: Sequence[object]) -> None:
    if len(outputs) != len(inputs):
        raise TranslationServiceError(f"asked for {len(inputs)} outputs, got {len(outputs)}")


def _failure(method: str, src: str, exc: TranslationServiceError) -> _Failure:
    kind = exc.kind if exc.kind in (ERROR_AUTH, ERROR_BAD_REQUEST, ERROR_SERVICE) else ERROR_SERVICE
    return _Failure(_safe_error(method, src, exc), kind)


def _outcomes(method: str, src: str, texts: List[str], outputs: Sequence[str]) -> Dict[str, _Outcome]:
    outcomes: Dict[str, _Outcome] = {}
    for text, out in zip(texts, outputs):
        if not isinstance(out, str) or out.strip() == "":
            outcomes[text] = _Failure(f"{method} {src}: {ERROR_EMPTY_OUTPUT}", ERROR_EMPTY)
        else:
            outcomes[text] = ConvertedText(out.strip(), getattr(out, "glossary", None))
    return outcomes


async def _call(client: TranslatorClient, method: str, src: str, texts: List[str]) -> List[str]:
    outputs = await _convert(client, method, src, texts)
    _check_count(outputs, texts)
    return outputs


async def _run_group(client: TranslatorClient, key: _GroupKey, texts: List[str]) -> Dict[str, _Outcome]:
    """Calls the service for one (method, src) group; the whole group fails together when the call fails.

    Exception: a bad_request failure (the service refused the batch, 4xx) of a group with several texts is isolated: every
    text is sent again in a call of its own and only the texts that still fail are failed. Auth and service failures never
    multiply the calls."""
    method, src = key
    try:
        return _outcomes(method, src, texts, await _call(client, method, src, texts))
    except TranslationServiceError as exc:
        failure = _failure(method, src, exc)
        logger.warning("translation group failed method=%s src=%s kind=%s texts=%d: %s", method, src, failure.kind, len(texts),
                       failure.reason)
        if failure.kind != ERROR_BAD_REQUEST or len(texts) < 2:
            return {t: failure for t in texts}
    logger.warning("translation group method=%s src=%s: retrying its %d texts one by one", method, src, len(texts))
    outcomes: Dict[str, _Outcome] = {}
    for text in texts:
        try:
            outcomes.update(_outcomes(method, src, [text], await _call(client, method, src, [text])))
        except TranslationServiceError as exc:
            outcomes[text] = _failure(method, src, exc)
    return outcomes


def _looks_like_a_name(english: str) -> bool:
    """A state / district name: at most LOCATION_MAX_WORDS words and none of , ; : ( ) or a digit."""
    return len(english.split()) <= LOCATION_MAX_WORDS and not any(ch in LOCATION_ODD_CHARS for ch in english)


def _finish(pending: _Pending, outcome: _Outcome) -> AnswerResult:
    """The AnswerResult of a pending answer once its call set is back."""
    answer, kind = pending.answer, pending.kind
    if isinstance(outcome, _Failure):
        return _result(answer, kind, STATUS_FAILED, None, pending.method, pending.src, outcome.reason, outcome.kind)
    english = outcome
    glossary = getattr(outcome, "glossary", None)
    if kind in (KIND_NATIVE, KIND_NATIVE_LOCATION) and len(pending.text) <= classify.SHORT_LABEL_MAX_CHARS:
        english, _changed = classify.tidy_short(pending.text, english)
    status = STATUS_OK
    if kind == KIND_NATIVE_LOCATION:
        english = classify.clean_location(english)
        if pending.method == METHOD_TRANSLATE and not _looks_like_a_name(english):
            status = STATUS_NEEDS_REVIEW        # stored, but a translated sentence is not a state / district name
    if glossary == GLOSSARY_FLAGGED:
        status = STATUS_NEEDS_REVIEW            # the glossary knows a term of this answer that the model may have got wrong
    if kind == KIND_ROMANIZED_WEAK:
        # a glossary result (a flagged term, an explicit correction) is never discarded as "it was English all along"
        if glossary is None and classify.nearly_identical(pending.text, english):
            # converting changed nothing: it was English all along, so the original stands
            return _result(answer, kind, STATUS_SKIPPED, None, pending.method, pending.src)
        status = STATUS_NEEDS_REVIEW
    return _result(answer, kind, status, str(english), pending.method, pending.src, glossary=glossary)


async def translate_answers(answers: Sequence[AnswerIn], config: TranslationConfig, client: TranslatorClient) -> List[AnswerResult]:
    """
    One AnswerResult per answer, same order. Never raises for a failed call: that answer gets status `failed` with a safe
    `error`. Raises only for a programming / config error. Makes no network call when no answer needs one.
    """
    results: List[Optional[AnswerResult]] = [None] * len(answers)
    pending: List[_Pending] = []
    for position, answer in enumerate(answers):
        decided = _classify(position, answer, config)
        if isinstance(decided, _Pending):
            if len(decided.text) > MAX_TEXT_CHARS:
                results[position] = _result(answer, decided.kind, STATUS_FAILED, None, decided.method, decided.src,
                                            ERROR_TOO_LONG, ERROR_BAD_REQUEST)
            else:
                pending.append(decided)
        else:
            results[position] = decided

    groups: Dict[_GroupKey, Dict[str, None]] = {}
    for p in pending:
        groups.setdefault((p.method, p.src), {})[p.text] = None    # a dict keeps first-seen order and drops duplicates

    outcomes: Dict[_GroupKey, Dict[str, _Outcome]] = {}
    for key, unique in groups.items():
        outcomes[key] = await _run_group(client, key, list(unique))

    for p in pending:
        results[p.position] = _finish(p, outcomes[(p.method, p.src)][p.text])
    return [r for r in results if r is not None]
