"""
Tests of migrate-scripts/reprocess_feedback_extraction.py (re-extraction with the latest active config, around
tools/run_feedback_extraction.py): which personas it picks, the preflight, the commands it hands to the tool,
--retry-failed, and the exit codes. The tool, the database and the retry endpoint are fakes: no subprocess, no LLM,
no network.
"""
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


script = _load("reprocess_feedback_extraction", ROOT / "migrate-scripts" / "reprocess_feedback_extraction.py")
tool = _load("run_feedback_extraction_for_reprocess", ROOT / "tools" / "run_feedback_extraction.py")

PERSONAS = ["Educator_Voice", "General_Public_Voice", "Parent_Voice", "Youth_Voice"]


def _entry(session_type, version=2, prompt=True):
    config = {"fields": [{"name": "a"}, {"name": "b"}]}
    if prompt:
        config["prompt_name"] = f"Feedback Metadata Extraction - {session_type}"
    return {"session_type": session_type, "program_id": "p-" + session_type, "version": version,
            "change_note": f"latest {session_type}", "config": config}


def _entries():
    return [_entry(st) for st in PERSONAS]


def _prompts(entries):
    return {e["config"]["prompt_name"]: {"version": 3, "change_note": "latest prompt"}
            for e in entries if "prompt_name" in e["config"]}


class FakeTool:
    """The tool: show-config answers from `entries`, run answers `run_result` (or fails for `fail_run`)."""

    def __init__(self, entries, run_result=None, fail_run=()):
        self.entries, self.calls, self.fail_run = entries, [], set(fail_run)
        self.run_result = run_result or {"submissions": {"selected": 3, "processed": 3, "failed": 0}, "fields": {}}

    def __call__(self, args):
        self.calls.append(list(args))
        if args[0] == "show-config":
            wanted = args[2] if len(args) > 2 else None
            hits = [e for e in self.entries if wanted is None or e["session_type"] == wanted]
            return subprocess.CompletedProcess(args, 0, json.dumps(hits), "")
        st = args[args.index("--session-type") + 1]
        if st in self.fail_run:
            return subprocess.CompletedProcess(args, 1, "", "error: RuntimeError: boom")
        return subprocess.CompletedProcess(args, 0, json.dumps(dict(self.run_result, session_type=st)), "")

    def runs(self):
        return [c[c.index("--session-type") + 1] for c in self.calls if c[0] == "run"]


def _args(*argv):
    return script.build_parser().parse_args(["--tenant-code", "mitra", *argv])


def _database(prompts, failed=()):
    def database(args, session_types, prompt_names, want_failed):
        return prompts, [f for f in failed if f["session_type"] in session_types] if want_failed else []
    return database


FAILED = [{"submission_id": "s1", "session_id": "x1", "tenant_code": "mitra", "session_type": "Youth_Voice"},
          {"submission_id": "s2", "session_id": "x2", "tenant_code": "mitra", "session_type": "Parent_Voice"}]


# ------------------------------------------------------------------------------------------------ parser and commands

@pytest.mark.parametrize("flag", ["--session-type", "--session_type", "--persona"])
def test_the_session_type_can_be_given_under_each_spelling(flag):
    assert _args(flag, "Youth_Voice").personas == ["Youth_Voice"]
    assert _args(flag, "Youth_Voice", "--session-type", "Parent_Voice").personas == ["Youth_Voice", "Parent_Voice"]
    entries = _entries()
    fake = FakeTool(entries)
    code, report = script.execute(_args("--apply", flag, "Youth_Voice"), runner=fake, database=_database(_prompts(entries)))
    assert code == script.EXIT_OK and report["personas"] == ["Youth_Voice"] and fake.runs() == ["Youth_Voice"]


def test_the_tenant_is_required_and_any_persona_key_is_accepted():
    with pytest.raises(SystemExit):
        script.build_parser().parse_args([])
    args = _args("--persona", "Youth_Voice", "--persona", "Student_Voice")
    assert args.personas == ["Youth_Voice", "Student_Voice"] and args.apply is False and args.retry_failed is False


@pytest.mark.parametrize("argv", [[], ["--dry-run"], ["--limit", "20", "--concurrency", "2", "--model", "m/x"]])
def test_every_run_command_is_accepted_by_the_tools_own_parser_and_redoes_every_session(argv):
    args = _args("--apply", *argv)
    for st in PERSONAS:
        parsed = tool.build_parser().parse_args(script.run_command(st, args))
        assert (parsed.command, parsed.tenant_code, parsed.session_type) == ("run", "mitra", st)
        assert parsed.only_unprocessed is False                        # every session, not only the unprocessed ones
        assert parsed.dry_run is ("--dry-run" in argv)
        assert parsed.limit == (20 if "--limit" in argv else None) and parsed.model == ("m/x" if "--model" in argv else None)


def test_show_config_is_accepted_by_the_tools_own_parser():
    fake = FakeTool(_entries())
    script.show_config(fake)
    assert tool.build_parser().parse_args(fake.calls[0]).command == "show-config"


# ------------------------------------------------------------------------------------------------ preflight

def test_the_preflight_reports_the_config_and_prompt_versions_that_will_be_used():
    entries = _entries()
    problems, rows = script.check_persona("Youth_Voice", [entries[3]], _prompts(entries))
    assert problems == []
    assert rows == [{"session_type": "Youth_Voice", "program_id": "p-Youth_Voice", "config_version": 2,
                     "config_change_note": "latest Youth_Voice",
                     "prompt_name": "Feedback Metadata Extraction - Youth_Voice", "prompt_version": 3,
                     "prompt_change_note": "latest prompt", "fields": 2}]


def test_no_config_no_prompt_name_or_no_active_prompt_fails_the_preflight():
    assert script.check_persona("Youth_Voice", [], {})[0] == ["Youth_Voice: no active extraction config"]
    problems, _ = script.check_persona("Youth_Voice", [_entry("Youth_Voice", prompt=False)], {})
    assert any("names no prompt" in p for p in problems)
    problems, _ = script.check_persona("Youth_Voice", [_entry("Youth_Voice")], {})
    assert any("has no active version" in p for p in problems)


# ------------------------------------------------------------------------------------------------ execute

def test_by_default_every_persona_with_an_active_config_is_reprocessed():
    entries = _entries()
    fake = FakeTool(entries)
    code, report = script.execute(_args("--apply"), runner=fake, database=_database(_prompts(entries)))
    assert code == script.EXIT_OK and report["personas"] == PERSONAS and fake.runs() == PERSONAS
    assert set(report["runs"]) == set(PERSONAS)


def test_a_named_persona_without_an_active_config_fails_the_preflight():
    entries = _entries()
    fake = FakeTool(entries)
    code, report = script.execute(_args("--apply", "--persona", "Student_Voice"), runner=fake,
                                  database=_database(_prompts(entries)))
    assert code == script.EXIT_PREFLIGHT and fake.runs() == []
    assert report["preflight"]["problems"] == ["Student_Voice: no active extraction config"]


def test_no_active_config_at_all_fails_the_preflight():
    code, report = script.execute(_args("--apply"), runner=FakeTool([]), database=_database({}))
    assert code == script.EXIT_PREFLIGHT and report["preflight"]["ok"] is False


def test_without_apply_only_the_preflight_runs():
    entries = _entries()
    fake = FakeTool(entries)
    code, report = script.execute(_args("--retry-failed"), runner=fake, database=_database(_prompts(entries), FAILED),
                                  poster=lambda *a: pytest.fail("no retry without --apply"))
    assert code == script.EXIT_OK and fake.runs() == []
    assert report["preflight"]["ok"] is True and report["retry_failed"] == {"failed_sessions": 2}


def test_a_failed_preflight_runs_nothing_and_exits_2():
    entries = _entries()
    prompts = _prompts(entries)
    prompts["Feedback Metadata Extraction - Parent_Voice"] = None
    fake = FakeTool(entries)
    code, report = script.execute(_args("--apply", "--retry-failed"), runner=fake, database=_database(prompts, FAILED),
                                  poster=lambda *a: pytest.fail("no retry after a failed preflight"))
    assert code == script.EXIT_PREFLIGHT and fake.runs() == [] and "runs" not in report
    assert any(p.startswith("Parent_Voice") for p in report["preflight"]["problems"])


def test_apply_retries_the_failed_sessions_first_then_runs_every_persona():
    entries = _entries()
    fake = FakeTool(entries)
    posted = []

    def poster(url, token, session):
        posted.append((url, token, session["submission_id"], fake.runs() == []))
        return None
    code, report = script.execute(_args("--apply", "--retry-failed"), runner=fake,
                                  database=_database(_prompts(entries), FAILED), poster=poster, token="t0k")
    assert code == script.EXIT_OK
    assert [(p[0], p[1], p[2]) for p in posted] == [
        ("http://localhost:8000/v1/retry-step", "t0k", "s1"), ("http://localhost:8000/v1/retry-step", "t0k", "s2")]
    assert all(p[3] for p in posted)                                   # every retry happened before the first run
    assert report["retry_failed"] == {"failed_sessions": 2, "by_persona": {"Youth_Voice": 1, "Parent_Voice": 1},
                                      "retried": 2, "errors": {}}
    assert fake.runs() == PERSONAS


def test_dry_run_skips_the_retry_and_passes_dry_run_to_the_tool():
    entries = _entries()
    fake = FakeTool(entries)
    code, report = script.execute(_args("--apply", "--dry-run", "--retry-failed", "--persona", "Youth_Voice"),
                                  runner=fake, database=_database(_prompts(entries), FAILED),
                                  poster=lambda *a: pytest.fail("no retry with --dry-run"))
    assert code == script.EXIT_OK and report["mode"] == "dry run"
    assert report["retry_failed"] == {"failed_sessions": 1, "skipped": "--dry-run: nothing retried"}
    assert fake.runs() == ["Youth_Voice"] and "--dry-run" in fake.calls[-1]


def test_a_failed_session_a_failed_run_or_a_failed_retry_exits_1_and_the_other_personas_still_run():
    entries = _entries()
    fake = FakeTool(entries, run_result={"submissions": {"selected": 2, "processed": 1, "failed": 1}}, fail_run={"Parent_Voice"})
    code, report = script.execute(_args("--apply"), runner=fake, database=_database(_prompts(entries)))
    assert code == script.EXIT_FAILED and len(fake.runs()) == 4
    assert report["runs"]["Parent_Voice"] == {"error": "error: RuntimeError: boom"}
    code, report = script.execute(_args("--apply", "--retry-failed"), runner=FakeTool(entries),
                                  database=_database(_prompts(entries), FAILED), poster=lambda *a: "HTTP 404", token="t")
    assert code == script.EXIT_FAILED and report["retry_failed"]["errors"] == {"HTTP 404": 2}


def test_the_report_is_written_as_json(tmp_path):
    path = script.write_report({"tenant_code": "mitra", "runs": {}}, tmp_path / "logs")
    assert path.parent == tmp_path / "logs" and path.name.startswith("reprocess_feedback_extraction_")
    assert json.loads(path.read_text()) == {"runs": {}, "tenant_code": "mitra"}
