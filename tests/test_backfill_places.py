"""
Tests of migrate-scripts/backfill_places.py: the pure parts (state mapping, the rules on the LLM answer, grouping)
the apply choice (what_to_write), and the dry run with a fake connection and a fake LLM.
No database, no real LLM call here.
"""
import importlib.util
import json
from pathlib import Path

import pytest

from tests.seed_support import (
    PERSONAS, extraction_config_v1, place_lists, with_place_lists,
)

ROOT = Path(__file__).resolve().parent.parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


script = _load("backfill_places", ROOT / "migrate-scripts" / "backfill_places.py")
YOUTH = next(name for name, p in PERSONAS.items() if p["session_type"] == "Youth_Voice")


def test_group_key_ignores_case_and_spaces():
    assert script.group_key(" Bihar ", "West Champaran") == script.group_key("bihar", "west champaran ")
    assert script.group_key(None, None) == script.group_key("", " ")


def test_group_key_keeps_the_two_answers_apart():
    assert script.group_key("Bihar | Karnataka", "Bengaluru Urban") != script.group_key("Bihar", "Karnataka | Bengaluru Urban")


def _ans(state, district, confidence=None, justification=None, state_status="extracted", district_status="extracted"):
    """A reading (after the answer check) of one group."""
    return script.Reading(script.Field(state, state_status, None, None),
                          script.Field(district, district_status, justification, confidence))


def _live(state, district):
    """What the answer check makes of an LLM answer (no LLM, no database)."""
    from app.services.feedback_extraction import complete_result, parse_extraction_config, parse_model_response
    config = parse_extraction_config(script.place_part(with_place_lists(extraction_config_v1(YOUTH))), place_lists())
    answer = json.dumps({"fields": {"state": {"value": state, "confidence": 0.9, "justification": "s"},
                                    "district": {"value": district, "confidence": 0.8, "justification": "d"}},
                         "pii": {"detected": False, "types": []}})
    return script.reading_of(complete_result(config, None, parse_model_response(answer, config, require_pii=False)))


@pytest.mark.parametrize("state, district, expected", [
    ("Bihar", "west champaran", (("Bihar", "extracted"), ("Pashchim Champaran", "extracted"))),
    ("Bihar", "Chennai", (("Bihar", "extracted"), ("Unmapped", "unmapped"))),
    ("Bihar", "Invalid response", (("Bihar", "extracted"), ("Invalid response", "unmapped"))),
    ("Bihar", "Prefer not to say", (("Bihar", "extracted"), ("Prefer not to say", "extracted"))),
    ("Outside India", "Outside India", (("Outside India", "extracted"), ("Outside India", "extracted"))),
    ("Not answered", "Not answered", (("Not answered", "not_provided"), ("Not answered", "not_provided"))),
    ("Unmapped", "Patna", (("Unmapped", "unmapped"), ("Patna", "extracted"))),
])
def test_the_answer_is_what_new_chats_get(state, district, expected):
    found = _live(state, district)
    assert ((found.state.value, found.state.status), (found.district.value, found.district.status)) == expected
    assert found.district.confidence == 0.8


class _FakeCon:
    """Just enough of an asyncpg connection for prepare(); it must write nothing."""
    def __init__(self, rows):
        self.rows = rows
        self.writes = []

    async def execute(self, *args):
        self.writes.append(args)

    async def executemany(self, *args):
        self.writes.append(args)

    async def fetch(self, sql, *args):
        return self.rows


def _row(sid, rs, rd):
    return {"session_id": sid, "tenant_code": "mitra", "raw_state": rs, "raw_district": rd,
            "state": "Bihar", "district": rd}


ROWS = [_row("1", "bihar", "west champaran"), _row("2", "Bihar", "West Champaran "), _row("3", "bihar", "my village")]
UNMAPPED = _ans("Bihar", "Unmapped", district_status="unmapped")


def _dry_run(monkeypatch, tmp_path, use_llm, replies=None, rows=ROWS):
    """replies: what the fake LLM gives per call, in order (an Exception is raised); default: always Unmapped."""
    asked = []
    replies = list(replies or [])

    async def fake_rules(con, tenant):
        return script.Rules(None, "", "", {}, False, "Youth metadata extraction", 3)

    async def fake_llm(raw_state, raw_district, rules, model):
        asked.append((rules.name, raw_district))
        reply = replies.pop(0) if replies else UNMAPPED
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(script, "LLM_WAIT_SECONDS", 0)
    monkeypatch.setattr(script, "load_rules", fake_rules)
    monkeypatch.setattr(script, "ask_llm", fake_llm)
    con = _FakeCon(rows)
    import asyncio
    result = asyncio.run(script.prepare(con, "mitra", use_llm, None, None, 1, tmp_path))   # one at a time: replies in order
    plan = json.loads(Path(result["plan"]).read_text())
    return result, asked, plan, con.writes


def test_llm_decides_every_group_and_the_plan_is_a_json_file(monkeypatch, tmp_path):
    result, asked, plan, writes = _dry_run(monkeypatch, tmp_path, use_llm=True)
    assert result["groups"] == 2 and len(asked) == 2 and result["llm_calls"] == 2   # one call per group
    assert writes == []                                                              # dry run writes no table
    assert [f.name for f in tmp_path.iterdir()] == [Path(result["plan"]).name]       # only the plan JSON
    assert plan["tenant_code"] == "mitra" and result["rules_from"] == "Youth metadata extraction v3"
    # every session gets the LLM's checked answer as it is, with its status
    assert {p["session_id"]: (p["new_district"], p["district_status"]) for p in plan["sessions"]} == \
        {"1": ("Unmapped", "unmapped"), "2": ("Unmapped", "unmapped"), "3": ("Unmapped", "unmapped")}


def test_no_llm_flag_means_no_call_and_an_empty_plan(monkeypatch, tmp_path):
    result, asked, plan, writes = _dry_run(monkeypatch, tmp_path, use_llm=False)
    assert asked == [] and writes == [] and plan["sessions"] == []


def test_a_failed_or_unreadable_answer_is_tried_again(monkeypatch, tmp_path):
    from app.services.feedback_extraction import ExtractionOutputError
    # first group asked first (2 sessions): an error, then a good answer
    result, asked, plan, _ = _dry_run(monkeypatch, tmp_path, use_llm=True,
                                      replies=[RuntimeError("cut"), UNMAPPED])
    assert result["llm_failed"] == 0 and result["llm_calls"] == 3 and len(plan["sessions"]) == 3


def test_two_failed_tries_leave_the_group_out_of_the_plan(monkeypatch, tmp_path):
    from app.services.feedback_extraction import ExtractionOutputError
    result, asked, plan, _ = _dry_run(monkeypatch, tmp_path, use_llm=True,
                                      replies=[ExtractionOutputError("junk"), RuntimeError("cut")])
    assert result["llm_failed"] == 1 and result["llm_calls"] == 3             # 2 tries + 1 for the other group
    assert {p["session_id"] for p in plan["sessions"]} == {"3"}             # the 2 sessions of the failed group wait


class _RulesCon:
    """RULES_CONFIG gives the active Youth_Voice extraction config."""
    def __init__(self, row):
        self.row = row

    async def fetchrow(self, sql, tenant, session_type):
        assert session_type == "Youth_Voice" and "cv.is_active" in sql
        return self.row


def _patch_loaders(monkeypatch):
    import app.database.feedback_extraction_operations as ops

    async def lists(con, tenant, names):
        return place_lists()

    async def prompt(con, config):
        return {"system_prompt": "sys", "user_prompt": "user"}
    monkeypatch.setattr(ops, "load_place_lists", lists)
    monkeypatch.setattr(ops, "load_prompt_for_config", prompt)


def test_the_common_rules_come_from_the_youth_config(monkeypatch):
    import asyncio
    _patch_loaders(monkeypatch)
    con = _RulesCon({"name": "Youth metadata extraction", "version": 3,
                     "config": json.dumps(with_place_lists(extraction_config_v1(YOUTH)))})
    rules = asyncio.run(script.load_rules(con, "mitra"))
    assert (rules.name, rules.version) == ("Youth metadata extraction", 3)
    assert {f.name for f in rules.config.fields} <= {"state", "district"}      # only the place part


def test_a_config_without_the_lists_stops_the_run(monkeypatch):
    import asyncio
    _patch_loaders(monkeypatch)
    con = _RulesCon({"name": "Youth metadata extraction", "version": 2, "config": extraction_config_v1(YOUTH)})
    with pytest.raises(ValueError, match="v2 has no state/district list"):
        asyncio.run(script.load_rules(con, "mitra"))


def test_apply_keeps_the_config_version_and_prompt():
    assert "config_version_id" not in script.SET_VALUE and "prompt_version_id" not in script.SET_VALUE


def _plan(sid, old, new, raw=(None, None)):
    return {"session_id": sid, "raw_state": raw[0], "raw_district": raw[1], "old_state": old[0], "old_district": old[1],
            "new_state": new[0], "new_district": new[1]}


def test_status_is_written_as_the_plan_says():
    plan = [{**_plan("a", ("Bihar", "asdf"), ("Bihar", "Invalid response")), "district_status": "unmapped",
             "district_justification": "not a place", "district_confidence": 0.9}]
    writes, _ = script.what_to_write(plan, _rows("a", "Bihar", "asdf"))
    assert writes["district"] == [("a", "Invalid response", "unmapped", "not a place", 0.9)]
    assert "status = u.status" in script.SET_VALUE


def _rows(sid, state, district):
    rows = {}
    if state is not None:
        rows[(sid, "state")] = {"id": sid + "s", "value": state}
    if district is not None:
        rows[(sid, "district")] = {"id": sid + "d", "value": district}
    return rows


def test_what_to_write_only_changed_values_of_untouched_sessions():
    plan = [_plan("a", ("Bihar", "Chennai"), ("Bihar", "Unmapped")),                  # district only
            _plan("b", ("Orissa", "Not answered"), ("Odisha", "Not answered")),        # state only
            _plan("c", ("Bihar", "Gaya"), ("Bihar", "Unmapped")),                      # changed since the dry run
            _plan("d", ("Orissa", "Cuttack"), ("Odisha", "Kataka")),                   # already applied
            _plan("e", ("Orissa", None), ("Odisha", None))]                            # no district row
    current = {**_rows("a", "Bihar", "Chennai"), **_rows("b", "Orissa", "Not answered"),
               **_rows("c", "Bihar", "Patna"), **_rows("d", "Odisha", "Kataka"), **_rows("e", "Orissa", None)}
    writes, counts = script.what_to_write(plan, current)
    assert writes == {"state": [("b", "Odisha", None, None, None), ("e", "Odisha", None, None, None)],
                      "district": [("a", "Unmapped", None, None, None)]}
    assert counts == {"sessions_to_write": 3, "already_applied": 1, "changed_since_dry_run": 1}


def test_a_session_whose_raw_words_changed_is_not_written():
    plan = [_plan("a", ("Bihar", "Unmapped"), ("Bihar", "Patna"), raw=("Bihar", "Patnaa"))]
    current = {("a", "state"): {"value": "Bihar", "raw_value": "Bihar"},
               ("a", "district"): {"value": "Unmapped", "raw_value": "near river"}}
    writes, counts = script.what_to_write(plan, current)
    assert writes == {"state": [], "district": []} and counts["changed_since_dry_run"] == 1


def test_confidence_is_rounded_to_two_places():
    from types import SimpleNamespace
    result = SimpleNamespace(fields=[SimpleNamespace(field_name="state", value="Bihar", status="extracted", justification=None,
                                                     confidence=0.98999999),
                                     SimpleNamespace(field_name="district", value="Patna", status="extracted", justification=None,
                                                     confidence=None)])
    reading = script.reading_of(result)
    assert reading.state.confidence == 0.99 and reading.district.confidence is None


def test_the_place_words_go_to_the_prompt_as_a_short_chat():
    chat = script.place_conversation("Karanataka", "Ramanafgara")
    assert "Karanataka" in str(chat) and "Ramanafgara" in str(chat)


def test_apply_refuses_llm_and_limit(capsys):
    assert script.main(["--tenant-code", "mitra", "--apply", "plan.json", "--use-llm"]) == 2
    assert "--apply takes no" in capsys.readouterr().err
