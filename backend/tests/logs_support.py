"""Reading what the log pipeline wrote, for tests (see the `json_logs` fixture in conftest.py)."""

import io
import json
from collections import Counter
from typing import Any

# CI runs with coverage's subprocess patch, so a child process may print these around the logs.
_NOT_A_LOG_LINE = "Coverage.py warning"


def json_lines(text: str) -> list[dict[str, Any]]:
    """Every non-empty line of `text`, parsed. A line that is not a log line fails the test.

    The failure names the line number only: the line itself may hold a planted value.
    """
    __tracebackhide__ = True  # pytest prints a failing frame's arguments: here, the log text
    lines: list[dict[str, Any]] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip() or raw.startswith(_NOT_A_LOG_LINE):
            continue
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict) or not {"timestamp", "level", "event"} <= parsed.keys():
            raise AssertionError(f"line {number} is not a JSON log line")
        lines.append(parsed)
    return lines


def event_counts(text: str) -> dict[str, int]:
    """How many lines of each event `text` holds, for a failure message that shows no log text."""
    __tracebackhide__ = True
    counts: Counter[str] = Counter()
    for raw in text.splitlines():
        try:
            counts[str(json.loads(raw)["event"])] += 1
        except (ValueError, TypeError, KeyError):
            counts["<not a log line>"] += 1
    return dict(counts)


class JsonLogs:
    def __init__(self, buffer: io.StringIO) -> None:
        self.buffer = buffer

    @property
    def text(self) -> str:
        return self.buffer.getvalue()

    def lines(self) -> list[dict[str, Any]]:
        return json_lines(self.text)
