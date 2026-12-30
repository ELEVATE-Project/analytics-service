"""
Local classification rules (app/services/translation/classify.py). No network. Made-up sentences.
"""
import pytest

from app.services.translation import classify

ENGLISH = {"the", "school", "is", "good", "we", "like", "teachers", "and", "very", "teaching", "children"}


@pytest.fixture(autouse=True)
def tiny_word_list():
    classify.set_english_words_loader(lambda: ENGLISH)
    yield
    classify.set_english_words_loader(None)


# --- scripts --------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, script", [
    ("ನನಗೆ ಶಾಲೆ ಇಷ್ಟ", "kn"), ("నాకు పాఠశాల ఇష్టం", "te"), ("मुझे पढ़ाई अच्छी लगती है", "deva"), ("ମୋତେ ସ୍କୁଲ ଭଲ ଲାଗେ", "or"),
    ("મને શાળા ગમે છે", "gu"), ("எனக்கு பள்ளி பிடிக்கும்", "ta"), ("মোৰ স্কুল ভাল লাগে", "beng"),
])
def test_script_detection(text, script):
    assert classify.scripts_in(text).most_common(1)[0][0] == script


def test_latin_has_no_script_and_digits_are_not_latin():
    assert len(classify.scripts_in("good school")) == 0
    assert classify.has_latin("good school") and not classify.has_latin("12 345 ಕ")


@pytest.mark.parametrize("script, hint, expected", [
    ("deva", None, "hi"), ("deva", "mr", "mr"), ("deva", "kn", "hi"), ("beng", None, "bn"), ("beng", "as", "as"),
    ("beng", "hi", "bn"), ("kn", "hi", "kn"), ("or", None, "or"),
])
def test_native_source(script, hint, expected):
    assert classify.native_source(script, hint) == expected


@pytest.mark.parametrize("hint, expected", [(None, None), ("", None), ("en", None), (" EN ", None), ("Kn", "kn"), ("hi", "hi")])
def test_language_hint_normalised(hint, expected):
    assert classify.normalise_language_hint(hint) == expected


# --- bilingual options ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("No/ಇಲ್ಲ", "No"),
    ("Yes / ಹೌದು", "Yes"),
    ("Government-aided ಸರ್ಕಾರಿ ಅನುದಾನಿತ", None),          # CHANGED: no slash is no longer a bilingual option (was "Government-aided")
    ("ಇಲ್ಲ", None),
    ("ನನಗೆ ಶಾಲೆ ಇಷ್ಟ", None),
    ("good school", None),
    ("ಇಲ್ಲ/No", None),
    ("a/b", None),
])
def test_bilingual_english(text, expected):
    assert classify.bilingual_english(text) == expected


REVIEW_EXAMPLES = ["I like teaching ಮಕ್ಕಳಿಗೆ ಕಲಿಸುವುದು ಇಷ್ಟ", "My school is good विद्यालय अच्छा है"]


@pytest.mark.parametrize("text", REVIEW_EXAMPLES + ["Government-aided ಸರ್ಕಾರಿ ಅನುದಾನಿತ", "Yes ಹೌದು", "No ಇಲ್ಲ", "a b ಇ"])
def test_text_without_a_slash_is_never_a_bilingual_option(text):
    assert classify.bilingual_english(text) is None


@pytest.mark.parametrize("text, expected", [
    ("Yes/ಹೌದು", "Yes"),
    ("Not applicable / ಅನ್ವಯಿಸುವುದಿಲ್ಲ", "Not applicable"),
    ("one two three four five six / ಒಂದು", "one two three four five six"),             # 6 words: still an option label
    ("one two three four five six seven / ಒಂದು", None),                                # 7 words: free text
    ("I like teaching / ಮಕ್ಕಳಿಗೆ ಕಲಿಸುವುದು ಇಷ್ಟ ಮತ್ತು ಶಾಲೆಯ ಬಗ್ಗೆ ಹೆಚ್ಚು ಹೇಳಬೇಕು", None),    # native part far longer than 3x
    ("No/ಇಲ್ಲ ಇಲ್ಲ ಇಲ್ಲ ಇಲ್ಲ ಇಲ್ಲ ಇಲ್ಲ", None),                                       # 2 letters, 21 native characters
])
def test_slash_form_is_bounded(text, expected):
    assert classify.bilingual_english(text) == expected


@pytest.mark.parametrize("text, hint, expected", [
    ("No/ಇಲ್ಲ", None, "No"), ("Yes / ಹೌದು", None, "Yes"), ("no / ಇಲ್ಲ", None, "no"), ("Male / पुरुष", "hi", "Male"),
    ("Government school / ಸರ್ಕಾರಿ ಶಾಲೆ", None, "Government school"),      # in the dictionary below
    ("School / में शिक्षक नहीं हैं", "hi", None),                           # the shape, but a sentence
    ("Government-aided / ಸರ್ಕಾರಿ ಅನುದಾನಿತ", None, None),                  # a bilingual shape that is not a known option
    ("Yes/ಇಲ್ಲ", None, None),                                              # a known native label with another English half
    ("No ಇಲ್ಲ", None, None), ("ಇಲ್ಲ", None, None), ("good school", None, None),
])
def test_known_bilingual_english(text, hint, expected):
    dictionary = {"kn": {"ಸರ್ಕಾರಿ ಶಾಲೆ": "Government school"}}
    assert classify.known_bilingual_english(text, hint, dictionary) == expected


# --- Romanized signal -----------------------------------------------------------------------------------------------

def test_strong_signal_names_the_language_from_the_words():
    assert classify.romanized_signal("mujhe padhai accha hai") == ("strong", "hi")
    assert classify.romanized_signal("nanage shaale ishta illa ide") == ("strong", "kn")
    assert classify.romanized_signal("majhe shikshan changle ahe") == ("strong", "mr")
    assert classify.romanized_signal("naaku badi ishtam ledu") == ("strong", "te")


def test_one_marker_word_is_strong_only_when_it_is_a_third_of_the_text():
    assert classify.romanized_signal("illa")[0] == "strong"
    assert classify.romanized_signal("school is very good illa")[0] != "strong"


@pytest.mark.parametrize("text", ["Back ache", "1 mile", "Hum", "Pan", "Kay", "Mai", "Ka", "Mule", "Mere", "Ho", "Pan card",
                                  "He is so good to me", "Do we have an exam"])
def test_english_that_collides_with_romanized_markers_is_not_romanized(text):
    assert classify.romanized_signal(text)[0] != "strong"


def test_no_marker_is_a_short_word_of_everyday_english():
    removed = "ache mile hum pan mule kay mai ka mere ho me so do to the he no an am are".split()
    for words in classify.ROMAN_MARKERS.values():
        assert not set(removed) & set(words)


def test_markers_that_are_english_dictionary_words_stay_only_when_not_everyday_english():
    classify.set_english_words_loader(None)
    packaged = classify.get_english_words()
    short_in_list = {w for words in classify.ROMAN_MARKERS.values() for w in words if len(w) <= 4 and w in packaged}
    assert short_in_list <= {
        "ani", "dene", "hain", "hoga", "ide", "ko", "koi", "lena", "madi", "maga", "maza", "mein", "naa", "sab", "se", "tha",
        "wale", "wali"}                                    # in the dictionary file only as rare words / names: reviewed one by one


@pytest.mark.parametrize("text, language", [
    ("Paise nahi hain", "hi"), ("Nahi", "hi"), ("Nahin", "hi"), ("Hai", "hi"), ("Kya", "hi"), ("Aur", "hi"), ("Bahut", "hi"),
    ("Accha", "hi"), ("Illa", "kn"), ("Ledu", "te"), ("Ahe", "mr"), ("nahi", "hi"),
])
def test_unambiguous_markers_stay_strong_alone_and_in_short_texts(text, language):
    assert classify.romanized_signal(text) == ("strong", language)


@pytest.mark.parametrize("text", ["Se", "Ko", "Sab", "Tha", "Ani"])
def test_other_marker_hits_alone_are_not_strong_in_a_one_word_text(text):
    assert classify.romanized_signal(text)[0] != "strong"


def test_a_marker_hit_in_a_two_word_text_is_still_strong():
    assert classify.romanized_signal("School ko") == ("strong", "hi")


def test_weak_signal_needs_three_words_mostly_not_english():
    assert classify.romanized_signal("blorp zinta frewq") == ("weak", None)
    assert classify.romanized_signal("blorp zinta") == ("none", None)            # too short
    assert classify.romanized_signal("the school is good") == ("none", None)
    assert classify.romanized_signal("school is blorp zinta") == ("none", None)    # only 50% unknown


def test_short_words_do_not_count_as_unknown():
    assert classify.romanized_signal("xy zq wv") == ("none", None)


def test_english_text_is_none():
    assert classify.romanized_signal("we like teachers and teaching") == ("none", None)


@pytest.mark.parametrize("text", ["blorp@zinta.example frewq mnop", "see https://zinta.example frewq", "www.blorp.example frewq mnop"])
def test_emails_and_urls_are_never_romanized(text):
    assert classify.romanized_signal(text) == ("none", None)


def test_empty_word_list_gives_no_weak_signal():
    classify.set_english_words_loader(lambda: set())
    assert classify.romanized_signal("blorp zinta frewq") == ("none", None)


def test_word_list_can_be_passed_directly():
    assert classify.romanized_signal("blorp zinta frewq", english_words={"blorp", "zinta", "frewq"}) == ("none", None)


def test_roman_language_words_first_then_hint():
    assert classify.roman_language("kn", "hi") == "kn"
    assert classify.roman_language(None, "te") == "te"
    assert classify.roman_language(None, "ta") is None      # no marker list for Tamil: not guessed
    assert classify.roman_language(None, None) is None


# --- English word list ----------------------------------------------------------------------------------------------

def test_packaged_word_list_loads_once_and_is_overridable():
    classify.set_english_words_loader(None)
    words = classify.get_english_words()
    assert len(words) > 100_000
    assert "school" in words and "blorp" not in words
    assert all(w.isascii() and w.isalpha() and w == w.lower() for w in list(words)[:2000])
    assert classify.get_english_words() is words          # cached
    classify.set_english_words_loader(lambda: ENGLISH)
    assert classify.get_english_words() == frozenset(ENGLISH)


# --- short labels and tidy rules ------------------------------------------------------------------------------------

def test_option_overrides_win_over_the_machine_output():
    assert classify.tidy_short("ಹೌದು", "Yeah") == ("Yes", True)
    assert classify.tidy_short("ಹೌದು.", "Yes") == ("Yes", False)
    assert classify.tidy_short("नहीं ", "Not") == ("No", True)


def test_leading_the_is_dropped_on_short_labels_but_a_is_part_of_the_meaning():
    assert classify.tidy_short("ಕೆಲಸ", "The work") == ("Work", True)
    assert classify.tidy_short("ಕೆಲಸ", "Work") == ("Work", False)
    assert classify.tidy_short("ಕೆಲಸ", "The big school building") == ("The big school building", False)    # more than 3 words
    assert classify.tidy_short("x" * 41, "The work") == ("The work", False)                                  # not a short label
    # "A little" and "Little" mean opposite things: an "a" is never stripped
    for english in ("A lot", "A little", "A few", "a farmer"):
        assert classify.tidy_short("ಕೆಲಸ", english) == (english, False)


def test_clean_location_capitalises_lower_case_words_and_leaves_a_word_with_a_capital_alone():
    assert classify.clean_location("  andhra  pradesh ") == "Andhra Pradesh"
    assert classify.clean_location("mysuru") == "Mysuru"
    assert classify.clean_location("ranga-reddy") == "Ranga-Reddy"
    assert classify.clean_location("bengaluru (urban)") == "Bengaluru (Urban)"
    # acronyms and a spelling that already has capitals stay as typed
    for text in ("YSR Kadapa", "SPSR Nellore", "NTR", "Y.S.R. Kadapa", "Bengaluru (Urban)", "Ranga-Reddy", "Andhra PRADESH"):
        assert classify.clean_location(text) == text


def test_english_plurals_and_past_forms_are_english_not_weakly_romanized():
    import gzip
    from pathlib import Path
    packaged = Path(classify.__file__).parent / "data" / "english_words.txt.gz"      # the real list (the module's fixture fakes a tiny one)
    with gzip.open(packaged, "rt", encoding="ascii", errors="ignore") as handle:
        real = frozenset(w.strip().lower() for w in handle if w.strip())
    for text in ("Teachers and students", "Parents teachers meetings", "Exams and schools", "Students studied hard"):
        assert classify.romanized_signal(text, real) == (classify.SIGNAL_NONE, None), text
    # real Romanized text is still found
    assert classify.romanized_signal("shikshak bahut achhe hain lekin padhai kam", real)[0] != classify.SIGNAL_NONE


def test_nearly_identical_uses_normalised_text():
    assert classify.nearly_identical("Good School!", "good  school")
    assert not classify.nearly_identical("blorp zinta frewq", "the child likes school")
