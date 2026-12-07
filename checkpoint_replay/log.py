"""Append-only JSONL event log with per-record fsync.

Record types:
  step       {seq, tool, args, rng_state}  written BEFORE the tool runs (write-ahead)
  result     {seq, tool, output}            written AFTER the tool returns
  checkpoint {seq, snapshot}               snapshot is the JSON agent state
  done       {seq}                         terminal marker for a finished run

All record types share one seq namespace: seq starts at 0 and increases by
exactly 1 per line. That makes "no gaps" trivially checkable by fsck.
"""
import json
import os
import re

RECORD_TYPES = ("step", "result", "checkpoint", "done")

_REQUIRED_FIELDS = {
    "step": {"tool": str, "args": dict, "rng_state": list},
    "result": {"tool": str, "output": object},
    "checkpoint": {"snapshot": dict},
    "done": {},
}


class EventLog:
    """Single-writer append-only log. Every append is flushed and fsynced."""

    def __init__(self, path):
        self.path = path
        self._f = open(path, "a", encoding="utf-8", newline="\n")

    def append(self, record):
        self._f.write(json.dumps(record, sort_keys=True) + "\n")
        self._f.flush()
        os.fsync(self._f.fileno())

    def close(self):
        self._f.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _looks_torn(line):
    """Recognize an unterminated suffix that could be a partial JSON object."""
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError as exc:
        if exc.reason != "unexpected end of data":
            return False
        text = line[:exc.start].decode("utf-8")
    if not text.lstrip().startswith("{"):
        return False
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        if exc.pos == len(text) or exc.msg.startswith("Unterminated string"):
            return True
        tail = text[exc.pos:]
        if exc.msg == "Expecting value":
            return bool(tail) and any(
                token.startswith(tail)
                for token in ("true", "false", "null", "NaN", "Infinity", "-Infinity", "-")
            )
        if exc.msg == "Expecting ',' delimiter":
            # The decoder may have parsed the integer part of a torn number.
            return (bool(re.fullmatch(r"(?:\.|[eE][+-]?)", tail))
                    and text[exc.pos - 1].isdigit())
        if exc.msg == r"Invalid \uXXXX escape":
            return bool(re.fullmatch(r"u[0-9a-fA-F]{0,4}", tail))
    return False


def _read_lines(path):
    # Binary mode retains byte offsets and treats only LF as a delimiter.
    with open(path, "rb") as stream:
        return list(stream)


def iter_records(path, drop_torn_tail=True):
    """Yield parsed records in file order, optionally ignoring a torn suffix."""
    lines = _read_lines(path)
    if (drop_torn_tail and lines and not lines[-1].endswith(b"\n")
            and _looks_torn(lines[-1])):
        lines.pop()
    for line in lines:
        if line.strip():
            yield json.loads(line.decode("utf-8"))


def iter_pairs(records):
    """Yield (step, result) tuples for completed pairs, in log order.

    A step with no following result (crash before the result landed) is
    skipped: its intent never completed, so it must not affect recovery.
    """
    pending = None
    for rec in records:
        if rec["type"] == "step":
            pending = rec
        elif rec["type"] == "result" and pending is not None:
            yield pending, rec
            pending = None


def fsck(path):
    """Verify the log. Returns a list of problem strings, empty when clean."""
    try:
        lines = _read_lines(path)
    except FileNotFoundError:
        return ["log file not found: %s" % path]
    _, problems = _check_lines(lines)
    return problems


def recovery_prefix(path):
    """Validate and return the records to keep and an optional byte repair."""
    lines = _read_lines(path)
    cut = sum(map(len, lines))
    torn = bool(lines and not lines[-1].endswith(b"\n") and _looks_torn(lines[-1]))
    if torn:
        cut -= len(lines.pop())
    records, problems = _check_lines(lines)
    if problems:
        raise RuntimeError("cannot resume, log failed fsck: " + "; ".join(problems))
    if torn and records and records[-1]["type"] == "done":
        raise RuntimeError("cannot resume, log failed fsck: unexpected suffix after done")

    orphan = bool(records and records[-1]["type"] == "step")
    if orphan:
        cut -= len(lines.pop())
        records.pop()
    truncate_at = cut if torn or orphan else None
    needs_delimiter = bool(lines and not lines[-1].endswith(b"\n"))
    return records, truncate_at, needs_delimiter


def repair_tail(path, truncate_at, needs_delimiter):
    """Apply a validated tail-only repair under the single-writer contract."""
    if truncate_at is None and not needs_delimiter:
        return
    with open(path, "r+b") as stream:
        if truncate_at is not None:
            stream.truncate(truncate_at)
        if needs_delimiter:
            stream.seek(0, os.SEEK_END)
            stream.write(b"\n")
            stream.flush()
        os.fsync(stream.fileno())


def _check_lines(lines):
    records = []
    problems = []
    expected_seq = 0
    last_step = None  # (seq, tool) of the most recent step awaiting its result
    done = False
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            problems.append("line %d: blank line" % lineno)
            continue
        try:
            rec = json.loads(line.decode("utf-8"))
        except ValueError:
            if lineno == len(lines) and not line.endswith(b"\n") and _looks_torn(line):
                problems.append("line %d: invalid JSON at end of file "
                                "(torn tail, possible truncation)" % lineno)
            else:
                problems.append("line %d: invalid JSON" % lineno)
            continue
        if not isinstance(rec, dict):
            problems.append("line %d: record is not a JSON object" % lineno)
            continue
        records.append(rec)
        rtype = rec.get("type")
        seq = rec.get("seq")
        if not isinstance(rtype, str) or rtype not in RECORD_TYPES:
            problems.append("line %d: unknown record type %r" % (lineno, rtype))
            continue
        if not isinstance(seq, int) or isinstance(seq, bool):
            problems.append("line %d: bad seq %r" % (lineno, seq))
            continue
        if seq != expected_seq:
            problems.append("line %d: expected seq %d, got %d"
                            % (lineno, expected_seq, seq))
        expected_seq = seq + 1
        for field, field_type in _REQUIRED_FIELDS[rtype].items():
            if field not in rec:
                problems.append("line %d: %s record missing field %r"
                                % (lineno, rtype, field))
            elif not isinstance(rec[field], field_type):
                problems.append("line %d: %s field %r must be %s"
                                % (lineno, rtype, field, field_type.__name__))
        if done:
            problems.append("line %d: record after done" % lineno)
        if last_step is not None and rtype != "result":
            problems.append("line %d: preceding step has no result" % lineno)
        if rtype == "step":
            last_step = (seq, rec.get("tool"))
        elif rtype == "result":
            if (last_step is None or last_step[0] != seq - 1
                    or last_step[1] != rec.get("tool")):
                problems.append("line %d: result without matching preceding step"
                                % lineno)
            last_step = None
        elif rtype == "done":
            done = True
    return records, problems
