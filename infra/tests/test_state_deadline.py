"""Time safety net of the state tier handler (plan
`docs/plans/utilization-budget-plan.md` §7, §11.3 H1-H7, the handler side of H10,
ADR 0011 D12), PR-4.

What this measures is "what happens when time runs short":

- Does the engine get "remaining time minus the handler reserve" as its deadline
  (H1)? If the steps before the engine used up the time, does it not run and not
  end as a success (H2)?
- When the backstop fires outside the engine, does it upload nothing and end with
  the dedicated exception, and is the timer always disarmed (H4)? Off the main
  thread, does it keep running (H5)?
- Does every cycle print one `NETTOPO_CYCLE` line with no account IDs (H6)? Are
  the install values passed to the engine (the handler side of H10)?

No real S3 and no real engine is called (the same doubles as
`test_state_handler.py`). The engine side of the deadline and backstop is in
`engine/tests/test_deadline.py`.
"""

from __future__ import annotations

import json
import re
import signal
import threading
import time
from pathlib import Path
from typing import Any

import handler as h
import pytest
import test_state_handler as T

from nettopo.deadline import DeadlineReached


class _Ctx:
    """Double for the Lambda `context`: the remaining time (ms) never changes."""

    def __init__(self, remaining_s: float) -> None:
        self._ms = int(remaining_s * 1000)

    def get_remaining_time_in_millis(self) -> int:
        return self._ms


def _lines(text: str) -> list[dict[str, Any]]:
    return [
        json.loads(line.split(" ", 1)[1])
        for line in text.splitlines()
        if line.startswith(h.CYCLE_TAG + " ")
    ]


def _arg(argv: list[str], flag: str) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv else None


@pytest.fixture(autouse=True)
def _no_alarm_left() -> Any:
    """No test leaves a timer armed (a leftover one would kill pytest with SIGALRM
    during a later test), so it is always disarmed at the end."""
    yield
    signal.setitimer(signal.ITIMER_REAL, 0)


# ── H1 deadline ──────────────────────────────────────────────────────────────────


def test_the_engine_gets_the_remaining_time_minus_the_reserve(monkeypatch, tmp_path):
    """H1: with a `context`, `--deadline-seconds` = remaining time minus 20 s
    (measured after the S3 downloads, right before the engine), and a stats file
    path is passed too."""
    s3 = T._ready_bucket()
    calls = T._install(monkeypatch, tmp_path, s3)

    h.handler({"time": T.EVENT_TIME}, _Ctx(240.0))

    assert _arg(calls[0], "--deadline-seconds") == "220.0"
    assert _arg(calls[0], "--stats-out") is not None


def test_without_a_context_there_is_no_deadline(monkeypatch, tmp_path):
    """H1: without a `context` (local runs, tests) there is no deadline argument, as
    before (determinism; no dedicated client settings on the engine side either)."""
    s3 = T._ready_bucket()
    calls = T._install(monkeypatch, tmp_path, s3)

    h.handler({"time": T.EVENT_TIME})

    assert "--deadline-seconds" not in calls[0]


# ── H2 not enough time left ──────────────────────────────────────────────────────


def test_too_little_time_left_does_not_run_and_is_not_a_success(
    monkeypatch, tmp_path, capsys
):
    """H2: if the engine's share (remaining time minus 20) is under 30 s, it does
    not run and nothing is uploaded. It ends not with a normal return but with
    `CycleNotPublished` (kept in the error metric and the DLQ), plus one log line
    (`skipped_low_time`)."""
    s3 = T._ready_bucket()
    calls = T._install(monkeypatch, tmp_path, s3)

    with pytest.raises(h.CycleNotPublished):
        h.handler({"time": T.EVENT_TIME}, _Ctx(45.0))

    assert calls == [], "시간이 없는데 엔진을 돌렸다"
    assert s3.puts == []
    lines = _lines(capsys.readouterr().out)
    assert [line["result"] for line in lines] == ["skipped_low_time"]


# ── H4 backstop ──────────────────────────────────────────────────────────────────


def test_a_backstop_out_of_the_engine_publishes_nothing_and_is_not_a_success(
    monkeypatch, tmp_path, capsys
):
    """H4: a `DeadlineReached` that escapes the engine means nothing is uploaded
    (even if the engine already wrote the file, that document was not finished).
    It ends with the dedicated exception and one log line (`backstop`); the timer
    is disarmed and the SIGALRM handler restored."""
    s3 = T._ready_bucket()
    T._install(monkeypatch, tmp_path, s3)
    before = signal.getsignal(signal.SIGALRM)

    def ringing(argv: list[str]) -> int:
        Path(argv[argv.index("--out") + 1]).write_bytes(T.OBSERVATION)
        raise DeadlineReached("가짜 백스톱")

    monkeypatch.setattr(h, "_observe", ringing)
    with pytest.raises(h.CycleNotPublished):
        h.handler({"time": T.EVENT_TIME}, _Ctx(240.0))

    assert s3.puts == [], "백스톱 뒤에 올렸다"
    assert [line["result"] for line in _lines(capsys.readouterr().out)] == ["backstop"]
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0), "타이머를 끄지 않았다"
    assert signal.getsignal(signal.SIGALRM) == before


def test_the_backstop_really_rings_inside_a_blocked_engine(monkeypatch, tmp_path):
    """H4, with a real timer: once remaining time minus the backstop reserve has
    passed, the blocked engine call breaks right there (`DeadlineReached`) and
    nothing is uploaded."""
    s3 = T._ready_bucket()
    T._install(monkeypatch, tmp_path, s3)
    monkeypatch.setattr(h, "BACKSTOP_RESERVE_S", 240.0 - 0.2)
    woke: list[float] = []

    def blocked(_argv: list[str]) -> int:
        start = time.monotonic()
        try:
            while time.monotonic() - start < 5.0:
                time.sleep(0.01)
        finally:
            woke.append(time.monotonic() - start)
        return 0

    monkeypatch.setattr(h, "_observe", blocked)
    with pytest.raises(h.CycleNotPublished):
        h.handler({"time": T.EVENT_TIME}, _Ctx(240.0))
    assert woke and woke[0] < 4.0, "백스톱이 울리지 않았다"
    assert s3.puts == []
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_a_finished_cycle_leaves_no_timer_armed(monkeypatch, tmp_path):
    """H4: a finished cycle has its timer disarmed before publishing (if it fired
    during publishing, the two half-uploaded keys would end up out of step)."""
    s3 = T._ready_bucket()
    T._install(monkeypatch, tmp_path, s3)
    armed: list[tuple[float, float]] = []
    real_put = s3.put_object

    def put(**kwargs: Any) -> Any:
        armed.append(signal.getitimer(signal.ITIMER_REAL))
        return real_put(**kwargs)

    s3.put_object = put  # type: ignore[method-assign]
    h.handler({"time": T.EVENT_TIME}, _Ctx(240.0))
    assert armed and all(a == (0.0, 0.0) for a in armed), armed


# ── H5 off the main thread ───────────────────────────────────────────────────────


def test_without_the_main_thread_the_cycle_runs_on_cooperative_checks(
    monkeypatch, tmp_path, capsys
):
    """H5: if `signal` cannot be set off the main thread (`ValueError`), it runs
    with only the engine's cooperative checks and no backstop, logs one line, and
    does not die."""
    s3 = T._ready_bucket()
    calls = T._install(monkeypatch, tmp_path, s3)
    got: dict[str, Any] = {}

    def run() -> None:
        try:
            got["result"] = h.handler({"time": T.EVENT_TIME}, _Ctx(240.0))
        except BaseException as exc:  # noqa: BLE001 — the test looks at what came out
            got["error"] = exc

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(30)
    assert "error" not in got, got.get("error")
    assert got["result"]["result"] == "written" and calls
    assert "백스톱을 걸 수 없다" in capsys.readouterr().out


# ── H6 one-line log ──────────────────────────────────────────────────────────────


_REQUIRED = {
    "stamp",
    "trigger",
    "layers",
    "level",
    "cut",
    "phase_s",
    "duration_s",
    "left_s",
    "max_rss_life_mb",
    "mem_used_mb",
    "mem_src",
    "cold",
    "install",
    "bytes",
    "result",
}


def test_every_cycle_prints_one_line_with_counts_and_no_account_ids(
    monkeypatch, tmp_path, capsys
):
    """H6: a published cycle also prints one line and carries the engine stats
    (`--stats-out`). It has no account-ID-shaped numbers (12 digits): even when the
    bucket name contains an account ID, the line does not."""
    monkeypatch.setattr(T, "BUCKET", "nettopo-artifacts-111122223333")
    s3 = T._ready_bucket()
    T._install(monkeypatch, tmp_path, s3)

    def engine(argv: list[str]) -> int:
        Path(argv[argv.index("--out") + 1]).write_bytes(T.OBSERVATION)
        Path(_arg(argv, "--stats-out") or "").write_text(
            json.dumps(
                {
                    "level": "normal",
                    "cut": {"phase": "util_long", "unit": 7},
                    "phase_s": {"collect": 1.0},
                    "timed_out": 3,
                }
            ),
            encoding="utf-8",
        )
        return 0

    monkeypatch.setattr(h, "_observe", engine)
    h.handler({"time": T.EVENT_TIME}, _Ctx(240.0))

    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if line.startswith(h.CYCLE_TAG + " ")]
    assert len(lines) == 1
    doc = json.loads(lines[0].split(" ", 1)[1])
    assert _REQUIRED <= set(doc), sorted(_REQUIRED - set(doc))
    assert doc["result"] == "written" and doc["bytes"] == len(T.OBSERVATION)
    assert doc["cut"] == {"phase": "util_long", "unit": 7} and doc["timed_out"] == 3
    assert doc["stamp"] == T.STAMP and doc["trigger"] == "schedule"
    assert doc["duration_s"] == 0.0 and doc["left_s"] == 240.0
    assert not re.search(r"\d{12}", lines[0]), "한 줄 로그에 계정 ID 모양 숫자"


def test_an_engine_failure_still_prints_its_line(monkeypatch, tmp_path, capsys):
    """H6, H3: even when the engine exits non-zero there is one line
    (`engine_failed`) and nothing is uploaded (the same rule as break
    `실패한관측업로드`)."""
    s3 = T._ready_bucket()
    T._install(monkeypatch, tmp_path, s3, exit_code=1)

    with pytest.raises(h.ObserveError):
        h.handler({"time": T.EVENT_TIME}, _Ctx(240.0))
    assert s3.puts == []
    assert [line["result"] for line in _lines(capsys.readouterr().out)] == [
        "engine_failed"
    ]


def test_an_engine_exception_still_prints_its_line_and_is_raised(
    monkeypatch, tmp_path, capsys
):
    """H6: even when the engine raises (a defect) there is one line
    (`engine_failed`), the exception propagates unchanged (never turned into a
    quiet success), and nothing is uploaded."""
    s3 = T._ready_bucket()
    T._install(monkeypatch, tmp_path, s3)

    def crashing(_argv: list[str]) -> int:
        raise KeyError("가짜 엔진 결함")

    monkeypatch.setattr(h, "_observe", crashing)
    with pytest.raises(KeyError):
        h.handler({"time": T.EVENT_TIME}, _Ctx(240.0))
    assert s3.puts == []
    assert [line["result"] for line in _lines(capsys.readouterr().out)] == [
        "engine_failed"
    ]
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


# ── H10 handler side: install values ─────────────────────────────────────────────


def test_the_install_values_reach_the_engine_only_when_the_template_gives_them(
    monkeypatch, tmp_path, capsys
):
    """H10: `STATE_TIMEOUT_SECONDS` and `STATE_MEMORY_MB` passed by the template
    become `--install-timeout-seconds` and `--install-memory-mb` (budget inputs).
    When absent (older template) nothing is passed (engine defaults = the template
    defaults), and the log line's `install` carries the same values."""
    s3 = T._ready_bucket()
    calls = T._install(monkeypatch, tmp_path, s3)
    monkeypatch.setenv("STATE_TIMEOUT_SECONDS", "200")
    monkeypatch.setenv("STATE_MEMORY_MB", "1536")
    h.handler({"time": T.EVENT_TIME}, _Ctx(240.0))
    assert _arg(calls[0], "--install-timeout-seconds") == "200"
    assert _arg(calls[0], "--install-memory-mb") == "1536"
    assert _lines(capsys.readouterr().out)[0]["install"] == {
        "timeout_s": 200,
        "memory_mb": 1536,
    }

    monkeypatch.delenv("STATE_TIMEOUT_SECONDS")
    monkeypatch.delenv("STATE_MEMORY_MB")
    s3 = T._ready_bucket()
    calls = T._install(monkeypatch, tmp_path, s3)
    h.handler({"time": T.EVENT_TIME}, _Ctx(240.0))
    assert "--install-timeout-seconds" not in calls[0]
    assert "--install-memory-mb" not in calls[0]
