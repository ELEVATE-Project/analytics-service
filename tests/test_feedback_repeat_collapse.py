"""
Speech-to-text loops in respondent answers ('हाँ हाँ हाँ ...' hundreds of times) are collapsed before the model calls,
so one stuck transcription cannot push the masking / extraction calls past their token budget. SYNTHETIC text only.
"""
from app.services import feedback_extraction as fx
from app.services.feedback_pii_masking import build_masking_input

LOOPED = "बच्चे को टाइम से स्कूल भेज सकते हैं " + "हाँ " * 300


def _row(seq, text, answer=False, english=None):
    return {"sequence": seq, "parent_id": "p" if answer else None, "question_key": "Q",
            "message": text, "translated_message": english}


def test_single_word_loop_is_kept_twice():
    assert fx.collapse_repeats(fx._clean(LOOPED)) == "बच्चे को टाइम से स्कूल भेज सकते हैं हाँ हाँ"


def test_phrase_loop_is_kept_twice_case_insensitively():
    assert fx.collapse_repeats("ok thank you Thank You thank you THANK YOU bye") == "ok thank you Thank You bye"


def test_text_without_a_long_run_is_unchanged():
    for text in ("", "हाँ हाँ", "very very good", "a b a b", "one two three four five"):
        assert fx.collapse_repeats(text) == text


def test_three_in_a_row_is_collapsed():
    assert fx.collapse_repeats("no no no") == "no no"


def test_build_conversation_and_masking_input_see_the_collapsed_answer():
    rows = [_row(1, "Do you send your child to school on time?"),
            _row(2, LOOPED, answer=True, english="We can send the child on time " + "yes " * 300)]
    conversation = fx.build_conversation(rows)
    answer = build_masking_input(conversation)["2"]["answer"]
    assert answer.count("हाँ") == 2
    assert answer.count("yes") == 2
    assert len(conversation.text) < 200


def test_a_long_loop_no_longer_flags_the_answer_oversized():
    rows = [_row(1, "Q?"), _row(2, "हाँ " * 10000, answer=True)]
    assert fx.build_conversation(rows).oversized_respondent_message is False


def test_whitespace_and_line_breaks_around_kept_words_are_preserved():
    assert fx.collapse_repeats("line one\nyes yes yes yes\n\nline two") == "line one\nyes yes\n\nline two"
    assert fx.collapse_repeats("  a\tb  ") == "  a\tb  "


# Patterns seen in a production export (Dec 2026), rebuilt here with synthetic text.
def test_patterns_seen_in_production_answers():
    assert fx.collapse_repeats("Arts " + "Community " * 500) == "Arts Community Community "
    assert fx.collapse_repeats("sum " + "squares of the " * 150 + "end") == "sum squares of the squares of the end"
    assert fx.collapse_repeats("work. " + "Yes, " * 300 + "ok") == "work. Yes, Yes, ok"
    assert fx.collapse_repeats("ಚೆನ್ನಾಗಿರಬೇಕು " + "ಹಾಂ " * 120) == "ಚೆನ್ನಾಗಿರಬೇಕು ಹಾಂ ಹಾಂ "
    assert fx.collapse_repeats("ହଁ " * 90 + "ଆଚ୍ଛା") == "ହଁ ହଁ ଆଚ୍ଛା"
    assert fx.collapse_repeats("study well, " * 80) == "study well, study well, "
