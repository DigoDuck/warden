"""The log pipeline: one JSON object per line, redacted, for native and stdlib loggers alike.

Assertions about planted values compare counts, so a failure never prints one.
"""

import io
import json
import logging
import os
import pathlib
import subprocess
import sys
import threading
import warnings
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import structlog
from pydantic import ValidationError

from tests import fake_secrets, tracing_support
from tests.logs_support import JsonLogs, event_counts
from warden import telemetry
from warden.config import Settings, get_settings
from warden.providers.pricing import billed_model
from warden.telemetry import configure_logging, get_logger, is_configured

_SHAPED: list[Callable[[], str]] = [
    fake_secrets.github_pat,
    fake_secrets.github_fine_grained,
    fake_secrets.anthropic_key,
    fake_secrets.aws_access_key,
    fake_secrets.jwt,
    fake_secrets.pem_private_key,
]


_BACKEND = pathlib.Path(__file__).resolve().parents[1]


def _only_line(logs: JsonLogs) -> dict[str, Any]:
    __tracebackhide__ = True
    lines = logs.lines()
    count = len(lines)
    assert count == 1
    return lines[0]


def _assert_absent(text: str, *planted: str) -> None:
    # pytest prints a failing frame's arguments, and these are the log text and the secrets.
    __tracebackhide__ = True
    # Also as JSON writes it: a PEM's newlines are escaped in the output, so looking for the
    # raw value alone would pass whether or not it was redacted.
    counts = [text.count(value) + text.count(json.dumps(value)[1:-1]) for value in planted]
    assert counts == [0] * len(planted)


def _unshaped() -> str:
    return "cfg" + "-unshaped-" + uuid4().hex


def test_a_line_is_one_json_object_with_timestamp_level_event_and_logger(
    json_logs: JsonLogs,
) -> None:
    get_logger("warden.probe").info("probe.event", n=1)

    line = _only_line(json_logs)
    assert (line["event"], line["level"], line["logger"], line["n"]) == (
        "probe.event",
        "info",
        "warden.probe",
        1,
    )
    assert datetime.fromisoformat(line["timestamp"]).utcoffset() == timedelta(0)


def test_the_level_comes_from_the_setting(
    json_logs: JsonLogs, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WARDEN_LOG_LEVEL", "WARNING")
    get_settings.cache_clear()
    try:
        configure_logging(stream=json_logs.buffer)
        log = get_logger("warden.probe")
        log.info("probe.dropped")
        log.warning("probe.kept")

        assert _only_line(json_logs)["event"] == "probe.kept"
    finally:
        get_settings.cache_clear()


def test_an_unknown_level_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WARDEN_LOG_LEVEL", "LOUD")

    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_an_invalid_setting_leaves_logging_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    # No `json_logs`: the point is a process that is not configured by this call.
    root = logging.getLogger()
    handlers, level, hook = root.handlers, root.level, sys.excepthook
    before = [id(handler) for handler in handlers]
    monkeypatch.setenv("WARDEN_LOG_LEVEL", "LOUD")
    get_settings.cache_clear()
    try:
        with pytest.raises(ValidationError):
            configure_logging()

        same_handlers = [id(handler) for handler in root.handlers] == before
        assert same_handlers
        same_hook = sys.excepthook is hook
        assert same_hook
    finally:
        root.handlers = handlers
        root.setLevel(level)
        sys.excepthook = hook
        get_settings.cache_clear()


def test_trace_and_span_ids_come_from_the_current_span(json_logs: JsonLogs) -> None:
    with tracing_support.capture_spans(), telemetry.span("probe") as handle:
        get_logger("warden.probe").info("probe.event")
        ids = handle.ids()

    line = _only_line(json_logs)
    assert (line.get("trace_id"), line.get("span_id")) == ids


def test_no_trace_keys_without_a_recording_span(json_logs: JsonLogs) -> None:
    telemetry.configure(None)
    with telemetry.span("probe"):
        get_logger("warden.probe").info("probe.event")

    line = _only_line(json_logs)
    assert "trace_id" not in line
    assert "span_id" not in line


def test_bound_context_is_merged_and_gone_after_the_block(json_logs: JsonLogs) -> None:
    native = get_logger("warden.probe")
    foreign = logging.getLogger("thirdparty.lib")

    with structlog.contextvars.bound_contextvars(worker_id="w-1", task_id="t-1"):
        native.info("inside.native")
        foreign.warning("inside.foreign")
    native.info("outside.native")
    foreign.warning("outside.foreign")

    lines = json_logs.lines()
    assert [(line.get("worker_id"), line.get("task_id")) for line in lines] == [
        ("w-1", "t-1"),
        ("w-1", "t-1"),
        (None, None),
        (None, None),
    ]


class _Printable:
    def __init__(self, value: str) -> None:
        self.value = value

    def __str__(self) -> str:
        return self.value


@pytest.mark.parametrize("make_secret", _SHAPED, ids=lambda make: make.__name__)
def test_shaped_secrets_are_redacted_everywhere_in_the_event(
    json_logs: JsonLogs, make_secret: Callable[[], str]
) -> None:
    secret = make_secret()

    get_logger("warden.probe").info(
        f"leaked {secret} here",
        nested={"deeper": {"value": secret}},
        items=[secret],
        pair=(secret,),
        keyed={secret: 1},
        raw=secret.encode(),
        thing=_Printable(secret),
    )

    line = _only_line(json_logs)
    _assert_absent(json_logs.text, secret)
    redacted = json.dumps(line).count("[redacted]")
    assert redacted == 7


@pytest.mark.parametrize("variable", ["GITHUB_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"])
def test_a_configured_secret_is_redacted_by_value(
    json_logs: JsonLogs, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    secret = _unshaped()
    monkeypatch.setenv(variable, secret)
    get_settings.cache_clear()
    try:
        get_logger("warden.probe").info("probe.event", detail=f"the value is {secret}")

        line = _only_line(json_logs)
        _assert_absent(json_logs.text, secret)
        replaced = line["detail"] == "the value is [redacted]"
        assert replaced
    finally:
        get_settings.cache_clear()


def test_an_exception_message_and_a_chained_cause_are_redacted(json_logs: JsonLogs) -> None:
    inner, outer = fake_secrets.github_pat(), fake_secrets.anthropic_key()

    try:
        try:
            raise ValueError(f"inner {inner}")
        except ValueError as exc:
            raise RuntimeError(f"outer {outer}") from exc
    except RuntimeError:
        get_logger("warden.probe").exception("probe.failed")

    line = _only_line(json_logs)
    _assert_absent(json_logs.text, inner, outer)
    rendered = line["exception"]
    named = ["ValueError" in rendered, "RuntimeError" in rendered]
    assert named == [True, True]
    redacted = rendered.count("[redacted]")
    assert redacted == 2


def test_an_object_that_cannot_be_stringified_does_not_raise(json_logs: JsonLogs) -> None:
    secret = fake_secrets.github_pat()

    class Broken:
        def __str__(self) -> str:
            raise RuntimeError(secret)

    # A container holding itself has no end to walk; it must not take the caller down either.
    cyclic: list[object] = []
    cyclic.append(cyclic)

    get_logger("warden.probe").info("probe.event", broken=Broken(), cyclic=cyclic)

    line = _only_line(json_logs)
    _assert_absent(json_logs.text, secret)
    replaced = line["broken"] == "[unredactable: RuntimeError]"
    assert replaced
    cut = json.dumps(line["cyclic"]).count("[unredactable: RecursionError]")
    assert cut == 1


def test_a_record_that_cannot_be_formatted_leaks_nothing(
    json_logs: JsonLogs, capfd: pytest.CaptureFixture[str]
) -> None:
    secret = _unshaped()
    logging.getLogger("lib").warning("%d", secret)

    captured = capfd.readouterr()
    _assert_absent(json_logs.text + captured.out + captured.err, secret)
    line = _only_line(json_logs)
    fields = (line["event"], line["level"], line["logger"], line["error_type"])
    expected = fields == ("logging.failed", "error", "lib", "TypeError")
    assert expected


def test_stdlib_records_go_through_the_same_pipeline(json_logs: JsonLogs) -> None:
    secret = fake_secrets.github_pat()
    foreign = logging.getLogger("thirdparty.lib")

    foreign.warning("got %s back", secret)
    try:
        raise ValueError(f"boom {secret}")
    except ValueError:
        foreign.exception("it failed")

    lines = json_logs.lines()
    _assert_absent(json_logs.text, secret)
    fields = [(line["event"], line["level"], line["logger"]) for line in lines]
    expected = fields == [
        ("got [redacted] back", "warning", "thirdparty.lib"),
        ("it failed", "error", "thirdparty.lib"),
    ]
    assert expected
    traced = "ValueError: boom [redacted]" in lines[1]["exception"]
    assert traced


def test_the_pricing_warning_is_a_json_line(json_logs: JsonLogs) -> None:
    billed_model("claude-opus-5-5-20261231", "claude-opus-5-5")

    line = _only_line(json_logs)
    assert (line["level"], line["logger"]) == ("warning", "warden.providers.pricing")


def test_quiet_libraries_are_floored_at_warning(json_logs: JsonLogs) -> None:
    library = logging.getLogger("anthropic")
    level = library.level
    library.setLevel(logging.DEBUG)
    try:
        library.debug("request body")
        logging.getLogger("anthropic._base_client").info("request sent")
        library.warning("retrying")

        line = _only_line(json_logs)
        assert (line["event"], line["level"]) == ("retrying", "warning")
    finally:
        library.setLevel(level)


def test_uvicorn_loggers_are_rewired_into_the_pipeline(json_logs: JsonLogs) -> None:
    secret = fake_secrets.github_pat()
    private = io.StringIO()
    access = logging.getLogger("uvicorn.access")
    access.handlers = [logging.StreamHandler(private)]
    access.propagate = False

    configure_logging(level="DEBUG", stream=json_logs.buffer)
    access.info(
        '%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET", f"/tasks?probe={secret}", "1.1", 200
    )

    _assert_absent(json_logs.text, secret)
    line = _only_line(json_logs)
    rendered = line["event"] == '127.0.0.1:1 - "GET /tasks?probe=[redacted] HTTP/1.1" 200'
    assert rendered
    named = line["logger"] == "uvicorn.access"
    assert named
    bypassed = len(private.getvalue())
    assert bypassed == 0


def test_configure_logging_twice_emits_one_line(json_logs: JsonLogs) -> None:
    configure_logging(level="DEBUG", stream=json_logs.buffer)
    configure_logging(level="DEBUG", stream=json_logs.buffer)
    handlers = len(logging.getLogger().handlers)

    get_logger("warden.probe").info("probe.event")

    assert handlers == 1
    assert _only_line(json_logs)["event"] == "probe.event"
    assert is_configured()


def test_an_uncaught_exception_is_logged_as_json(json_logs: JsonLogs) -> None:
    secret = fake_secrets.github_pat()
    # Again, inside the test: pytest installs its own threading hook around each phase.
    configure_logging(level="DEBUG", stream=json_logs.buffer)

    try:
        raise RuntimeError(f"nobody caught {secret}")
    except RuntimeError as exc:
        sys.excepthook(type(exc), exc, exc.__traceback__)
    sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)

    def die() -> None:
        raise RuntimeError(f"thread died {secret}")

    thread = threading.Thread(target=die)
    thread.start()
    thread.join()

    lines = json_logs.lines()
    _assert_absent(json_logs.text, secret)
    assert [(line["event"], line["level"], "exception" in line) for line in lines] == [
        ("process.uncaught_exception", "critical", True),
        ("process.interrupted", "info", False),
        ("process.uncaught_exception", "critical", True),
    ]
    traced = "RuntimeError: nobody caught [redacted]" in lines[0]["exception"]
    assert traced


def test_python_warnings_are_logged_as_json(json_logs: JsonLogs) -> None:
    secret = fake_secrets.github_pat()
    # Leave `logging` believing it still captures although `warnings.showwarning` was put back,
    # which is what any `catch_warnings` block around a `captureWarnings(True)` does.
    logging.captureWarnings(False)
    with warnings.catch_warnings():
        logging.captureWarnings(True)
    configure_logging(level="DEBUG", stream=json_logs.buffer)

    with warnings.catch_warnings():
        warnings.simplefilter("always")
        warnings.warn(f"deprecated {secret}", stacklevel=1)

    _assert_absent(json_logs.text, secret)
    line = _only_line(json_logs)
    assert (line["level"], line["logger"]) == ("warning", "py.warnings")
    reported = "deprecated [redacted]" in line["event"]
    assert reported


def test_an_unraisable_exception_is_logged_as_json(
    json_logs: JsonLogs, capfd: pytest.CaptureFixture[str]
) -> None:
    secret = fake_secrets.github_pat()
    configure_logging(level="DEBUG", stream=json_logs.buffer)
    # Checked before anything dies: any other hook would report the value outside the pipeline.
    installed = getattr(sys.unraisablehook, "__module__", None) == "warden.telemetry.logs"
    assert installed

    class Dies:
        def __del__(self) -> None:
            raise RuntimeError(f"finaliser failed {secret}")

    dying = Dies()
    del dying  # the last reference: CPython finalises here and calls the hook itself

    captured = capfd.readouterr()
    _assert_absent(json_logs.text + captured.out + captured.err, secret)
    line = _only_line(json_logs)
    fields = (line["event"], line["level"], line["error_type"])
    expected = fields == ("process.unraisable_exception", "error", "RuntimeError")
    assert expected
    traced = ["RuntimeError" in line["exception"], "[redacted]" in line["exception"]]
    assert traced == [True, True]
    located = "where" in line
    assert located


def test_event_counts_never_shows_a_foreign_message(json_logs: JsonLogs) -> None:
    planted = fake_secrets.github_pat()
    get_logger("warden.probe").info("task.started")
    logging.getLogger("some.library").warning("call failed with %s", planted)
    # Hand-built, so the value is still there: the helper must hide it even if redaction regresses.
    unredacted = json.dumps({"event": f"Task exception was never retrieved: {planted}"})

    counts = event_counts(json_logs.text + unredacted + "\n")

    leaked = sum(planted in key for key in counts)
    assert leaked == 0
    shown = (counts.get("task.started"), counts.get("<library line>"), len(counts))
    assert shown == (1, 2, 2)


def test_printing_text_the_console_cannot_encode_does_not_kill_the_process() -> None:
    """A CLI prints its result on stdout, and that result quotes model text. On Windows a
    redirected stdout is cp1252: the first real `make demo` died with UnicodeEncodeError on a
    "≥" in the model's summary, after the task had succeeded. PYTHONIOENCODING forces that
    encoding on any platform, so this is the same failure, not a simulation of it."""
    code = (
        "import sys\n"
        "from warden.telemetry import configure_logging\n"
        "configure_logging(stream=sys.stderr)\n"
        "print('cost \\u2265 0')\n"
    )
    env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}

    done = subprocess.run(  # noqa: S603 - fixed argv, our own interpreter
        [sys.executable, "-c", code], env=env, cwd=_BACKEND, capture_output=True, timeout=60
    )

    exit_code, printed = done.returncode, done.stdout.strip()
    assert exit_code == 0
    # Escaped, not dropped and not replaced by "?": the reader can still tell what it was.
    assert printed == b"cost \\u2265 0"
