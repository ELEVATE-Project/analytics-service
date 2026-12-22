#!/usr/bin/env python3
"""
Re-run the feedback metadata extraction of stored sessions with the LATEST (active) extraction config and prompt.

    python migrate-scripts/reprocess_feedback_extraction.py --tenant-code mitra                       # preflight only
    python migrate-scripts/reprocess_feedback_extraction.py --tenant-code mitra --apply --limit 20 --dry-run
    python migrate-scripts/reprocess_feedback_extraction.py --tenant-code mitra --apply --retry-failed
    python migrate-scripts/reprocess_feedback_extraction.py --tenant-code mitra --session-type Youth_Voice
    python migrate-scripts/reprocess_feedback_extraction.py --tenant-code mitra --apply --session-type Youth_Voice
    python migrate-scripts/reprocess_feedback_extraction.py --tenant-code mitra --apply --submission-id 11,189 --submission-id 12,221

The extraction itself is tools/run_feedback_extraction.py, called as a subprocess (`show-config`, then `run` once per
persona); this script adds what a reprocess needs around it:

1. Preflight (always, makes no LLM call): the personas are the ones given with --session-type (also spelled
   --session_type or --persona, repeatable), or by default every persona
   that has an active extraction config. Each must have an active extraction config, and the prompt each config names
   must have an active version. The report lists, per persona, the config version and prompt version that will be
   used. If one persona fails, nothing runs.
2. --retry-failed (with --apply, not with --dry-run): every feedback session of the selected personas whose status is
   'failed' is sent to POST /v1/retry-step, one session at a time, so its workflow status is set again by the normal
   path (the tool's `run` writes the extracted values but never changes a session's status).
   NOTE: a retried session runs the session's FULL workflow again, PII / abusive-language masking included.
3. --apply: `run_feedback_extraction.py run --metadata-only --temporal` for each selected persona, every session (never
   --only-unprocessed), so sessions that were already extracted are extracted again and their rows overwritten.
   METADATA ONLY: no feedback_pii_and_abusive_language_detection call is made; pii_detected, abusive_language and the
   stored masking results stay as they are. Each session runs as its own Temporal workflow
   FeedbackMetadataReextractionWorkflow, id feedback-metadata-reextract-<tenant>-<submission_id> (a worker with that
   workflow must be running); --no-temporal runs the same extraction in the tool's own process instead. --dry-run,
   --limit, --concurrency, --model and --workflow-timeout are passed through. Without --apply only the preflight runs.
   --submission-id (repeatable) limits the run, and --retry-failed, to those sessions. One flag is ONE id, exactly as
   stored: Mitra ids contain commas, so --submission-id 11,189 is the session '11,189', never 11 and 189. An id
   that is not a session of a persona is simply not selected for that persona.

The report holds the tool's aggregates only (counts per field and status, most frequent category labels): never
conversation text or respondent answers. It is printed and written to logs/reprocess_feedback_extraction_<UTC time>.json.
The exit code is 0 when everything ran, 2 when the preflight failed (nothing was run), 1 when a run or a retry failed.
The LLM is the application's (OPENROUTER_* settings): sessions go to an external provider, so confirm the approval
for the data before --apply without --dry-run.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent
TOOL = PROJECT_ROOT / "tools" / "run_feedback_extraction.py"
DEFAULT_LOG_DIR = (PROJECT_ROOT / "logs") if (PROJECT_ROOT / "logs").exists() else (BASE_DIR / "logs")

EXIT_OK, EXIT_FAILED, EXIT_PREFLIGHT = 0, 1, 2

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]
PromptVersions = Mapping[str, Optional[Mapping[str, Any]]]


# ------------------------------------------------------------------------------------------------ the tool

def run_tool(tool_args: Sequence[str]) -> "subprocess.CompletedProcess[str]":
    """tools/run_feedback_extraction.py with these arguments, from the project root, with this interpreter."""
    return subprocess.run([sys.executable, str(TOOL), *tool_args], cwd=str(PROJECT_ROOT),
                          capture_output=True, text=True, check=False)


def show_config(runner: Runner, session_type: Optional[str] = None) -> List[Dict[str, Any]]:
    """The active extraction configs (all personas, or one), as the tool's show-config prints them."""
    command = ["show-config"] + (["--session-type", session_type] if session_type is not None else [])
    done = runner(command)
    if done.returncode != 0:
        raise RuntimeError(f"show-config failed: {done.stderr.strip()[:500]}")
    return json.loads(done.stdout)


def run_command(session_type: str, args: argparse.Namespace) -> List[str]:
    """
    The `run` arguments for one persona: every session (never --only-unprocessed), metadata only (no masking call),
    through Temporal unless --no-temporal, and the pass-through options.
    """
    command = ["run", "--tenant-code", args.tenant_code, "--session-type", session_type, "--metadata-only"]
    if not getattr(args, "no_temporal", False):
        command.append("--temporal")
        if getattr(args, "workflow_timeout", None) is not None:
            command += ["--workflow-timeout", str(args.workflow_timeout)]
    if args.dry_run:
        command.append("--dry-run")
    for submission_id in dict.fromkeys(getattr(args, "submission_ids", None) or []):
        command += ["--submission-id", submission_id]
    if args.limit is not None:
        command += ["--limit", str(args.limit)]
    if args.concurrency is not None:
        command += ["--concurrency", str(args.concurrency)]
    if args.model is not None:
        command += ["--model", args.model]
    return command


# ------------------------------------------------------------------------------------------------ preflight

def group_by_persona(entries: Sequence[Mapping[str, Any]]) -> Dict[str, List[Mapping[str, Any]]]:
    grouped: Dict[str, List[Mapping[str, Any]]] = {}
    for entry in entries:
        grouped.setdefault(entry.get("session_type"), []).append(entry)
    return grouped


def prompt_name_of(entry: Mapping[str, Any]) -> Optional[str]:
    name = (entry.get("config") or {}).get("prompt_name")
    return name if isinstance(name, str) else None


def check_persona(session_type: str, entries: Sequence[Mapping[str, Any]],
                  prompts: PromptVersions) -> Tuple[List[str], List[Dict[str, Any]]]:
    """
    (problems, rows) of one persona: `entries` are its active extraction configs as show-config prints them (one per
    program), `prompts` maps a prompt name to its active version ({"version", "change_note"}; None: no active
    version). A row says which config version and prompt version the reprocess will use.
    """
    if len(entries) == 0:
        return [f"{session_type}: no active extraction config"], []
    problems: List[str] = []
    rows: List[Dict[str, Any]] = []
    for entry in entries:
        where = f"{session_type} (program {entry.get('program_id')}, config version {entry.get('version')})"
        name = prompt_name_of(entry)
        prompt = prompts.get(name) if name is not None else None
        if name is None:
            problems.append(f"{where}: the config names no prompt")
        elif prompt is None:
            problems.append(f"{where}: prompt {name!r} has no active version")
        fields = (entry.get("config") or {}).get("fields")
        rows.append({"session_type": session_type, "program_id": entry.get("program_id"),
                     "config_version": entry.get("version"), "config_change_note": entry.get("change_note"),
                     "prompt_name": name, "prompt_version": (prompt or {}).get("version"),
                     "prompt_change_note": (prompt or {}).get("change_note"),
                     "fields": len(fields) if isinstance(fields, list) else 0})
    return problems, rows


async def active_prompts(conn, prompt_names: Sequence[str]) -> Dict[str, Optional[Dict[str, Any]]]:
    rows = await conn.fetch(
        "SELECT p.name, pv.version, pv.change_note FROM prompts p "
        "JOIN prompt_version pv ON pv.prompt_id = p.id AND pv.is_active WHERE p.name = ANY($1::text[])",
        list(prompt_names))
    found: Dict[str, Optional[Dict[str, Any]]] = {name: None for name in prompt_names}
    for r in rows:
        found[r["name"]] = {"version": r["version"], "change_note": r["change_note"]}
    return found


# ------------------------------------------------------------------------------------------------ retry

async def failed_sessions(conn, tenant_code: str, session_types: Sequence[str],
                          submission_ids: Optional[Sequence[str]] = None) -> List[Dict[str, str]]:
    sql = ("SELECT submission_id, session_id, tenant_code, session_type FROM submissions "
           "WHERE tenant_code = $1 AND submission_type = 'feedback' AND status = 'failed' "
           "AND session_type = ANY($2::text[])")
    params: List[Any] = [tenant_code, list(session_types)]
    if submission_ids:
        params.append(list(submission_ids))
        sql += " AND submission_id = ANY($3::text[])"
    rows = await conn.fetch(sql + " ORDER BY session_type, submission_id", *params)
    return [dict(r) for r in rows]


def post_retry(api_url: str, token: str, session: Mapping[str, str]) -> Optional[str]:
    """POST /v1/retry-step for one session: None on success, else a short error (status or exception type)."""
    body = json.dumps({k: session[k] for k in ("submission_id", "session_id", "tenant_code")}).encode()
    request = urllib.request.Request(api_url, data=body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return None if 200 <= response.status < 300 else f"HTTP {response.status}"
    except Exception as exc:  # noqa: BLE001  the type only: a provider or server message is not printed
        return type(exc).__name__


def retry_failed(sessions: Sequence[Mapping[str, str]], api_url: str, token: str,
                 poster: Callable[[str, str, Mapping[str, str]], Optional[str]] = post_retry) -> Dict[str, Any]:
    errors: Dict[str, int] = {}
    retried = 0
    by_persona: Dict[str, int] = {}
    for session in sessions:
        by_persona[session["session_type"]] = by_persona.get(session["session_type"], 0) + 1
        error = poster(api_url, token, session)
        if error is None:
            retried += 1
        else:
            errors[error] = errors.get(error, 0) + 1
    return {"failed_sessions": len(sessions), "by_persona": by_persona, "retried": retried, "errors": errors}


# ------------------------------------------------------------------------------------------------ main

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tenant-code", required=True, help="tenant of the sessions, for example mitra")
    parser.add_argument("--session-type", "--session_type", "--persona", action="append", dest="personas",
                        metavar="SESSION_TYPE",
                        help="only this persona (session type), for example Youth_Voice (repeatable; default: every "
                             "persona with an active extraction config)")
    parser.add_argument("--submission-id", "--submission_id", type=_submission_id, action="append",
                        dest="submission_ids", metavar="ID",
                        help="only this session, exactly as stored (ids contain commas: 11,189 is ONE id); repeat the "
                             "flag for several (default: every session of the personas)")
    parser.add_argument("--apply", action="store_true",
                        help="run the extraction (without it only the preflight runs: no LLM call, nothing written)")
    parser.add_argument("--dry-run", action="store_true", help="passed to the tool: call the LLM but write nothing")
    parser.add_argument("--limit", type=_positive, help="passed to the tool: at most this many sessions per persona")
    parser.add_argument("--concurrency", type=_positive, help="passed to the tool: sessions in flight at once")
    parser.add_argument("--model", help="passed to the tool: LLM model for this run")
    parser.add_argument("--retry-failed", action="store_true",
                        help="before the run, send every failed feedback session of the personas to /v1/retry-step "
                             "(needs --apply; skipped with --dry-run). This runs the session's FULL workflow, PII / "
                             "abusive-language masking included")
    parser.add_argument("--no-temporal", action="store_true",
                        help="run the extraction in the tool's own process instead of one Temporal workflow per session")
    parser.add_argument("--workflow-timeout", type=_positive,
                        help="passed to the tool: seconds one session's workflow may take (default 3600)")
    parser.add_argument("--api-url", default="http://localhost:8000/v1/retry-step", help="the retry-step endpoint")
    parser.add_argument("--log-dir", type=Path, default=DEFAULT_LOG_DIR, help="where the JSON report is written")
    return parser


def _submission_id(text: str) -> str:
    """One submission id as stored (commas are part of it: '11,189'); surrounding spaces dropped, never empty."""
    value = text.strip()
    if value == "":
        raise argparse.ArgumentTypeError("a submission id cannot be empty")
    return value


def _positive(text: str) -> int:
    value = int(text)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


async def _database_steps(args: argparse.Namespace, session_types: Sequence[str], prompt_names: Sequence[str],
                          want_failed: bool) -> Tuple[PromptVersions, List[Dict[str, str]]]:
    import asyncpg
    from app.config import settings
    conn = await asyncpg.connect(settings.DATABASE_URL, timeout=10)
    try:
        prompts = await active_prompts(conn, prompt_names)
        ids = list(dict.fromkeys(getattr(args, "submission_ids", None) or [])) or None
        failed = await failed_sessions(conn, args.tenant_code, session_types, ids) if want_failed else []
        return prompts, failed
    finally:
        await conn.close()


def execute(args: argparse.Namespace, runner: Runner = run_tool,
            database: Callable[..., Any] = None,
            poster: Callable[[str, str, Mapping[str, str]], Optional[str]] = post_retry,
            token: Optional[str] = None) -> Tuple[int, Dict[str, Any]]:
    """The whole run; returns (exit code, report). `runner`, `database` and `poster` are replaced in the tests."""
    configs = group_by_persona(show_config(runner))
    session_types = list(dict.fromkeys(args.personas)) if args.personas else sorted(configs)
    report: Dict[str, Any] = {"tenant_code": args.tenant_code, "personas": session_types,
                              "mode": "preflight only" if not args.apply else ("dry run" if args.dry_run else "apply"),
                              "scope": "metadata extraction only (no PII / abusive-language masking call)",
                              "runner": "in-process" if getattr(args, "no_temporal", False) else "temporal",
                              "submission_ids": list(dict.fromkeys(getattr(args, "submission_ids", None) or [])) or "all",
                              "started_at": datetime.now(timezone.utc).isoformat()}
    if not session_types:
        report["preflight"] = {"ok": False, "problems": ["no persona has an active extraction config"], "configs": []}
        return EXIT_PREFLIGHT, report

    prompt_names = sorted({n for st in session_types for e in configs.get(st, []) if (n := prompt_name_of(e))})
    want_failed = args.retry_failed
    if database is None:
        prompts, failed = asyncio.run(_database_steps(args, session_types, prompt_names, want_failed))
    else:
        prompts, failed = database(args, session_types, prompt_names, want_failed)

    problems: List[str] = []
    rows: List[Dict[str, Any]] = []
    for st in session_types:
        p, r = check_persona(st, configs.get(st, []), prompts)
        problems += p
        rows += r
    report["preflight"] = {"ok": not problems, "problems": problems, "configs": rows}
    if problems:
        return EXIT_PREFLIGHT, report
    if want_failed:
        report["retry_failed"] = {"failed_sessions": len(failed)}
    if not args.apply:
        return EXIT_OK, report

    code = EXIT_OK
    if want_failed and not args.dry_run:
        if token is None:
            from app.config import settings
            token = settings.AUTH_TOKEN
        report["retry_failed"] = retry_failed(failed, args.api_url, token, poster)
        if report["retry_failed"]["errors"]:
            code = EXIT_FAILED
    elif want_failed:
        report["retry_failed"]["skipped"] = "--dry-run: nothing retried"

    runs: Dict[str, Any] = {}
    for st in session_types:
        done = runner(run_command(st, args))
        if done.returncode != 0:
            runs[st] = {"error": done.stderr.strip()[:500]}
            code = EXIT_FAILED
            continue
        result = json.loads(done.stdout)
        runs[st] = result
        if result.get("submissions", {}).get("failed", 0) > 0:
            code = EXIT_FAILED
    report["runs"] = runs
    return code, report


def write_report(report: Mapping[str, Any], log_dir: Path) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = log_dir / f"reprocess_feedback_extraction_{stamp}.json"
    path.write_text(json.dumps(report, indent=2, sort_keys=True, default=str), encoding="utf-8")
    return path


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.retry_failed and not args.apply:
        print("note: --retry-failed only counts the failed sessions without --apply", file=sys.stderr)
    if args.retry_failed:
        print("warning: --retry-failed re-runs the full workflow of each failed session, which includes the PII / "
              "abusive-language masking call", file=sys.stderr)
    sys.path.insert(0, str(PROJECT_ROOT))
    try:
        code, report = execute(args)
    except Exception as exc:  # noqa: BLE001
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_FAILED
    path = write_report(report, args.log_dir)
    print(json.dumps(report, indent=2, sort_keys=True, default=str))
    if code == EXIT_PREFLIGHT:
        print("PREFLIGHT FAILED: nothing was run. " + "; ".join(report["preflight"]["problems"]), file=sys.stderr)
    print(f"report: {path}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
