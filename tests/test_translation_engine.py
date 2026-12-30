"""
translate_answers with a fake client: every decision of the plan, no network. Made-up sentences, no respondent data.
"""
import asyncio

import pytest

from app.services.translation import classify
from app.services.translation import engine
from app.services.translation.engine import translate_answers
from app.services.translation.types import (
    AnswerIn, KIND_BILINGUAL_OPTION, KIND_DICTIONARY, KIND_ENGLISH, KIND_MIXED, KIND_NATIVE, KIND_NATIVE_LOCATION,
    KIND_ROMANIZED_STRONG, KIND_ROMANIZED_UNKNOWN, KIND_ROMANIZED_WEAK, METHOD_DICTIONARY, METHOD_ENGLISH_PART, METHOD_ROMANIZED,
    ERROR_AUTH, ERROR_BAD_REQUEST, ERROR_EMPTY, ERROR_SERVICE, METHOD_TRANSLATE, METHOD_TRANSLITERATE, STATUS_FAILED, STATUS_NEEDS_REVIEW, STATUS_OK, STATUS_SKIPPED, TranslationConfig,
    TranslationServiceError)

KN_SCHOOL = "ನನಗೆ ಶಾಲೆ ಇಷ್ಟ"
HI_STUDY = "मुझे पढ़ाई अच्छी लगती है"
MR_SCHOOL = "मला शाळा आवडते"
KN_WORK = "ಕೆಲಸ"
KN_YES = "ಹೌದು"
KN_STATE = "ಕರ್ನಾಟಕ"
KN_DISTRICT = "ಮೈಸೂರು"
ENGLISH = {"the", "school", "is", "good", "we", "like", "teachers", "and", "very", "child", "likes"}


@pytest.fixture(autouse=True)
def tiny_word_list():
    classify.set_english_words_loader(lambda: ENGLISH)
    yield
    classify.set_english_words_loader(None)


class FakeClient:
    """Records every call. translate -> "EN[text]", transliterate to Latin -> "lat[text]", to a script -> "NAT[text]".
    `outputs` overrides by (method, text); `failing` is a set of (method, src) pairs that raise."""

    def __init__(self, outputs=None, failing=()):
        self.calls = []
        self.outputs = {} if outputs is None else outputs  # CHANGED (was `outputs or {}`: emptiness test)
        self.failing = set(failing)

    async def translate(self, texts, src, tgt="en"):
        self.calls.append(("translate", list(texts), src, tgt))
        if ("translate", src) in self.failing:
            raise TranslationServiceError("HTTP 503 (gave up after 4 attempt(s))")
        return [self.outputs.get(("translate", t), f"EN[{t}]") for t in texts]

    async def transliterate(self, texts, src, tgt):
        self.calls.append(("transliterate", list(texts), src, tgt))
        if ("transliterate", src, tgt) in self.failing or ("transliterate", src) in self.failing:
            raise TranslationServiceError("HTTP 500")
        prefix = "lat" if tgt == "en" else "NAT"
        return [self.outputs.get(("transliterate", t), f"{prefix}[{t}]") for t in texts]


def answer(seq, text, key=None, hint="kn"):
    return AnswerIn(sequence=seq, question_key=key, text=text, language_hint=hint)


def run(answers, config=None, client=None):
    client = FakeClient() if client is None else client
    results = asyncio.run(translate_answers(answers, config or TranslationConfig(), client))
    return results, client


# --- no call -------------------------------------------------------------------------------------------------------

def test_english_only_makes_no_call():
    answers = [answer(1, "We like the school"), answer(2, "Yes"), answer(3, "12"), answer(4, ""), answer(5, "   "),
               answer(6, "write to me@example.com or www.example.com", hint="hi")]
    results, client = run(answers)
    assert client.calls == []
    assert [r.sequence for r in results] == [1, 2, 3, 4, 5, 6]
    for r in results:
        assert (r.kind, r.status, r.translated, r.method, r.src, r.error) == (KIND_ENGLISH, STATUS_OK, None, None, None, None)


def test_text_in_a_script_the_step_does_not_translate_is_skipped_not_taken_for_english():
    answers = [answer(1, "یہ بہت اچھا ہے", hint="hi"), answer(2, "这很好", hint="hi"), answer(3, "123 - 456"), answer(4, "")]
    results, client = run(answers)
    assert client.calls == []
    assert [(r.kind, r.status) for r in results[:2]] == [("unsupported_script", "skipped")] * 2
    assert all(r.translated is None and r.error is None for r in results[:2])
    assert [(r.kind, r.status) for r in results[2:]] == [(KIND_ENGLISH, STATUS_OK)] * 2      # digits and blanks are not letters


def test_no_answers_no_results_no_call():
    results, client = run([])
    assert results == [] and client.calls == []


def test_a_known_bilingual_option_uses_the_english_part_without_a_call():
    config = TranslationConfig(option_dictionary={"kn": {"ಸರ್ಕಾರಿ ಅನುದಾನಿತ": "Government-aided"}})
    results, client = run([answer(1, "No/ಇಲ್ಲ"), answer(2, "Government-aided / ಸರ್ಕಾರಿ ಅನುದಾನಿತ")], config)
    assert client.calls == []
    assert [(r.kind, r.status, r.translated, r.method) for r in results] == [
        (KIND_BILINGUAL_OPTION, STATUS_OK, "No", METHOD_ENGLISH_PART),
        (KIND_BILINGUAL_OPTION, STATUS_OK, "Government-aided", METHOD_ENGLISH_PART)]


def test_a_bilingual_shape_that_is_not_a_known_option_is_translated_whole():
    # not in the dictionary, and a sentence behind a one-word English start: nothing of the native part may be dropped
    results, client = run([answer(1, "Government-aided / ಸರ್ಕಾರಿ ಅನುದಾನಿತ"), answer(2, "School / में शिक्षक नहीं हैं", hint="hi")])
    assert [(c[0], c[1][0]) for c in client.calls] == [
        (METHOD_TRANSLATE, "Government-aided / ಸರ್ಕಾರಿ ಅನುದಾನಿತ"), (METHOD_TRANSLATE, "School / में शिक्षक नहीं हैं")]
    assert [(r.kind, r.method) for r in results] == [(KIND_MIXED, METHOD_TRANSLATE)] * 2
    assert all(r.translated is not None and r.translated.startswith("EN[") for r in results)


def test_a_known_native_label_with_a_different_english_half_is_translated_whole():
    results, client = run([answer(1, "Yes/ಇಲ್ಲ")])          # "ಇಲ್ಲ" is No: the halves disagree
    assert len(client.calls) == 1 and results[0].kind == KIND_MIXED


def test_bilingual_option_in_a_location_question_is_tidy_cased():  # a place name keeps its English half by the shape alone
    config = TranslationConfig(location={"state": "translate"})
    results, client = run([answer(1, "tamil nadu/ತಮಿಳುನಾಡು", key="state")], config)
    assert client.calls == [] and results[0].translated == "Tamil Nadu"


def test_dictionary_hit_needs_no_call_and_never_changes():
    config = TranslationConfig(option_dictionary={"kn": {KN_YES: "Definitely yes"}, "hi": {"नहीं": "Not at all"}})
    results, client = run([answer(1, f"  {KN_YES} "), answer(2, "नहीं", hint="hi")], config)
    assert client.calls == []
    assert [(r.kind, r.translated, r.method, r.src) for r in results] == [
        (KIND_DICTIONARY, "Definitely yes", METHOD_DICTIONARY, "kn"),
        (KIND_DICTIONARY, "Not at all", METHOD_DICTIONARY, "hi")]


def test_dictionary_is_looked_up_under_the_language_of_the_answer():
    config = TranslationConfig(option_dictionary={"hi": {"नहीं": "Hindi no"}, "mr": {"नहीं": "Marathi no"}})
    results, _ = run([answer(1, "नहीं", hint="mr"), answer(2, "नहीं", hint=None), answer(3, "नहीं", hint="kn")], config)
    assert [r.translated for r in results] == ["Marathi no", "Hindi no", "Hindi no"]


def test_dictionary_miss_goes_to_the_service():
    config = TranslationConfig(option_dictionary={"kn": {KN_YES: "Yes"}})
    results, client = run([answer(1, KN_SCHOOL)], config)
    assert client.calls == [("translate", [KN_SCHOOL], "kn", "en")]
    assert results[0].kind == KIND_NATIVE


# --- native / mixed ------------------------------------------------------------------------------------------------

def test_native_and_mixed_are_translated_with_the_script_language():
    mixed = "ನನಗೆ school ಇಷ್ಟ"
    results, client = run([answer(1, KN_SCHOOL), answer(2, mixed)])
    assert client.calls == [("translate", [KN_SCHOOL, mixed], "kn", "en")]
    assert [(r.kind, r.status, r.translated, r.method, r.src) for r in results] == [
        (KIND_NATIVE, STATUS_OK, f"EN[{KN_SCHOOL}]", METHOD_TRANSLATE, "kn"),
        (KIND_MIXED, STATUS_OK, f"EN[{mixed}]", METHOD_TRANSLATE, "kn")]


@pytest.mark.parametrize("hint, src", [("mr", "mr"), ("hi", "hi"), (None, "hi"), ("en", "hi"), ("kn", "hi")])
def test_devanagari_source_comes_from_the_hint_with_hindi_default(hint, src):
    results, client = run([answer(1, MR_SCHOOL, hint=hint)])
    assert client.calls == [("translate", [MR_SCHOOL], src, "en")] and results[0].src == src


@pytest.mark.parametrize("hint, src", [("as", "as"), ("bn", "bn"), (None, "bn")])
def test_bengali_script_source_comes_from_the_hint_with_bengali_default(hint, src):
    text = "মোৰ স্কুল ভাল লাগে"
    results, client = run([answer(1, text, hint=hint)])
    assert client.calls[0][2] == src


def test_short_native_labels_are_tidied_and_overridden():
    client = FakeClient(outputs={("translate", KN_WORK): "The work", ("translate", KN_YES): "Yeah"})
    results, _ = run([answer(1, KN_WORK), answer(2, KN_YES)], client=client)
    assert [r.translated for r in results] == ["Work", "Yes"]


def test_long_native_text_is_not_tidied():
    long_text = KN_SCHOOL + " " + KN_SCHOOL + " " + KN_SCHOOL
    client = FakeClient(outputs={("translate", long_text): "The work"})
    results, _ = run([answer(1, long_text)], client=client)
    assert results[0].translated == "The work"


# --- location ------------------------------------------------------------------------------------------------------

def test_location_native_text_follows_the_config_then_is_tidy_cased():
    config = TranslationConfig(location={"state": "translate", "district": "transliterate"})
    client = FakeClient(outputs={("translate", KN_STATE): "karnataka", ("transliterate", KN_DISTRICT): "mysuru"})
    results, client = run([answer(1, KN_STATE, key="state"), answer(2, KN_DISTRICT, key="district")], config, client)
    assert sorted(client.calls) == [("translate", [KN_STATE], "kn", "en"), ("transliterate", [KN_DISTRICT], "kn", "en")]
    assert [(r.kind, r.method, r.translated) for r in results] == [
        (KIND_NATIVE_LOCATION, METHOD_TRANSLATE, "Karnataka"), (KIND_NATIVE_LOCATION, METHOD_TRANSLITERATE, "Mysuru")]


def test_location_latin_text_is_left_alone_even_when_it_looks_romanized():
    config = TranslationConfig(location={"district": "transliterate"})
    results, client = run([answer(1, "blorp zinta frewq", key="district"), answer(2, "mysuru", key="district")], config)
    assert client.calls == []
    assert [(r.kind, r.status, r.translated) for r in results] == [(KIND_ENGLISH, STATUS_OK, None)] * 2


def test_same_native_text_outside_a_location_question_is_translated():
    config = TranslationConfig(location={"state": "translate"})
    results, client = run([answer(1, KN_STATE, key="other")], config)
    assert results[0].kind == KIND_NATIVE and results[0].translated == f"EN[{KN_STATE}]"


# --- Romanized -----------------------------------------------------------------------------------------------------

def test_strong_romanized_is_transliterated_then_translated_and_language_comes_from_the_words():
    text = "nanage shaale ishta illa ide"          # kn markers: illa, ide; the row says hi but the words decide
    results, client = run([answer(1, text, hint="hi")])
    assert client.calls[0] == ("transliterate", [text], "en", "kn")
    assert client.calls[1] == ("translate", [f"NAT[{text}]"], "kn", "en")
    r = results[0]
    assert (r.kind, r.status, r.method, r.src, r.translated) == (
        KIND_ROMANIZED_STRONG, STATUS_OK, METHOD_ROMANIZED, "kn", f"EN[NAT[{text}]]")


def test_weak_romanized_with_a_different_result_needs_review():
    text = "blorp zinta frewq"
    client = FakeClient(outputs={("translate", f"NAT[{text}]"): "the child likes school"})
    results, _ = run([answer(1, text, hint="te")], client=client)
    r = results[0]
    assert (r.kind, r.status, r.method, r.src) == (KIND_ROMANIZED_WEAK, STATUS_NEEDS_REVIEW, METHOD_ROMANIZED, "te")
    assert r.translated == "the child likes school"


def test_weak_romanized_nearly_identical_result_is_skipped_as_english():
    text = "blorp zinta frewq"
    client = FakeClient(outputs={("translate", f"NAT[{text}]"): "Blorp zinta frewq."})
    results, _ = run([answer(1, text, hint="te")], client=client)
    r = results[0]
    assert (r.kind, r.status, r.translated, r.method, r.src) == (KIND_ROMANIZED_WEAK, STATUS_SKIPPED, None, METHOD_ROMANIZED, "te")


@pytest.mark.parametrize("marker", ["flagged", "corrected"])
def test_a_glossary_result_survives_the_nearly_identical_shortcut_of_a_weak_romanized_answer(marker):
    from app.services.translation.types import ConvertedText
    text = "blorp zinta frewq"
    same = ConvertedText("Blorp zinta frewq.", marker)
    results, _ = run([answer(1, text, hint="te")], client=FakeClient(outputs={("translate", f"NAT[{text}]"): same}))
    r = results[0]
    assert r.glossary == marker and r.translated == "Blorp zinta frewq."
    assert r.status == STATUS_NEEDS_REVIEW                  # a weak conversion is always reviewed, and the glossary result is kept


def test_weak_romanized_with_unknown_language_is_skipped_and_never_guessed():
    for hint in (None, "en", "ta"):
        results, client = run([answer(1, "blorp zinta frewq", hint=hint)])
        assert client.calls == []
        r = results[0]
        assert (r.kind, r.status, r.translated, r.method, r.src) == (KIND_ROMANIZED_UNKNOWN, STATUS_SKIPPED, None, None, None)


def test_weak_romanized_skip_setting_makes_no_call():
    results, client = run([answer(1, "blorp zinta frewq", hint="te")], TranslationConfig(romanized_weak="skip"))
    assert client.calls == []
    assert (results[0].kind, results[0].status, results[0].translated) == (KIND_ROMANIZED_WEAK, STATUS_SKIPPED, None)


def test_strong_romanized_is_unaffected_by_the_weak_setting():
    results, client = run([answer(1, "mujhe padhai accha hai", hint=None)], TranslationConfig(romanized_weak="skip"))
    assert results[0].status == STATUS_OK and results[0].src == "hi" and len(client.calls) == 2


def test_empty_transliteration_fails_that_text_only():
    good, bad = "mujhe padhai accha hai", "bachhe school jaate hain"
    client = FakeClient(outputs={("transliterate", bad): "  "})
    results, client = run([answer(1, good), answer(2, bad)], client=client)
    assert (results[0].status, results[1].status) == (STATUS_OK, STATUS_FAILED)
    assert client.calls[1][1] == [f"NAT[{good}]"]


# --- grouping, de-duplication, order -------------------------------------------------------------------------------

def test_calls_are_grouped_by_method_and_language_and_duplicates_are_sent_once():
    answers = [answer(1, KN_SCHOOL), answer(2, HI_STUDY, hint="hi"), answer(3, KN_SCHOOL), answer(4, KN_WORK),
               answer(5, "We like the school"), answer(6, HI_STUDY, hint="hi")]
    results, client = run(answers)
    assert sorted(client.calls) == sorted([("translate", [KN_SCHOOL, KN_WORK], "kn", "en"), ("translate", [HI_STUDY], "hi", "en")])
    assert [r.sequence for r in results] == [1, 2, 3, 4, 5, 6]
    assert results[0].translated == results[2].translated == f"EN[{KN_SCHOOL}]"
    assert results[4].kind == KIND_ENGLISH


def test_results_keep_the_input_order_even_when_sequences_are_not_sorted():
    answers = [answer(30, KN_SCHOOL), answer(10, "No/ಇಲ್ಲ"), answer(20, "We like the school")]
    results, _ = run(answers)
    assert [r.sequence for r in results] == [30, 10, 20]


def test_text_is_stripped_before_the_call_and_original_is_not_needed_in_the_result():
    results, client = run([answer(1, f"  {KN_SCHOOL}\n")])
    assert client.calls == [("translate", [KN_SCHOOL], "kn", "en")]


# --- failures ------------------------------------------------------------------------------------------------------

def test_a_failed_group_fails_its_answers_and_the_others_finish():
    answers = [answer(1, KN_SCHOOL), answer(2, HI_STUDY, hint="hi"), answer(3, "No/ಇಲ್ಲ"), answer(4, "We like the school")]
    client = FakeClient(failing={("translate", "kn")})
    results, _ = run(answers, client=client)
    failed, finished, bilingual, english = results
    assert failed.status == STATUS_FAILED and failed.translated is None and failed.kind == KIND_NATIVE
    assert failed.method == METHOD_TRANSLATE and failed.src == "kn"
    assert failed.error == "translate kn: HTTP 503 (gave up after 4 attempt(s))"
    assert KN_SCHOOL not in failed.error
    assert finished.status == STATUS_OK and finished.translated == f"EN[{HI_STUDY}]"
    assert bilingual.translated == "No" and english.status == STATUS_OK


def test_a_failure_in_the_first_romanized_step_fails_the_group():
    client = FakeClient(failing={("transliterate", "en", "hi")})
    results, _ = run([answer(1, "mujhe padhai accha hai"), answer(2, KN_SCHOOL)], client=client)
    assert results[0].status == STATUS_FAILED and results[0].kind == KIND_ROMANIZED_STRONG
    assert results[1].status == STATUS_OK


def test_an_empty_translation_fails_that_answer_only():
    client = FakeClient(outputs={("translate", KN_WORK): ""})
    results, _ = run([answer(1, KN_WORK), answer(2, KN_SCHOOL)], client=client)
    assert results[0].status == STATUS_FAILED and "empty" in results[0].error
    assert results[1].status == STATUS_OK


def test_a_wrong_output_count_fails_the_group():
    class ShortClient(FakeClient):
        async def translate(self, texts, src, tgt="en"):
            return ["only one"]

    results, _ = run([answer(1, KN_SCHOOL), answer(2, KN_WORK)], client=ShortClient())
    assert [r.status for r in results] == [STATUS_FAILED, STATUS_FAILED]


def test_an_unexpected_exception_is_not_swallowed():
    class Broken(FakeClient):
        async def translate(self, texts, src, tgt="en"):
            raise KeyError("bug")

    with pytest.raises(KeyError):
        run([answer(1, KN_SCHOOL)], client=Broken())


def test_a_bad_location_method_is_a_config_error():
    with pytest.raises(ValueError, match="config.location"):
        run([answer(1, KN_STATE, key="state")], TranslationConfig(location={"state": "spell"}))


# --- free text with a native half is translated, never cut ---------------------------------------------------------------

@pytest.mark.parametrize("text, hint, src", [
    ("I like teaching ಮಕ್ಕಳಿಗೆ ಕಲಿಸುವುದು ಇಷ್ಟ", "kn", "kn"),
    ("My school is good विद्यालय अच्छा है", "hi", "hi"),
])
def test_english_then_native_text_without_a_slash_is_translated_not_truncated(text, hint, src):
    results, client = run([answer(1, text, hint=hint)])
    assert client.calls == [("translate", [text], src, "en")]
    r = results[0]
    assert (r.kind, r.status, r.method, r.src) == (KIND_MIXED, STATUS_OK, METHOD_TRANSLATE, src)
    assert r.translated == f"EN[{text}]"            # the whole text went to the service, not only its English words


def test_a_long_native_half_after_a_slash_is_free_text_too():
    text = "I like teaching / ಮಕ್ಕಳಿಗೆ ಕಲಿಸುವುದು ಇಷ್ಟ ಮತ್ತು ಶಾಲೆಯ ಬಗ್ಗೆ ಹೆಚ್ಚು ಹೇಳಬೇಕು"
    results, client = run([answer(1, text)])
    assert client.calls == [("translate", [text], "kn", "en")] and results[0].kind == KIND_MIXED


# --- Romanized markers that are English ---------------------------------------------------------------------------------

@pytest.mark.parametrize("text", ["Back ache", "1 mile", "Hum", "Pan", "Kay"])
def test_english_words_that_were_markers_make_no_call(text):
    results, client = run([answer(1, text, hint="hi")])
    assert client.calls == [] and results[0].kind == KIND_ENGLISH and results[0].translated is None


def test_real_romanized_text_is_still_converted():
    results, client = run([answer(1, "Paise nahi hain", hint="hi"), answer(2, "Nahi", hint="hi")])
    assert [r.kind for r in results] == [KIND_ROMANIZED_STRONG, KIND_ROMANIZED_STRONG]
    assert [c[:3] for c in client.calls[:1]] == [("transliterate", ["Paise nahi hain", "Nahi"], "en")]


# --- failure kinds and isolation ----------------------------------------------------------------------------------------

class PoisonClient(FakeClient):
    """Raises a bad_request error for any translate batch that holds a poisoned text (also alone)."""

    def __init__(self, poison, kind=ERROR_BAD_REQUEST):
        super().__init__()
        self.poison, self.kind = set(poison), kind

    async def translate(self, texts, src, tgt="en"):
        if self.poison & set(texts):
            self.calls.append(("translate", list(texts), src, tgt))
            raise TranslationServiceError("HTTP 422", self.kind)
        return await super().translate(texts, src, tgt)


def test_a_bad_request_group_is_retried_one_text_at_a_time_and_only_the_bad_text_fails():
    client = PoisonClient({KN_WORK})
    results, _ = run([answer(1, KN_SCHOOL), answer(2, KN_WORK), answer(3, KN_STATE)], client=client)
    assert [r.status for r in results] == [STATUS_OK, STATUS_FAILED, STATUS_OK]
    assert results[0].translated == f"EN[{KN_SCHOOL}]" and results[2].translated == f"EN[{KN_STATE}]"
    assert (results[1].error_kind, results[1].error) == (ERROR_BAD_REQUEST, "translate kn: HTTP 422")
    assert results[0].error_kind is None and results[2].error_kind is None
    assert [c[1] for c in client.calls] == [[KN_SCHOOL, KN_WORK, KN_STATE], [KN_SCHOOL], [KN_WORK], [KN_STATE]]


def test_a_bad_request_for_a_single_text_group_is_not_retried():
    client = PoisonClient({KN_WORK})
    results, _ = run([answer(1, KN_WORK)], client=client)
    assert len(client.calls) == 1 and results[0].status == STATUS_FAILED and results[0].error_kind == ERROR_BAD_REQUEST


def test_duplicates_are_isolated_once_and_fail_together():
    client = PoisonClient({KN_WORK})
    results, _ = run([answer(1, KN_WORK), answer(2, KN_WORK), answer(3, KN_SCHOOL)], client=client)
    assert [r.status for r in results] == [STATUS_FAILED, STATUS_FAILED, STATUS_OK]
    assert [c[1] for c in client.calls] == [[KN_WORK, KN_SCHOOL], [KN_WORK], [KN_SCHOOL]]


def test_the_romanized_method_is_isolated_per_text_too():
    class RomanPoison(FakeClient):
        async def transliterate(self, texts, src, tgt):
            self.calls.append(("transliterate", list(texts), src, tgt))
            if "bad nahi hai" in texts:
                raise TranslationServiceError("HTTP 400", ERROR_BAD_REQUEST)
            return [f"NAT[{t}]" for t in texts]

    results, client = run([answer(1, "mujhe padhai accha hai", hint="hi"), answer(2, "bad nahi hai", hint="hi")], client=RomanPoison())
    assert [r.status for r in results] == [STATUS_OK, STATUS_FAILED]
    assert results[1].error_kind == ERROR_BAD_REQUEST and results[0].translated == "EN[NAT[mujhe padhai accha hai]]"


@pytest.mark.parametrize("kind", [ERROR_AUTH, ERROR_SERVICE])
def test_auth_and_service_failures_fail_the_whole_group_with_one_call(kind):
    client = PoisonClient({KN_WORK}, kind=kind)
    results, _ = run([answer(1, KN_SCHOOL), answer(2, KN_WORK)], client=client)
    assert len(client.calls) == 1
    assert [r.status for r in results] == [STATUS_FAILED, STATUS_FAILED] and [r.error_kind for r in results] == [kind, kind]


def test_an_error_without_a_kind_is_a_service_failure():
    results, _ = run([answer(1, KN_SCHOOL)], client=FakeClient(failing={("translate", "kn")}))
    assert results[0].error_kind == ERROR_SERVICE


def test_a_wrong_output_count_and_an_empty_output_have_their_kinds():
    class ShortClient(FakeClient):
        async def translate(self, texts, src, tgt="en"):
            return ["only one"]

    results, _ = run([answer(1, KN_SCHOOL), answer(2, KN_WORK)], client=ShortClient())
    assert [r.error_kind for r in results] == [ERROR_SERVICE, ERROR_SERVICE]
    results, _ = run([answer(1, KN_WORK), answer(2, KN_SCHOOL)], client=FakeClient(outputs={("translate", KN_WORK): ""}))
    assert results[0].error_kind == ERROR_EMPTY and results[1].error_kind is None


def test_an_empty_transliteration_has_the_empty_kind():
    client = FakeClient(outputs={("transliterate", "mujhe padhai accha hai"): "  "})
    results, _ = run([answer(1, "mujhe padhai accha hai", hint="hi")], client=client)
    assert results[0].status == STATUS_FAILED and results[0].error_kind == ERROR_EMPTY


def test_every_failed_result_has_an_error_kind_and_no_other_result_has_one():
    results, _ = run([answer(1, KN_SCHOOL), answer(2, "No/ಇಲ್ಲ"), answer(3, "We like the school")],
                     client=FakeClient(failing={("translate", "kn")}))
    assert [(r.status, r.error_kind) for r in results] == [(STATUS_FAILED, ERROR_SERVICE), (STATUS_OK, None), (STATUS_OK, None)]


# --- maximum length ----------------------------------------------------------------------------------------------------

def test_a_text_longer_than_the_maximum_fails_without_a_call_and_without_echoing_it():
    assert engine.MAX_TEXT_CHARS == 5000
    long_text = "ಶಾ" * 2501
    results, client = run([answer(1, long_text), answer(2, KN_SCHOOL)])
    assert client.calls == [("translate", [KN_SCHOOL], "kn", "en")]          # only the short text was sent
    r = results[0]
    assert (r.status, r.error_kind, r.translated, r.kind, r.method, r.src) == (
        STATUS_FAILED, ERROR_BAD_REQUEST, None, KIND_NATIVE, METHOD_TRANSLATE, "kn")
    assert r.error == "text is longer than 5000 characters" and "ಶಾ" not in r.error
    assert results[1].status == STATUS_OK


def test_a_text_of_exactly_the_maximum_is_sent():
    text = "ಶ" * 5000
    results, client = run([answer(1, f"  {text}  ")])
    assert client.calls == [("translate", [text], "kn", "en")] and results[0].status == STATUS_OK


def test_a_long_text_needing_no_call_is_not_failed():
    results, client = run([answer(1, "We like the school " * 400)])      # English: nothing to convert, length is irrelevant
    assert client.calls == [] and results[0].status == STATUS_OK


# --- state / district answers that do not look like a name ------------------------------------------------------------------

LOC = TranslationConfig(location={"state": "translate", "district": "transliterate"})


@pytest.mark.parametrize("english", ["Karnataka", "Tamil Nadu", "Dakshina Kannada Rural Area", "One Two Three Four"])
def test_a_translated_location_that_looks_like_a_name_is_ok(english):
    results, _ = run([answer(1, KN_STATE, key="state")], LOC, FakeClient(outputs={("translate", KN_STATE): english}))
    assert results[0].status == STATUS_OK and results[0].translated == english


@pytest.mark.parametrize("english", ["one two three four five", "Karnataka, India", "Karnataka; Bengaluru", "Karnataka: state",
                                     "Karnataka (KA)", "Karnataka)", "Ward 5", "5", "i live in a village near the town"])
def test_a_translated_location_that_does_not_look_like_a_name_needs_review_and_is_still_stored(english):
    results, _ = run([answer(1, KN_STATE, key="state")], LOC, FakeClient(outputs={("translate", KN_STATE): english}))
    r = results[0]
    assert r.status == STATUS_NEEDS_REVIEW and r.kind == KIND_NATIVE_LOCATION and r.error is None and r.error_kind is None
    assert r.translated == classify.clean_location(english)
    if english == "Karnataka (KA)":
        assert r.translated == "Karnataka (KA)"          # an acronym keeps its capitals


def test_transliterate_mode_locations_are_not_checked():
    results, _ = run([answer(1, KN_DISTRICT, key="district")], LOC,
                     FakeClient(outputs={("transliterate", KN_DISTRICT): "one two three four five"}))
    assert results[0].status == STATUS_OK


def test_the_name_check_applies_only_to_location_questions():
    results, _ = run([answer(1, KN_SCHOOL)], client=FakeClient(outputs={("translate", KN_SCHOOL): "one two three four five six"}))
    assert results[0].status == STATUS_OK
