"""
tools/translate_gforms_csv.py (the offline helper that writes an English copy of a Google Forms CSV): a bad answer of the
service must end as a recorded failure, never as a crash or as a silent "ok". Pure tests: the HTTP call and the sleeps
are replaced, SYNTHETIC text only, files in a temporary folder.
"""
import argparse
import csv
import importlib.util
import json
import urllib.request
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "translate_gforms_csv.py"
spec = importlib.util.spec_from_file_location("translate_gforms_csv_under_test", TOOL)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


def _response(output):
    return {"pipelineResponse": [{"output": output}]}


# ------------------------------------------------------------------------------------------------ the answer of the service

@pytest.mark.parametrize("output", [None, "text", 5, [None], ["x"], [[]], [{"target": ""}], [{"target": "   "}],
                                    [{"target": []}], [{"target": 7}], [{}]])
def test_a_malformed_output_is_a_bhashini_error(output):
    with pytest.raises(tool.BhashiniError):
        tool.Bhashini._outputs(_response(output), 1)


def test_a_valid_output_is_returned_and_a_wrong_count_is_an_error():
    assert tool.Bhashini._outputs(_response([{"target": "Hello"}, {"target": ["Bye"]}]), 2) == ["Hello", "Bye"]
    with pytest.raises(tool.BhashiniError, match="asked for 2 outputs"):
        tool.Bhashini._outputs(_response([{"target": "Hello"}]), 2)


class _Body:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _client(monkeypatch, bodies):
    sent = []
    monkeypatch.setattr(tool.time, "sleep", lambda seconds: None)

    def urlopen(request, timeout=None):
        sent.append(request)
        return _Body(bodies[min(len(sent), len(bodies)) - 1])
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return tool.Bhashini("token", pause=0, retries=3), sent


@pytest.mark.parametrize("body", [b"<html>gateway</html>", b"", b"\xff\xfe not utf-8"])
def test_an_http_200_that_is_not_json_is_retried_then_a_bhashini_error(monkeypatch, body):
    client, sent = _client(monkeypatch, [body])
    with pytest.raises(tool.BhashiniError, match="not valid JSON"):
        client.translate(["x"], "hi")
    assert len(sent) == 3                      # the bounded number of retries, then it gives up


def test_a_json_answer_after_a_bad_one_succeeds(monkeypatch):
    good = json.dumps(_response([{"target": "Hello"}])).encode("utf-8")
    client, sent = _client(monkeypatch, [b"<html>", good])
    assert client.translate(["x"], "hi") == ["Hello"]
    assert len(sent) == 2


# ------------------------------------------------------------------------------------------------ the whole run

class _Failing:
    """A client for which every call fails."""
    calls = 0

    def translate(self, texts, src, tgt="en"):
        self.calls += 1
        raise tool.BhashiniError("HTTP 503: down")

    transliterate = translate


class _Working(_Failing):
    def translate(self, texts, src, tgt="en"):
        self.calls += 1
        return [f"EN[{t}]" for t in texts]

    transliterate = translate


def _run(tmp_path, client):
    source = tmp_path / "Synthetic Youth Responses.csv"
    with source.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["प्रश्न नंबर एक है", "Language"])
        writer.writerow(["We like the school", "English"])
    args = argparse.Namespace(batch=10, include_weak=False, force=True)
    code = tool.mode_run([source], client, tool.Cache(tmp_path / "cache.json"), args)
    audit = next((tmp_path / tool.AUDIT_DIR).glob("*audit.csv"))
    return code, list(csv.reader(audit.open(encoding="utf-8")))


def test_a_header_that_could_not_be_translated_is_an_error_in_the_audit_and_in_the_exit_code(tmp_path):
    code, audit = _run(tmp_path, _Failing())
    header_rows = [row for row in audit if row[3] == "header"]
    assert len(header_rows) == 1 and header_rows[0][7].startswith("error: header translation failed")
    assert "native header kept" in header_rows[0][7]
    assert code == 1


def test_a_header_that_was_translated_is_not_an_error(tmp_path):
    code, audit = _run(tmp_path, _Working())
    header_rows = [row for row in audit if row[3] == "header"]
    assert len(header_rows) == 1 and not header_rows[0][7].startswith("error")
    assert code == 0


# ------------------------------------------------------------------------------------------------ bilingual options

@pytest.mark.parametrize("text, expected", [
    ("No/ಇಲ್ಲ", "No"), ("Yes / ಹೌದು", "Yes"), ("Male / पुरुष", "Male"),
    ("School में शिक्षक नहीं हैं", None),            # no slash: free text, never cut down to its English start
    ("School / में शिक्षक नहीं हैं", None),           # the shape, but not a known option
    ("Yes/ಇಲ್ಲ", None),                              # a known native label with another English half
    ("ಇಲ್ಲ", None), ("good school", None),
])
def test_only_a_known_bilingual_option_is_cut_to_its_english_part(text, expected):
    assert tool.known_bilingual_english(text, "kn") == expected


def _plan(cells, header=("Language", "Question", "State")):
    rows = [[*cells]]
    return tool.Plan(Path("youth_kn.csv"), list(header), rows)


def test_a_sentence_after_an_english_word_is_sent_to_translation_not_kept_as_that_word():
    plan = _plan(["kn", "School में शिक्षक नहीं हैं", "x"])
    plan.plan_cells({}, include_weak=False)
    assert (0, 1) not in plan.direct and (0, 1) in plan.actions
    plan = _plan(["kn", "School / में शिक्षक नहीं हैं", "x"])
    plan.plan_cells({}, include_weak=False)
    assert (0, 1) not in plan.direct and (0, 1) in plan.actions


def test_a_known_bilingual_option_still_needs_no_call_and_a_place_name_keeps_its_english_half():
    plan = _plan(["kn", "No/ಇಲ್ಲ", "Karnataka / ಕರ್ನಾಟಕ"])
    plan.plan_cells({}, include_weak=False)
    assert plan.direct[(0, 1)] == "No" and (0, 1) not in plan.actions
    assert plan.direct[(0, 2)] == "Karnataka" and (0, 2) not in plan.actions       # the State column
