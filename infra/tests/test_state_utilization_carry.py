"""Utilization carry-over in the state tier handler (ADR 0011 D13, user approval
2026-12-02).

A document from a cycle with utilization off carries no usage. Once it overwrote
`state-latest.json`, the previous document of the first re-enabled cycle had
nothing to carry over, so 1 week, 1 month and 3 months all showed "calculating" as
if utilization had just been turned on for the first time (measured on the dev
account 2026-12-02: a 6-hour break gave `pending` 1,449). The handler does only
two things:

- **on -> off cycle**: keep the previous document's bytes (with usage) in
  `state-utilization-latest.json`, before the engine (before the deadline is
  measured).
- **first off -> on cycle**: download that copy and pass it to the engine as
  `--utilization-previous`. In the usual cases (on -> on, off -> off, monitoring
  off) zero requests.

What this measures is "when, what, and how many times that happens" and "what
happens when it fails". The last group runs the handler and the engine together
(fake S3, fake AWS = `engine/tests/util_world.py`): does the first cycle re-enabled
after a 6-hour break really show zero "calculating"?
"""

from __future__ import annotations

import contextlib
import json
import re
import sys
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import botocore
import handler as h
import pytest
import test_stack_template as S
import test_state_handler as T

from nettopo import utilization as U

ENGINE_TESTS = Path(__file__).resolve().parents[2] / "engine" / "tests"
if str(ENGINE_TESTS) not in sys.path:
    sys.path.insert(0, str(ENGINE_TESTS))

STACK_A = Path(__file__).resolve().parents[1] / "stack-a-collector.yaml"
KEPT = h.UTILIZATION_LATEST_KEY
# Previous document carrying usage, deliberately indented JSON (checks the copy is
# byte for byte; re-serializing would change its shape)
USAGE_DOC = json.dumps(
    {
        "run": {"observed_at": "2026-09-24T07:00:09Z"},
        "layers": {"describe": True, "metric": False, "utilization": True},
        "utilization": [],
    },
    indent=3,
).encode()
OFF_DOC = T._previous("2026-09-24T07:00:09Z")
# Document from a usage-stage failure cycle (D13-2: `utilization_plan.level =
# failed`, no long windows of the rate measurement)
FAILED_DOC = json.dumps(
    {
        "run": {"observed_at": "2026-09-24T07:00:09Z"},
        "layers": {"describe": True, "metric": False, "utilization": True},
        "utilization": [],
        "utilization_plan": {"level": "failed"},
    }
).encode()


def _denied(op: str) -> botocore.exceptions.ClientError:
    return botocore.exceptions.ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "denied"}}, op
    )


class _S3(T._FakeS3):
    """`test_state_handler._FakeS3` plus a record of keys read, per-key denials, and
    a hook called on each read (for the time safety net tests)."""

    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        super().__init__(objects)
        self.gets: list[str] = []
        self.deny_get: set[str] = set()
        self.deny_put: set[str] = set()
        self.on_get: Callable[[str], None] | None = None

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        self.gets.append(Key)
        if self.on_get is not None:
            self.on_get(Key)
        if Key in self.deny_get:
            raise _denied("GetObject")
        return super().get_object(Bucket=Bucket, Key=Key)

    def put_object(
        self, *, Bucket: str, Key: str, Body: bytes, **extra: Any
    ) -> dict[str, Any]:  # noqa: N803
        if Key in self.deny_put:
            raise _denied("PutObject")
        return super().put_object(Bucket=Bucket, Key=Key, Body=Body, **extra)


def _bucket(*, utilization: bool, latest: bytes | None, kept: bytes | None) -> _S3:
    s3 = _S3(
        {
            h.CONTROL_KEY: T._control(utilization=utilization),
            h.STRUCTURE_LATEST_KEY: b'{"topology": true}',
        }
    )
    if latest is not None:
        s3.objects[h.STATE_LATEST_KEY] = latest
    if kept is not None:
        s3.objects[KEPT] = kept
    return s3


def _lines(text: str) -> list[dict[str, Any]]:
    return [
        json.loads(line.split(" ", 1)[1])
        for line in text.splitlines()
        if line.startswith(h.CYCLE_TAG + " ")
    ]


def _flag(argv: list[str]) -> str | None:
    return (
        argv[argv.index("--utilization-previous") + 1]
        if "--utilization-previous" in argv
        else None
    )


# ── on -> off, off -> on, the usual cases ────────────────────────────────────────


def test_turning_usage_off_keeps_the_last_usage_document_before_the_engine_runs(
    monkeypatch, tmp_path, capsys
):
    """on -> off cycle: the previous document's bytes (with usage) are written
    unchanged to the copy key, already before the engine runs, and the copy is not
    passed to the engine (this cycle has utilization off). Log line
    `carry = kept`."""
    s3 = _bucket(utilization=False, latest=USAGE_DOC, kept=None)
    seen: list[bytes | None] = []
    calls = T._install(monkeypatch, tmp_path, s3)
    real = h._observe

    def observe(argv: list[str]) -> int:
        seen.append(s3.objects.get(KEPT))
        return real(argv)

    monkeypatch.setattr(h, "_observe", observe)

    h.handler({"time": T.EVENT_TIME})

    assert seen == [USAGE_DOC], "엔진 앞에서 사본을 남기지 않았다"
    assert s3.objects[KEPT] == USAGE_DOC
    assert _flag(calls[0]) is None and "--utilization" not in calls[0]
    keys = [key for key, _body, _extra in s3.puts]
    assert keys.index(KEPT) < keys.index(h.STATE_LATEST_KEY)
    kept_put = next(extra for key, _body, extra in s3.puts if key == KEPT)
    assert kept_put.get("ServerSideEncryption") == "AES256"
    assert s3.objects[h.STATE_LATEST_KEY] == T.OBSERVATION
    assert [line["carry"] for line in _lines(capsys.readouterr().out)] == ["kept"]


def test_turning_usage_on_after_a_break_hands_the_kept_document_to_the_engine(
    monkeypatch, tmp_path, capsys
):
    """First off -> on cycle: if the previous document has no usage, the copy is
    downloaded and passed as `--utilization-previous` (the file the engine sees =
    the copy's bytes). The history input (`--previous`) is still the previous
    document. Log line `carry = used`."""
    s3 = _bucket(utilization=True, latest=OFF_DOC, kept=USAGE_DOC)
    got: list[tuple[bytes, bytes]] = []
    T._install(monkeypatch, tmp_path, s3)
    real = h._observe

    def observe(argv: list[str]) -> int:
        got.append(
            (
                Path(_flag(argv) or "/nonexistent").read_bytes(),
                Path(argv[argv.index("--previous") + 1]).read_bytes(),
            )
        )
        return real(argv)

    monkeypatch.setattr(h, "_observe", observe)

    h.handler({"time": T.EVENT_TIME})

    assert got == [(USAGE_DOC, OFF_DOC)]
    assert [line["carry"] for line in _lines(capsys.readouterr().out)] == ["used"]
    assert KEPT not in [key for key, _b, _e in s3.puts], (
        "켜는 주기는 사본을 쓰지 않는다"
    )


@pytest.mark.parametrize(
    ("utilization", "latest"),
    [(True, USAGE_DOC), (False, OFF_DOC)],
    ids=["on-on", "off-off"],
)
def test_steady_cycles_never_touch_the_kept_document(
    monkeypatch, tmp_path, capsys, utilization, latest
):
    """The usual cases (on -> on, off -> off): zero requests to the copy key (neither
    read nor write), the copy is not passed to the engine, log line `carry = null`.
    No extra document travels every 5 minutes."""
    s3 = _bucket(utilization=utilization, latest=latest, kept=USAGE_DOC)
    calls = T._install(monkeypatch, tmp_path, s3)

    h.handler({"time": T.EVENT_TIME})

    assert KEPT not in s3.gets
    assert KEPT not in [key for key, _b, _e in s3.puts]
    assert _flag(calls[0]) is None
    assert [line["carry"] for line in _lines(capsys.readouterr().out)] == [None]


def test_monitoring_off_touches_neither_document(monkeypatch, tmp_path):
    """A cycle with monitoring fully off uploads nothing (as before) and neither
    reads nor writes the copy (`state-latest.json` stays the usage document)."""
    s3 = _bucket(utilization=True, latest=USAGE_DOC, kept=USAGE_DOC)
    s3.objects[h.CONTROL_KEY] = T._control(live=False)
    calls = T._install(monkeypatch, tmp_path, s3)

    result = h.handler({"time": T.EVENT_TIME})

    assert result["live"] is False and calls == []
    assert s3.puts == [] and KEPT not in s3.gets


def test_coming_back_without_a_kept_copy_runs_as_before(monkeypatch, tmp_path, capsys):
    """No copy yet (before the first on -> off after the new code was deployed): it
    is not passed to the engine and the cycle runs as before. Log line
    `carry = absent`."""
    s3 = _bucket(utilization=True, latest=OFF_DOC, kept=None)
    calls = T._install(monkeypatch, tmp_path, s3)

    h.handler({"time": T.EVENT_TIME})

    assert KEPT in s3.gets and _flag(calls[0]) is None
    assert [line["carry"] for line in _lines(capsys.readouterr().out)] == ["absent"]


def test_coming_back_with_no_latest_document_still_uses_the_kept_copy(
    monkeypatch, tmp_path
):
    """Even without a previous document (`state-latest.json`), the copy is passed
    if it exists: one branch of "the previous document has no usage" (a bucket
    where someone deleted the pointer)."""
    s3 = _bucket(utilization=True, latest=None, kept=USAGE_DOC)
    calls = T._install(monkeypatch, tmp_path, s3)

    h.handler({"time": T.EVENT_TIME})

    assert "--previous" not in calls[0] and _flag(calls[0]) is not None


# ── Failures never kill the cycle (invariant 4) ──────────────────────────────────


def test_a_denied_kept_write_does_not_stop_the_cycle(monkeypatch, tmp_path, capsys):
    """Older template (no write permission on the copy key): the cycle still
    publishes, with one log line plus `carry = keep_failed` (re-enabling starts
    from scratch, as before)."""
    s3 = _bucket(utilization=False, latest=USAGE_DOC, kept=None)
    s3.deny_put.add(KEPT)
    calls = T._install(monkeypatch, tmp_path, s3)

    result = h.handler({"time": T.EVENT_TIME})

    assert len(calls) == 1 and result["result"] == "written"
    assert s3.objects[h.STATE_LATEST_KEY] == T.OBSERVATION and KEPT not in s3.objects
    out = capsys.readouterr().out
    assert "사용량 이어받기 사본을 못 썼다(AccessDenied)" in out
    assert [line["carry"] for line in _lines(out)] == ["keep_failed"]


def test_a_denied_kept_read_does_not_stop_the_cycle(monkeypatch, tmp_path, capsys):
    """Older template (no read permission on the copy key): nothing is passed to the
    engine and the cycle runs as usual. One log line plus `carry = read_failed`."""
    s3 = _bucket(utilization=True, latest=OFF_DOC, kept=USAGE_DOC)
    s3.deny_get.add(KEPT)
    calls = T._install(monkeypatch, tmp_path, s3)

    result = h.handler({"time": T.EVENT_TIME})

    assert len(calls) == 1 and _flag(calls[0]) is None
    assert result["result"] == "written"
    out = capsys.readouterr().out
    assert "사용량 이어받기 사본을 못 읽었다(AccessDenied)" in out
    assert [line["carry"] for line in _lines(out)] == ["read_failed"]


def test_a_lost_transition_cycle_loses_no_usage(monkeypatch, tmp_path):
    """Even if the engine fails on an on -> off cycle and nothing is published
    (error), the copy was already kept and `state-latest.json` is still the usage
    document. The next cycle keeps the same bytes again and publishes (nothing
    lost)."""
    s3 = _bucket(utilization=False, latest=USAGE_DOC, kept=None)
    T._install(monkeypatch, tmp_path, s3, exit_code=1)

    with pytest.raises(h.ObserveError):
        h.handler({"time": T.EVENT_TIME})

    assert s3.objects[KEPT] == USAGE_DOC
    assert s3.objects[h.STATE_LATEST_KEY] == USAGE_DOC
    T._install(monkeypatch, tmp_path, s3)
    h.handler({"time": "2026-09-24T07:10:00Z"})
    assert s3.objects[KEPT] == USAGE_DOC
    assert s3.objects[h.STATE_LATEST_KEY] == T.OBSERVATION


# ── Time safety net (PR-4): the copy download happens before the deadline is measured


class _Clock:
    """Double for the Lambda `context`: every S3 read takes 10 s off the remaining
    time (checks that time used by the steps before the engine counts against the
    deadline)."""

    def __init__(self, remaining_s: float) -> None:
        self.left = remaining_s

    def tick(self, _key: str) -> None:
        self.left -= 10.0

    def get_remaining_time_in_millis(self) -> int:
        return int(self.left * 1000)


@pytest.mark.parametrize(
    ("latest", "reads"),
    [(OFF_DOC, 5), (USAGE_DOC, 4)],
    ids=["first-cycle-back", "steady"],
)
def test_the_deadline_is_measured_after_the_kept_download(
    monkeypatch, tmp_path, latest, reads
):
    """Deadline = remaining time right before the engine minus the handler reserve
    (H1). The copy download on the first re-enabled cycle also happens before that
    point (the deadline shrinks by that much; it does not eat the handler reserve).
    Reads = control key, structure pointer, structure copy (absent), previous
    document (+ copy). If the copy read moved after the deadline, its time would not
    count against the deadline."""
    s3 = _bucket(utilization=True, latest=latest, kept=USAGE_DOC)
    context = _Clock(240.0)
    s3.on_get = context.tick
    calls = T._install(monkeypatch, tmp_path, s3)

    h.handler({"time": T.EVENT_TIME}, context)

    deadline = float(calls[0][calls[0].index("--deadline-seconds") + 1])
    assert deadline == 240.0 - 10.0 * reads - h.HANDLER_RESERVE_S
    assert len(s3.gets) == reads


# ── A deadline cut during a break, toggling from several windows (R-03) ──────────


def _usage(n: int) -> bytes:
    return json.dumps(
        {
            "run": {"observed_at": f"2026-09-24T07:{n:02d}:09Z"},
            "layers": {"describe": True, "metric": False, "utilization": True},
            "utilization": [],
            "n": n,
        }
    ).encode()


def _off(n: int, *, cut: bool = False) -> bytes:
    doc: dict[str, Any] = {
        "run": {"observed_at": f"2026-09-24T07:{n:02d}:09Z"},
        "layers": {"describe": True, "metric": False},
        "n": n,
    }
    if cut:
        # A document cut short by the time safety net (engine rc 0, inside the
        # contract, a deadline reason on every missing field): the handler uploads
        # it as is
        doc["coverage"] = [
            {
                "status": "error",
                "reason": {"code": "timeout", "api": "nettopo:deadline"},
            }
        ]
    return json.dumps(doc).encode()


def _scripted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, s3: _S3
) -> tuple[list[list[str]], Callable[[bytes], None]]:
    """Engine double: takes, one by one, the bytes to write on each cycle (a usage
    document when on, an off document when off, or a cut-short document)."""
    calls = T._install(monkeypatch, tmp_path, s3)
    queue: list[bytes] = []

    def observe(argv: list[str]) -> int:
        calls.append(list(argv))
        Path(argv[argv.index("--out") + 1]).write_bytes(queue.pop(0))
        return 0

    monkeypatch.setattr(h, "_observe", observe)
    return calls, queue.append


def _run(s3: _S3, minute: int, *, utilization: bool) -> None:
    s3.objects[h.CONTROL_KEY] = T._control(utilization=utilization)
    h.handler({"time": f"2026-09-24T07:{minute:02d}:00Z"})


def test_a_deadline_cut_in_the_middle_of_the_break_leaves_the_kept_copy_alone(
    monkeypatch, tmp_path
):
    """on (U1) -> off (copy = U1) -> off but cut short by the deadline (published,
    no usage) -> off -> on: the copy stays U1 throughout and U1 is passed on the
    re-enabled cycle. A document without usage (cut short or not) never overwrites
    the copy."""
    s3 = _bucket(utilization=True, latest=None, kept=None)
    calls, then = _scripted(monkeypatch, tmp_path, s3)
    then(_usage(1))
    _run(s3, 5, utilization=True)
    for n, cut in ((2, False), (3, True), (4, False)):
        then(_off(n, cut=cut))
        _run(s3, 5 + 5 * n, utilization=False)
        assert s3.objects[KEPT] == _usage(1), n
    assert s3.objects[h.STATE_LATEST_KEY] == _off(4)
    then(_usage(5))
    _run(s3, 30, utilization=True)
    assert Path(_flag(calls[-1]) or "").name == "utilization-previous.json"
    assert [key for key, _b, _e in s3.puts].count(KEPT) == 1, "사본은 켬 → 끔에 한 번만"


def test_toggling_from_several_windows_always_hands_over_the_newest_usage_document(
    monkeypatch, tmp_path
):
    """Several windows toggle utilization off and on (R-03). Each on -> off keeps
    the last usage document of that moment, and each off -> on passes the newest
    copy (carrying over from an older copy would roll fields that were already
    recalculated back to old values)."""
    s3 = _bucket(utilization=True, latest=None, kept=None)
    calls, then = _scripted(monkeypatch, tmp_path, s3)
    handed: list[bytes] = []
    real_observe = h._observe

    def observe(argv: list[str]) -> int:
        flag = _flag(argv)
        if flag is not None:
            handed.append(Path(flag).read_bytes())
        return real_observe(argv)

    monkeypatch.setattr(h, "_observe", observe)
    minute = 0
    for n in range(1, 4):
        then(_usage(n))
        _run(s3, minute, utilization=True)
        then(_off(n))
        _run(s3, minute + 5, utilization=False)
        assert s3.objects[KEPT] == _usage(n), n
        minute += 10
    then(_usage(9))
    _run(s3, minute, utilization=True)
    assert handed == [_usage(1), _usage(2), _usage(3)]
    assert len(calls) == 7


# ── D13-2 usage-stage failure cycle: copy = the last good usage document ─────────


def _failing_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, s3: _S3, *, level: str = "failed"
) -> list[list[str]]:
    """Engine double: writes a failed document and records `level` (default
    `failed`) in the stats (the handler learns about a failure cycle only through
    the engine stats, `--stats-out`)."""
    calls = T._install(monkeypatch, tmp_path, s3, writes=FAILED_DOC)
    real = h._observe

    def observe(argv: list[str]) -> int:
        code = real(argv)
        Path(argv[argv.index("--stats-out") + 1]).write_text(
            json.dumps({"level": level}), encoding="utf-8"
        )
        return code

    monkeypatch.setattr(h, "_observe", observe)
    return calls


def test_a_failed_cycle_keeps_the_last_good_document_before_publishing(
    monkeypatch, tmp_path, capsys
):
    """good -> failed cycle: when the engine ends with `level = failed`, the good
    previous document's bytes are written to the copy key and only then is the
    failed document published. Log line `carry = kept` (this cycle's level =
    failed). A failed document has no long windows; once it overwrites, the next
    cycle's carry-over material is gone."""
    s3 = _bucket(utilization=True, latest=USAGE_DOC, kept=None)
    calls = _failing_engine(monkeypatch, tmp_path, s3)

    h.handler({"time": T.EVENT_TIME})

    assert _flag(calls[0]) is None, "좋은 직전 문서가 있으면 사본을 넘기지 않는다"
    assert s3.objects[KEPT] == USAGE_DOC
    assert s3.objects[h.STATE_LATEST_KEY] == FAILED_DOC
    keys = [key for key, _b, _e in s3.puts]
    assert keys.index(KEPT) < keys.index(h.STATE_LATEST_KEY)
    assert [line["carry"] for line in _lines(capsys.readouterr().out)] == ["kept"]


def test_after_a_failed_cycle_the_next_cycle_gets_the_last_good_document(
    monkeypatch, tmp_path, capsys
):
    """failed -> good cycle (first recovered cycle): if the previous document is a
    failed one, the copy (the last good document) is downloaded and passed. Log line
    `carry = used`."""
    s3 = _bucket(utilization=True, latest=FAILED_DOC, kept=USAGE_DOC)
    got: list[bytes] = []
    T._install(monkeypatch, tmp_path, s3)
    real = h._observe

    def observe(argv: list[str]) -> int:
        got.append(Path(_flag(argv) or "/nonexistent").read_bytes())
        return real(argv)

    monkeypatch.setattr(h, "_observe", observe)

    h.handler({"time": T.EVENT_TIME})

    assert got == [USAGE_DOC]
    assert [line["carry"] for line in _lines(capsys.readouterr().out)] == ["used"]


@pytest.mark.parametrize(
    "utilization", [False, True], ids=["off-after-failure", "failed-again"]
)
def test_a_failed_document_never_becomes_the_kept_copy(
    monkeypatch, tmp_path, utilization
):
    """A failed document never becomes the copy: a cycle with utilization off after
    a failure (even on -> off) and a cycle continuing the failure both leave the
    copy (the last good document) as it is."""
    s3 = _bucket(utilization=utilization, latest=FAILED_DOC, kept=USAGE_DOC)
    if utilization:
        calls = _failing_engine(monkeypatch, tmp_path, s3)
    else:
        calls = T._install(monkeypatch, tmp_path, s3)

    h.handler({"time": T.EVENT_TIME})

    assert len(calls) == 1
    assert KEPT not in [key for key, _b, _e in s3.puts]
    assert s3.objects[KEPT] == USAGE_DOC


def test_a_denied_keep_before_failure_does_not_stop_the_cycle(
    monkeypatch, tmp_path, capsys
):
    """Even if writing the copy on a failure cycle is denied (older template), the
    failed document is still published (monitoring does not stop). One log line
    plus `carry = keep_failed`."""
    s3 = _bucket(utilization=True, latest=USAGE_DOC, kept=None)
    s3.deny_put.add(KEPT)
    _failing_engine(monkeypatch, tmp_path, s3)

    result = h.handler({"time": T.EVENT_TIME})

    assert result["result"] == "written"
    assert s3.objects[h.STATE_LATEST_KEY] == FAILED_DOC
    out = capsys.readouterr().out
    assert "사용량 이어받기 사본을 못 썼다(AccessDenied)" in out
    assert [line["carry"] for line in _lines(out)] == ["keep_failed"]


def test_a_good_cycle_never_writes_the_kept_copy_after_the_engine(
    monkeypatch, tmp_path
):
    """The post-engine copy write happens only on a failure cycle: a good cycle
    (`level` is not failed) makes zero requests to the copy key after the engine
    as well."""
    s3 = _bucket(utilization=True, latest=USAGE_DOC, kept=None)
    _failing_engine(monkeypatch, tmp_path, s3, level="normal")

    h.handler({"time": T.EVENT_TIME})

    assert KEPT not in [key for key, _b, _e in s3.puts] and KEPT not in s3.gets


# ── Same rules as the template and the engine ────────────────────────────────────


def test_the_kept_key_is_named_in_the_template_and_never_wakes_the_observer() -> None:
    """The copy key is the handler constant itself, appears by name in the state
    role's read and write (no wildcard), and is not in the wake rule's key list (no
    self-invocation loop)."""
    text = STACK_A.read_text()
    role = S._resource(text, "StateRole")
    line = f'- !Sub "${{ArtifactBucket.Arn}}/{KEPT}"'
    assert line in S._statement(role, "ReadInputs")
    assert line in S._statement(role, "WriteStateDocuments")
    keys = re.search(
        r"object: \{key: \[([^\]]*)\]\}", S._resource(text, "StateWakeRule")
    )
    assert keys is not None
    wake = [k.strip() for k in keys.group(1).split(",")]
    assert h.CONTROL_KEY in wake and KEPT not in wake


@pytest.mark.parametrize(
    "doc",
    [
        None,
        {},
        {"layers": {"utilization": True}},
        {"layers": {"utilization": False}},
        {"layers": {}},
        {"layers": {"utilization": "true"}},
        {"layers": {"utilization": 1}},
        {"layers": None},
        {"utilization": [], "layers": {"metric": True}},
    ],
)
def test_the_handler_and_the_engine_agree_on_what_carries_usage(doc) -> None:
    """A "document carrying usage" means `layers.utilization = true`, which the
    engine sets only on documents with utilization on. The handler (whether to keep or pass
    the copy) and the engine (what to carry over from) use the same rule. If they
    diverged, the handler would keep a copy the engine never uses, or the reverse."""
    assert h.has_utilization(doc) == U.has_utilization(doc)


@pytest.mark.parametrize(
    "doc",
    [
        None,
        {},
        {"utilization_plan": {"level": "failed"}},
        {"utilization_plan": {"level": "normal"}},
        {"utilization_plan": {"level": "over_budget"}},
        {"utilization_plan": {"level": "Failed"}},
        {"utilization_plan": {}},
        {"utilization_plan": None},
        {"utilization_plan": "failed"},
    ],
)
def test_the_handler_and_the_engine_agree_on_what_a_failed_document_is(doc) -> None:
    """A "failed document" means `utilization_plan.level = failed` (D13-2). The handler
    (whether to protect or pass the copy) and the engine (whether to prefer the good
    document) use the same rule."""
    assert h.usage_failed(doc) == U.usage_failed(doc)


# ── Handler and engine together: the first re-enabled cycle after a 6-hour break ─

UTC = timezone.utc
EV0 = datetime(2026, 10, 4, 12, 0, tzinfo=UTC)


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@contextlib.contextmanager
def _real_engine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_S3]:
    """Handler -> engine (`nettopo observe` in the same process). Only the AWS entry
    is faked (`util_world.fake_aws`); source detection is skipped (the fake world
    has no such service)."""
    import util_world

    from nettopo import cli
    from nettopo.sources import SourceScan

    s3 = _S3({h.STRUCTURE_LATEST_KEY: json.dumps(util_world.structure()).encode()})
    monkeypatch.setattr(h.boto3, "client", lambda service, **_: s3)
    monkeypatch.setattr(cli, "detect_sources", lambda *a, **k: SourceScan.not_scanned())
    monkeypatch.setenv("ARTIFACT_BUCKET", T.BUCKET)
    monkeypatch.setenv("MEMBER_ROLE_NAME", T.ROLE)
    monkeypatch.setenv("NETTOPO_TMP", str(tmp_path / "tmp"))
    for name in (
        "AWS_LAMBDA_FUNCTION_NAME",
        "FLOW_LOGS",
        "MEMBER_EXTERNAL_ID",
        "STATE_TIMEOUT_SECONDS",
        "STATE_MEMORY_MB",
    ):
        monkeypatch.delenv(name, raising=False)
    yield s3


def _live(s3: _S3, moment: datetime, *, live: bool, utilization: bool) -> None:
    """Write the control key at that moment (server-side expiry ceiling = last PUT +
    8 hours, so `LastModified` is set to that moment)."""
    s3.objects[h.CONTROL_KEY] = T._control(
        live=live,
        utilization=utilization,
        expiresAt=_iso(moment + timedelta(hours=1)),
    )
    s3.modified[h.CONTROL_KEY] = moment


def _tick(s3: _S3, moment: datetime) -> dict[str, Any]:
    """One 5-minute turn (event time = `moment`, engine observation time = 30 s
    later)."""
    import util_world

    with util_world.fake_aws(_iso(moment + timedelta(seconds=30))):
        return h.handler({"time": _iso(moment)})


def _pending(s3: _S3) -> tuple[int, int]:
    doc = json.loads(s3.objects[h.STATE_LATEST_KEY])
    rows = [
        w
        for i in doc.get("utilization") or []
        for m in i["measures"]
        for w in m.get("windows") or []
        if w["minutes"] >= 10080
    ]
    return sum(1 for w in rows if w.get("pending")), len(rows)


@pytest.mark.parametrize(
    ("gap", "monitoring", "want"),
    [
        (
            timedelta(hours=6),
            True,
            0,
        ),  # the path seen on the dev account (monitoring on, utilization off): 77 before the fix
        (timedelta(hours=6), False, 0),  # monitoring off too: 0 even before the fix
        (
            timedelta(hours=25),
            True,
            77,
        ),  # a break over a day = same as turning on for the first time (24-hour max age, R13)
    ],
    ids=["six-hours-monitoring-on", "six-hours-monitoring-off", "a-day-and-more"],
)
def test_a_break_comes_back_without_pending_through_the_handler_and_the_engine(
    monkeypatch, tmp_path, capsys, gap, monitoring, want
):
    """Handler + engine: 12 cycles on (one full round) -> break (with monitoring on
    and utilization off, three cycles across the break rather than every 5 minutes;
    with monitoring off too, zero published) -> the "calculating" count (out of 84
    long fields) in `state-latest.json` on the first re-enabled cycle matches the
    log line's `pending`. A break with only utilization off passes the copy
    (`carry = used`)."""
    with _real_engine(monkeypatch, tmp_path) as s3:
        moment = EV0
        for _ in range(12):
            _live(s3, moment, live=True, utilization=True)
            _tick(s3, moment)
            moment += timedelta(minutes=5)
        assert _pending(s3) == (0, 84), "전제: 한 바퀴 뒤 긴 칸 전부 값"
        last_on = moment - timedelta(minutes=5)
        back = last_on + gap
        stops = (
            last_on + timedelta(minutes=5),
            last_on + gap / 2,
            back - timedelta(minutes=5),
        )
        for stop in stops:
            _live(s3, stop, live=monitoring, utilization=False)
            _tick(s3, stop)
        latest = json.loads(s3.objects[h.STATE_LATEST_KEY])
        assert ("utilization" in latest) is (not monitoring), "전제: 쉼의 모양"
        capsys.readouterr()
        _live(s3, back, live=True, utilization=True)
        _tick(s3, back)
        line = _lines(capsys.readouterr().out)[-1]
        assert _pending(s3) == (want, 84)
        assert line["pending"] == want
        assert line["carry"] == ("used" if monitoring else None)


@pytest.mark.parametrize(
    ("failures", "gap", "want"),
    [
        (1, timedelta(minutes=5), 0),  # good -> 1 failed -> good: 77 before the fix
        (
            3,
            timedelta(hours=25),
            77,
        ),  # failure continuing over a day -> "calculating" (24-hour max age)
    ],
    ids=["one-failed-cycle", "failing-for-a-day-and-more"],
)
def test_a_failed_usage_cycle_comes_back_without_pending_through_the_handler_and_the_engine(
    monkeypatch, tmp_path, capsys, failures, gap, want
):
    """D13-2 handler + engine: 12 good cycles -> usage-stage failure cycle (fake
    exception; the page says usage could not be calculated) -> the "calculating"
    count (out of 84 long fields) on the first recovered cycle. The first failure
    cycle keeps the last good document before publishing (`carry = kept`), and the
    first recovered cycle receives that copy (`carry = used`)."""
    from nettopo import utilization as engine_usage

    def broken(*_a: Any, **_k: Any) -> Any:
        raise KeyError("가짜 결함")

    with _real_engine(monkeypatch, tmp_path) as s3:
        moment = EV0
        for _ in range(12):
            _live(s3, moment, live=True, utilization=True)
            _tick(s3, moment)
            moment += timedelta(minutes=5)
        assert _pending(s3) == (0, 84), "전제: 한 바퀴 뒤 긴 칸 전부 값"
        last_on = moment - timedelta(minutes=5)
        back = last_on + gap + timedelta(minutes=5)
        stops = [last_on + timedelta(minutes=5)]
        if failures > 1:
            stops += [last_on + gap / 2, last_on + gap]
        capsys.readouterr()
        with monkeypatch.context() as patch:
            patch.setattr(engine_usage, "_assemble", broken)
            for stop in stops:
                _live(s3, stop, live=True, utilization=True)
                _tick(s3, stop)
        notes = [line["carry"] for line in _lines(capsys.readouterr().out)]
        latest = json.loads(s3.objects[h.STATE_LATEST_KEY])
        assert latest["utilization_plan"]["level"] == "failed", (
            "전제: 결함 문서가 게시됐다"
        )
        assert notes == ["kept", *["used"] * (failures - 1)]
        _live(s3, back, live=True, utilization=True)
        _tick(s3, back)
        line = _lines(capsys.readouterr().out)[-1]
        assert _pending(s3) == (want, 84)
        assert line["pending"] == want and line["carry"] == "used"
