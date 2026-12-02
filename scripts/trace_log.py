#!/usr/bin/env python3
"""Append-only, hash-chained event trace for AI development records (record tiers L2 and L3).

Standard library only. Every line of ``trace.ndjson`` is one JSON event whose
``hash`` covers the previous line's hash, so ``verify`` detects any edit,
removal or reordering of history. ``seal`` adds a manifest holding the SHA-256
of every file in the task directory, which turns it into a self-contained capsule.

Commands:
    init     DIR [--title TEXT]        start a trace (the first append starts one too)
    append   DIR --type T --summary S  add one event (flags, or one JSON object on --stdin)
    render   DIR                       print the Markdown 过程轨迹 and 关键决策 tables
    summary  DIR [--max-chars N]       print a bounded digest, safe to re-inject into a prompt
    seal     DIR [--update]            write manifest.json; refuses a broken chain
    verify   DIR                       check the chain and, once sealed, the manifest

Exit codes: 0 success, 1 integrity failure, 2 usage error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import uuid
from collections import Counter
from datetime import datetime, timezone

TRACE_FILE = "trace.ndjson"
MANIFEST_FILE = "manifest.json"

# One event is one row of the Markdown table; longer text belongs in an evidence file.
MAX_SUMMARY_CHARS = 400
# Roughly a thousand tokens: small enough to re-inject without crowding out the task itself.
DEFAULT_SUMMARY_CHARS = 3000
# Smallest digest that still holds the head line and a few events.
MIN_SUMMARY_CHARS = 200
# Newest events kept in the "recent" section of a digest.
RECENT_EVENTS = 10
# Link of the first line of a chain: it has no predecessor.
GENESIS = None

EVENT_TYPES = ("exec", "file-write", "api-call", "decision", "human-override", "sub-agent", "missing")
OUTCOME_LABELS = {"ok": "成功", "fail": "失败", "partial": "部分完成", "skipped": "未执行", "missing": "未采集"}
OUTCOME_ALIASES = {"成功": "ok", "通过": "ok", "失败": "fail", "部分完成": "partial", "未执行": "skipped", "未采集": "missing"}
ACTORS = ("ai", "human", "sub-agent", "tool")
DEFAULT_ACTOR = {"human-override": "human", "sub-agent": "sub-agent"}
FLAG_FIELDS = ("type", "span", "summary", "outcome", "error", "reason", "actor", "target", "evidence", "ref")
FLAG_HELP = {
    "type": "one of: " + ", ".join(EVENT_TYPES),
    "span": "phase the event belongs to: 分析 / 设计 / 实现 / 验证 / 交付",
    "summary": "one line: what happened",
    "outcome": "ok | fail | partial | skipped | missing",
    "error": "for outcome=fail: what failed and why",
    "reason": "for skipped/missing: why it was not done or not observed",
    "actor": "one of: " + ", ".join(ACTORS),
    "target": "file, command target or endpoint the event touched",
    "evidence": "path of a file that holds the full output",
    "ref": "number of a related trajectory row, e.g. #2",
}


class UsageError(Exception):
    """The request is invalid; the message says how to fix it."""


class IntegrityError(Exception):
    """The trace no longer matches its own hashes; nothing may be built on it."""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _one_line(text):
    return " ".join(str(text).split())


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(prev_link, canonical_line):
    """A line is hashed together with the full hash of the line before it."""
    return hashlib.sha256(((prev_link or "") + "\n" + canonical_line).encode("utf-8")).hexdigest()


def trace_path(directory):
    return os.path.join(directory, TRACE_FILE)


def manifest_path(directory):
    return os.path.join(directory, MANIFEST_FILE)


def _git(directory, *args):
    """Run one git command and return its stdout, or None when git is missing or this is not a repository."""
    try:
        result = subprocess.run(
            ["git", "-C", directory, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return None
    return result.stdout if result.returncode == 0 else None


def git_head(directory):
    """Return the commit HEAD points at, or None outside a git repository."""
    shown = _git(directory, "rev-parse", "HEAD")
    return shown.strip() if shown is not None else None


def line_ending_warning(directory):
    """A note for ``seal`` when git may rewrite line endings, which would break the sealed file hashes."""
    shown = _git(directory, "check-attr", "text", "--", TRACE_FILE)
    if shown is None:
        return None
    if shown.strip().rsplit(":", 1)[-1].strip() == "unset":  # a `-text` rule already covers the directory
        return None
    # `--show-prefix` is the directory's own path from the repository root, in git's spelling,
    # so a shell path and a git path that look different still produce the right rule.
    prefix = (_git(directory, "rev-parse", "--show-prefix") or "").strip()
    return (
        "warning: git may convert line endings in this directory and the sealed hashes cover raw bytes; "
        f"add `{prefix}** -text` to .gitattributes before committing the capsule"
    )


def read_events(directory):
    path = trace_path(directory)
    if not os.path.exists(path):
        raise UsageError(f"no trace at {path}; run `append` to start one")
    events = []
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                raise IntegrityError(f"line {number} of {TRACE_FILE} is blank")
            try:
                events.append(json.loads(line))
            except ValueError:
                raise IntegrityError(f"line {number} of {TRACE_FILE} is not valid JSON")
    return events


def first_broken_line(events):
    """Return the 1-based number of the first event whose link or hash fails, else None."""
    prev = GENESIS
    for number, event in enumerate(events, start=1):
        if not isinstance(event, dict) or event.get("prev") != prev:
            return number
        digest = _hash(prev, _canonical({key: value for key, value in event.items() if key != "hash"}))
        if event.get("hash") != "sha256:" + digest:
            return number
        prev = event["hash"]
    return None


def _link(body, prev_link, now):
    record = dict(body, ts=now, prev=prev_link)
    record["hash"] = "sha256:" + _hash(prev_link, _canonical(record))
    return record


def _write_line(handle, record):
    handle.write(_canonical(record) + "\n")


def start_trace(directory, title=None, task_id=None):
    """Create ``trace.ndjson`` with its start event. Refuses to replace an existing trace."""
    os.makedirs(directory, exist_ok=True)
    extra = {}
    for key, value in (("title", title), ("id", task_id)):
        if value:
            extra[key] = _one_line(value)
    start = _link(
        dict(extra, type="start", seq=0, id=extra.get("id") or uuid.uuid4().hex[:12], base_commit=git_head(directory)),
        GENESIS,
        _now(),
    )
    with open(trace_path(directory), "x", encoding="utf-8", newline="\n") as handle:
        _write_line(handle, start)
    return [start]


def append_event(directory, body):
    """Append one event to the trace, starting the trace when it does not exist yet."""
    os.makedirs(directory, exist_ok=True)
    events = read_events(directory) if os.path.exists(trace_path(directory)) else []
    broken = first_broken_line(events)
    if broken is not None:
        raise IntegrityError(
            f"trace is broken at line {broken}; run `verify`. Nothing was appended to damaged history."
        )
    if not events:
        events = start_trace(directory)
    record = _link(dict(body, seq=len(events)), events[-1]["hash"], _now())
    with open(trace_path(directory), "a", encoding="utf-8", newline="\n") as handle:
        _write_line(handle, record)
    return record


def build_event(flags, stdin_object=None):
    """Merge CLI flags over an optional stdin JSON object into a validated event body."""
    payload = dict(stdin_object or {})
    for key in FLAG_FIELDS:
        if flags.get(key) is not None:
            payload[key] = flags[key]
    data = flags["data"] if flags.get("data") is not None else payload.get("data")
    if data is not None and not isinstance(data, dict):
        raise UsageError("--data must be a JSON object")

    event_type = payload.get("type")
    if event_type not in EVENT_TYPES:
        raise UsageError(f"unknown --type {event_type!r}; choose one of: {', '.join(EVENT_TYPES)}")
    if not payload.get("span"):
        raise UsageError("--span is required: the phase this event belongs to (分析 / 设计 / 实现 / 验证 / 交付)")
    summary = _one_line(payload.get("summary") or "")
    if not summary:
        raise UsageError("--summary is required: one line saying what happened")
    if len(summary) > MAX_SUMMARY_CHARS:
        raise UsageError(
            f"--summary is {len(summary)} characters, the limit is {MAX_SUMMARY_CHARS}. "
            "Keep the row short and point --evidence at a file holding the full text."
        )
    raw_outcome = payload.get("outcome")
    outcome = OUTCOME_ALIASES.get(raw_outcome, raw_outcome)
    if outcome is None:
        outcome = {"missing": "missing", "decision": "ok"}.get(event_type)
        if outcome is None:
            raise UsageError("--outcome is required: ok | fail | partial | skipped | missing")
    elif outcome not in OUTCOME_LABELS:
        raise UsageError(
            f"unknown --outcome {raw_outcome!r}; choose one of: {', '.join(OUTCOME_LABELS)}"
            f" (or {', '.join(OUTCOME_ALIASES)})"
        )
    error = _one_line(payload["error"]) if payload.get("error") else None
    reason = _one_line(payload["reason"]) if payload.get("reason") else None
    if outcome == "fail" and not error:
        raise UsageError("outcome=fail needs --error: what failed and why, in one line")
    if outcome in ("skipped", "missing") and not reason:
        raise UsageError(f"outcome={outcome} needs --reason: why it was not done or not observed")
    if event_type == "decision" and not (isinstance(data, dict) and data.get("rejected")):
        raise UsageError(
            "a decision needs data.rejected: the alternatives considered and why each lost, "
            "e.g. --data '{\"rejected\": {\"同步拼接\": \"10 万行超时\"}}'"
        )
    actor = payload.get("actor") or DEFAULT_ACTOR.get(event_type, "ai")
    if actor not in ACTORS:
        raise UsageError(f"unknown --actor {actor!r}; choose one of: {', '.join(ACTORS)}")

    event = {"type": event_type, "span": _one_line(payload["span"]), "summary": summary,
             "outcome": outcome, "actor": actor}
    for key in ("error", "reason", "target", "evidence", "ref"):
        if payload.get(key):
            event[key] = _one_line(payload[key])
    if data:
        event["data"] = data
    return event


def _cell(text):
    return str(text).replace("|", "\\|")


TRAJECTORY_HEADER = (
    "| # | 阶段 | 类型 | 动作 | 结果 | 备注（错误、原因、证据、关联） |",
    "|---|---|---|---|---|---|",
)
DECISION_HEADER = (
    "| # | 决策 | 备选与否决原因 | 依据 | 置信度 | 决策人 | 重估条件 |",
    "|---|---|---|---|---|---|---|",
)
# Decision columns filled from the event's data object, in DECISION_HEADER order after the alternatives.
DECISION_DATA = ("criteria", "confidence", "by", "revisit")


def _row(cells):
    return "| " + " | ".join(_cell(cell) for cell in cells) + " |"


def _is_decision(event):
    return event.get("type") == "decision"


def _outcome_label(event):
    """A decision is neither a success nor a failure, so it is shown without an outcome."""
    if _is_decision(event):
        return "—"
    return OUTCOME_LABELS.get(event.get("outcome"), event.get("outcome"))


def _trajectory_row(event):
    notes = [event[key] for key in ("error", "reason") if event.get(key)]
    if _is_decision(event):
        notes.append("详见关键决策表")
    if event.get("ref"):
        notes.append("→ " + event["ref"])
    if event.get("evidence"):
        notes.append("证据：" + event["evidence"])
    return _row(
        [
            event.get("seq"),
            event.get("span"),
            event.get("type"),
            event.get("summary"),
            _outcome_label(event),
            "；".join(notes),
        ]
    )


def _decision_row(event):
    data = event.get("data") or {}
    rejected = data.get("rejected")
    if isinstance(rejected, dict):
        rejected_text = "；".join(f"{name}：{reason}" for name, reason in rejected.items())
    else:
        rejected_text = "；".join(str(item) for item in rejected or [])
    return _row([event.get("seq"), event.get("summary"), rejected_text] + [data.get(key, "") for key in DECISION_DATA])


def render_markdown(events):
    """The 过程轨迹 table with one row per event, then the 关键决策 table. Start event excluded."""
    body = [event for event in events if event.get("type") != "start"]
    decisions = [event for event in body if _is_decision(event)]
    tables = [list(TRAJECTORY_HEADER) + [_trajectory_row(event) for event in body]]
    if decisions:
        tables.append(list(DECISION_HEADER) + [_decision_row(event) for event in decisions])
    return "\n\n".join("\n".join(table) for table in tables) + "\n"


def _digest_line(event):
    text = f"- [#{event.get('seq')} {event.get('span')} {event.get('type')}] {event.get('summary')}"
    if _is_decision(event):
        return text
    detail = next((event[key] for key in ("error", "reason") if event.get(key)), None)
    text += f" — {_outcome_label(event)}"
    return text + (f"：{detail}" if detail else "")


def summarize(events, max_chars=DEFAULT_SUMMARY_CHARS):
    """Failures first, then decisions, then the newest events, all within ``max_chars``."""
    body = [event for event in events if event.get("type") != "start"]
    decisions = [event for event in body if _is_decision(event)]
    counts = Counter(event.get("outcome") for event in body if not _is_decision(event))
    tally = {key: counts.get(key, 0) for key in OUTCOME_LABELS}
    lines = [
        "轨迹摘要：共 {n} 条事件，其中决策 {dec} 条；"
        "成功 {ok}，失败 {fail}，部分完成 {partial}，未执行 {skipped}，未采集 {missing}".format(
            n=len(body), dec=len(decisions), **tally
        )
    ]
    attention = [
        event
        for event in body
        if not _is_decision(event) and event.get("outcome") in ("fail", "partial", "skipped", "missing")
    ]
    shown = {event.get("seq") for event in attention + decisions}
    sections = [
        ("需关注", attention),
        ("决策", decisions),
        ("最近", [event for event in reversed(body[-RECENT_EVENTS:]) if event.get("seq") not in shown]),
    ]
    for title, group in sections:
        if group:
            lines.append("## " + title)
            lines.extend(_digest_line(event) for event in group)
    text = "\n".join(lines) + "\n"
    if len(text) <= max_chars:
        return text
    note = f"\n（已截断：上限 {max_chars} 字符，完整轨迹见 {TRACE_FILE}）\n"
    return text[: max_chars - len(note)].rstrip() + note


def _file_digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def collect_files(directory):
    """SHA-256 and size of every file below ``directory``, the manifest itself excluded."""
    files = {}
    for root, dirs, names in os.walk(directory):
        dirs.sort()
        for name in sorted(names):
            path = os.path.join(root, name)
            relative = os.path.relpath(path, directory).replace(os.sep, "/")
            if relative != MANIFEST_FILE:
                files[relative] = {"sha256": _file_digest(path), "bytes": os.path.getsize(path)}
    return files


def seal(directory, update=False):
    events = read_events(directory)
    broken = first_broken_line(events)
    if broken is not None:
        raise IntegrityError(f"trace is broken at line {broken}; run `verify`. Nothing was sealed.")
    if os.path.exists(manifest_path(directory)) and not update:
        raise UsageError(f"{MANIFEST_FILE} already exists; pass --update to seal the current state again")
    manifest = {
        "schema": 1,
        "sealed_at": _now(),
        "events": len(events) - 1,
        "trace_head": events[-1]["hash"],
        "base_commit": events[0].get("base_commit"),
        "head_commit": git_head(directory),
        "files": collect_files(directory),
    }
    with open(manifest_path(directory), "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return manifest


def verify(directory):
    """Return the list of problems; empty means chain and (if present) manifest are intact."""
    events = read_events(directory)
    broken = first_broken_line(events)
    if broken is not None:
        return [f"trace broken at line {broken}: an event was edited, removed or reordered after it was written"]
    if not os.path.exists(manifest_path(directory)):
        return []
    with open(manifest_path(directory), encoding="utf-8") as handle:
        manifest = json.load(handle)
    problems = []
    if manifest.get("trace_head") != events[-1]["hash"]:
        problems.append("trace changed after sealing: seal again with --update once the capsule is final")
    sealed, present = manifest.get("files", {}), collect_files(directory)
    for relative, meta in sealed.items():
        if relative not in present:
            problems.append(f"missing file: {relative}")
        elif present[relative]["sha256"] != meta.get("sha256"):
            problems.append(f"changed file: {relative}")
    for relative in present:
        if relative not in sealed:
            problems.append(f"file not in manifest: {relative}")
    return problems


def _use_utf8_streams():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except (ValueError, OSError):
                pass


def build_parser():
    parser = argparse.ArgumentParser(
        prog="trace_log.py",
        description="Append-only, hash-chained event trace for AI development records.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, help_text, func):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("directory", help="the task directory that holds (or will hold) " + TRACE_FILE)
        sub.set_defaults(func=func)
        return sub

    init = command("init", "start a trace with a title and id", _cmd_init)
    init.add_argument("--title", help="task title stored on the start event")
    init.add_argument("--id", help="task id stored on the start event (default: random)")

    append = command("append", "add one event", _cmd_append)
    append.add_argument("--stdin", action="store_true", help="read the event as one JSON object from stdin")
    for key in FLAG_FIELDS:
        append.add_argument("--" + key, help=FLAG_HELP[key])
    append.add_argument("--data", help='extra fields as a JSON object, e.g. \'{"rejected": {"方案A": "超时"}}\'')

    command("render", "print the Markdown 过程轨迹 and 关键决策 tables", _cmd_render)

    summary = command("summary", "print a bounded digest", _cmd_summary)
    summary.add_argument("--max-chars", type=int, default=DEFAULT_SUMMARY_CHARS,
                         help=f"digest length limit (default {DEFAULT_SUMMARY_CHARS})")

    seal_cmd = command("seal", "write manifest.json for every file in the directory", _cmd_seal)
    seal_cmd.add_argument("--update", action="store_true", help="replace an existing manifest")

    command("verify", "check the hash chain and the sealed manifest", _cmd_verify)
    return parser


def _read_stdin_object():
    try:
        payload = json.load(sys.stdin)
    except ValueError as exc:
        raise UsageError(f"--stdin expects one JSON object on stdin ({exc})")
    if not isinstance(payload, dict):
        raise UsageError("--stdin expects one JSON object on stdin")
    return payload


def _cmd_init(args):
    if os.path.exists(trace_path(args.directory)):
        raise UsageError(f"a trace already exists at {trace_path(args.directory)}; continue with `append`")
    events = start_trace(args.directory, args.title, args.id)
    shown_path = trace_path(args.directory).replace(os.sep, "/")
    print(f"started trace at {shown_path} (base commit {events[0]['base_commit'] or 'none'})")
    return 0


def _cmd_append(args):
    stdin_object = _read_stdin_object() if args.stdin else None
    data = args.data
    if data is not None:
        try:
            data = json.loads(data)
        except ValueError as exc:
            raise UsageError(f"--data must be JSON ({exc})")
    flags = {key: getattr(args, key) for key in FLAG_FIELDS}
    flags["data"] = data
    print(_canonical(append_event(args.directory, build_event(flags, stdin_object))))
    return 0


def _cmd_render(args):
    sys.stdout.write(render_markdown(read_events(args.directory)))
    return 0


def _cmd_summary(args):
    if args.max_chars < MIN_SUMMARY_CHARS:
        raise UsageError(f"--max-chars must be at least {MIN_SUMMARY_CHARS} for the digest to be useful")
    sys.stdout.write(summarize(read_events(args.directory), args.max_chars))
    return 0


def _cmd_seal(args):
    manifest = seal(args.directory, args.update)
    print(f"sealed {len(manifest['files'])} files, {manifest['events']} events, trace head {manifest['trace_head']}")
    warning = line_ending_warning(args.directory)
    if warning:
        print(warning, file=sys.stderr)
    return 0


def _cmd_verify(args):
    problems = verify(args.directory)
    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1
    if os.path.exists(manifest_path(args.directory)):
        with open(manifest_path(args.directory), encoding="utf-8") as handle:
            sealed = len(json.load(handle).get("files", {}))
        print(f"OK: chain intact, {sealed} sealed files unchanged")
    else:
        print("OK: chain intact (not sealed)")
    return 0


def main(argv=None):
    _use_utf8_streams()
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except IntegrityError as exc:
        print(f"integrity: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
