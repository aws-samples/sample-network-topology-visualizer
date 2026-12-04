"""Warm-container memory of the state tier handler: running N cycles back to back
in the same process, does a cycle avoid carrying over the memory the previous one
used?

The engine runs inside the handler process (`handler._observe`). A warm Lambda
container takes the next invocation every 5 minutes in the same process, so what
one invocation leaves behind is carried into the next. Measured (2026-12-02,
recorded replay, Lambda Python 3.12 image), what was carried over was not live
objects but (1) cyclic garbage not yet collected (botocore sessions and clients)
and (2) memory the allocator holds while free (glibc `fordblks`, fragmentation).
So the handler returns both at the end of every invocation
(`handler.release_memory`). What this measures:

- Even when every cycle creates engine-like cyclic garbage, zero garbage carries
  into the next cycle and the carried Python heap does not grow (all platforms).
- The C heap (glibc) that an engine-like thread used and released is returned to
  the OS at the end of each cycle (Linux glibc only; Mac has no `malloc_trim`).

Measured with automatic GC disabled: this models the fact that nothing is
collected in a frozen container (between invocations), and removes the chance of
passing because automatic GC happened to run (an assertion that cannot fail). No
real S3 and no real engine is called (the same doubles as `test_state_handler.py`).
"""

from __future__ import annotations

import gc
import json
import sys
import threading
import tracemalloc
from pathlib import Path
from typing import Any

import handler as h
import pytest
import test_state_handler as T

from nettopo.awsguard import read_only_client, read_only_session

CYCLES = 6


@pytest.fixture(autouse=True)
def _isolated_aws(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same isolation as the engine tests (`engine/tests/conftest.py`): the
    developer shell's profile does not take part in client creation (no calls are
    made)."""
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "dummy")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "dummy")  # pragma: allowlist secret
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture
def _frozen_gc() -> Any:
    """Automatic GC off; always restored at the end."""
    was = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        if was:
            gc.enable()


class _CycleJunk:
    """Marker for the cyclic garbage the engine holds and drops during one cycle
    (self-referencing, so reference counting alone does not free it); 256 KB each."""

    def __init__(self) -> None:
        self.me = self
        self.payload = bytearray(256 * 1024)


def _live_junk() -> int:
    return sum(1 for o in gc.get_objects() if type(o) is _CycleJunk)


def _engine_like(argv: list[str]) -> int:
    """Engine-like: create and drop one account session plus clients (the same
    shape the engine's `_SessionCache` builds, with reference cycles) and marker
    cycles, then write the document."""
    session = read_only_session(region_name="us-east-1")
    clients = [
        read_only_client(service, session=session, region_name="us-east-1")
        for service in ("sts", "cloudwatch")
    ]
    junk = [_CycleJunk() for _ in range(16)]
    del session, clients, junk
    Path(argv[argv.index("--out") + 1]).write_bytes(T.OBSERVATION)
    return 0


def test_consecutive_cycles_carry_no_garbage_and_no_growing_heap(
    monkeypatch, tmp_path, _frozen_gc
):
    """`CYCLES` cycles in the same process, each producing about 4 MB of cyclic
    garbage plus a botocore session. If the handler did not collect at the end, the
    markers would pile up 16, 32, 48 ... and the Python heap would grow every cycle
    (frozen container: nobody collects before the next invocation)."""
    s3 = T._ready_bucket()
    T._install(monkeypatch, tmp_path, s3)
    monkeypatch.setattr(h, "_observe", _engine_like)
    tracemalloc.start()
    try:
        carried: list[int] = []
        junk: list[int] = []
        for _ in range(CYCLES):
            assert h.handler({"time": T.EVENT_TIME})["result"] in (
                "written",
                "already-written",
            )
            junk.append(_live_junk())
            carried.append(tracemalloc.get_traced_memory()[0])
    finally:
        tracemalloc.stop()
    assert junk == [0] * CYCLES, f"다음 주기로 넘어간 순환 쓰레기(표지 수) {junk}"
    grew = [round((b - carried[0]) / 2**20, 1) for b in carried]
    # Growth of the carried heap <= 1 MB (noise, after the first cycle's lazy
    # imports); without collection it grows by more than 4 MB per cycle
    assert max(grew) <= 1.0, f"주기마다 넘어간 파이썬 힙의 늘음(MB) {grew}"


def test_the_engine_is_given_the_same_arguments_with_memory_release(
    monkeypatch, tmp_path
):
    """Releasing happens outside the cycle: engine arguments, published bytes and
    the return value are unchanged (output bytes unchanged)."""
    s3 = T._ready_bucket()
    calls = T._install(monkeypatch, tmp_path, s3)
    released: list[int] = []
    monkeypatch.setattr(h, "release_memory", lambda: released.append(1))
    result = h.handler({"time": T.EVENT_TIME})
    assert released == [1]
    assert result["result"] == "written" and len(calls) == 1
    assert [body for _key, body, _extra in s3.puts] == [T.OBSERVATION] * 2


def test_memory_is_released_on_every_way_out(monkeypatch, tmp_path):
    """Memory is released however the call ends: published, off, engine failure (the
    exception still propagates). A failure of releasing itself does not change the
    cycle's result."""
    released: list[str] = []
    monkeypatch.setattr(h, "release_memory", lambda: released.append("x"))

    s3 = T._ready_bucket()
    T._install(monkeypatch, tmp_path, s3)
    h.handler({"time": T.EVENT_TIME})
    off = T._FakeS3({h.STRUCTURE_LATEST_KEY: b"{}"})
    T._install(monkeypatch, tmp_path, off)
    assert h.handler({"time": T.EVENT_TIME})["live"] is False
    T._install(monkeypatch, tmp_path, T._ready_bucket(), exit_code=1)
    with pytest.raises(h.ObserveError):
        h.handler({"time": T.EVENT_TIME})
    assert released == ["x"] * 3

    def broken() -> None:
        raise RuntimeError("가짜 돌려주기 결함")

    monkeypatch.setattr(h, "release_memory", broken)
    T._install(monkeypatch, tmp_path, T._ready_bucket())
    assert h.handler({"time": T.EVENT_TIME})["result"] == "written"


def test_the_cycle_line_says_what_the_container_carried_in(
    monkeypatch, tmp_path, capsys
):
    """The one-line log carries `rss_start_mb` (resident memory this invocation
    carried in) and `rss_end_mb` (before releasing): the fields for checking "is it
    flat across cycles" on real Lambda. The lifetime maximum (`max_rss_life_mb`)
    never goes down, so it cannot show the effect of releasing. Outside Linux (no
    `/proc`) the values are `None`."""
    s3 = T._ready_bucket()
    T._install(monkeypatch, tmp_path, s3)
    h.handler({"time": T.EVENT_TIME})
    lines = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith(h.CYCLE_TAG + " ")
    ]
    doc = json.loads(lines[0].split(" ", 1)[1])
    assert {"max_rss_life_mb", "rss_start_mb", "rss_end_mb"} <= set(doc)
    if sys.platform.startswith("linux"):
        assert doc["rss_start_mb"] > 0 and doc["rss_end_mb"] > 0
    else:
        assert doc["rss_start_mb"] is None and doc["rss_end_mb"] is None


# ── Linux glibc: is the C heap returned to the OS? ───────────────────────────────


def _glibc() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    import ctypes

    try:
        return hasattr(ctypes.CDLL("libc.so.6"), "malloc_trim")
    except OSError:
        return False


# Small objects that outlive a cycle (a model of the long-lived pieces the engine
# creates every cycle). They sit on top of the freed space so the top of the heap
# cannot be trimmed
_PINS: list[bytes] = []


def _threaded_churn(argv: list[str]) -> int:
    """Like the engine's thread pool: a worker thread writes 64 MB to the C heap
    (objects over 512 B = glibc), places one long-lived piece on top, and drops the
    64 MB."""

    def work() -> None:
        chunks = [bytes(4096) for _ in range(16_384)]
        _PINS.append(bytes(4096))
        del chunks

    worker = threading.Thread(target=work)
    worker.start()
    worker.join()
    Path(argv[argv.index("--out") + 1]).write_bytes(T.OBSERVATION)
    return 0


@pytest.mark.skipif(
    not _glibc(), reason="glibc(malloc_trim) 가 없다 — 리눅스(Lambda 이미지)에서 잰다"
)
def test_each_cycle_hands_the_freed_c_heap_back_to_the_os(monkeypatch, tmp_path):
    """Every cycle a worker thread uses and drops 64 MB. If the handler releases at
    the end, the resident memory the next invocation carries in (the same value as
    `rss_start_mb`) does not grow. Without releasing, glibc holds those 64 MB while
    free (the piece on top keeps it from trimming on its own), and it stays at
    +64 MB after the first cycle."""
    s3 = T._ready_bucket()
    T._install(monkeypatch, tmp_path, s3)
    monkeypatch.setattr(h, "_observe", _threaded_churn)
    gc.collect()
    h._malloc_trim()
    start = h._rss_now_mb()
    assert start is not None
    carried = []
    for _ in range(CYCLES):
        h.handler({"time": T.EVENT_TIME})
        carried.append(round(h._rss_now_mb() - start, 1))
    _PINS.clear()
    # Carried growth <= 16 MB (fragments, page-boundary noise); without releasing it
    # exceeds 64 MB
    assert max(carried) <= 16.0, f"주기 끝마다 들고 간 상주 메모리의 늘음(MB) {carried}"


# ── Low memory headroom warning (user approval 2026-12-02; measured value = the VM's
#    share, 2026-12-04): one line when the peak is 85% or more of the installed
#    memory (`STATE_MEMORY_MB`) ───────────────────────────────────────────────────


# MemTotal (kB) of the fake VM. The tests write "what the VM uses" as
# MemTotal - MemAvailable (well above the limit)
_FAKE_TOTAL_KB = 8 * 1024 * 1024


@pytest.fixture(autouse=True)
def _fresh_container_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lifetime maximum of the VM share (`_MEM_USED_LIFE_MB`) is a module global,
    so every test counts from 0 like a new (cold) container."""
    monkeypatch.setattr(h, "_MEM_USED_LIFE_MB", [0.0])


def _fake_meminfo(tmp_path: Path, used_mb: float, *, name: str = "meminfo") -> str:
    """Lambda's `/proc/meminfo` shape (kB, each line `Name: value kB`), with
    MemTotal - MemAvailable = `used_mb`."""
    used_kb = int(used_mb * 1024)
    path = tmp_path / name
    path.write_text(
        f"MemTotal:       {_FAKE_TOTAL_KB} kB\n"
        f"MemFree:        {_FAKE_TOTAL_KB - used_kb - 2048} kB\n"
        f"MemAvailable:   {_FAKE_TOTAL_KB - used_kb} kB\n"
        "Buffers:            1024 kB\n"
        "Cached:            40960 kB\n",
        encoding="ascii",
    )
    return str(path)


def _run_with_peak(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    peak_mb: float,
    limit: str | None,
    s3: Any = None,
    exit_code: int = 0,
    vm_used_mb: float | None = None,
    meminfo: bool = True,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Pin the process peak (`_max_rss_mb`, the source of `max_rss_life_mb`) and what
    the VM uses (a fake `/proc/meminfo`; without it, = the peak), then run one cycle.
    Returns (one-line logs, warning lines). Current resident memory = the peak (it has
    dropped 0 from the peak). `meminfo=False` = a place with neither `/proc/meminfo`
    nor cgroup."""
    T._install(monkeypatch, tmp_path, s3 or T._ready_bucket(), exit_code=exit_code)
    if limit is None:
        monkeypatch.delenv("STATE_MEMORY_MB", raising=False)
    else:
        monkeypatch.setenv("STATE_MEMORY_MB", limit)
    monkeypatch.setattr(h, "_max_rss_mb", lambda: peak_mb)
    monkeypatch.setattr(h, "_rss_now_mb", lambda: peak_mb)
    monkeypatch.setattr(
        h,
        "MEMINFO_PATH",
        _fake_meminfo(tmp_path, peak_mb if vm_used_mb is None else vm_used_mb)
        if meminfo
        else str(tmp_path / "no-meminfo"),
    )
    monkeypatch.setattr(h, "CGROUP_PEAK_PATHS", (str(tmp_path / "no-cgroup"),))
    capsys.readouterr()
    try:
        h.handler({"time": T.EVENT_TIME})
    except h.ObserveError:
        pass
    out = capsys.readouterr().out.splitlines()
    cycles = [
        json.loads(line.split(" ", 1)[1])
        for line in out
        if line.startswith(h.CYCLE_TAG + " ")
    ]
    return cycles, [line for line in out if line.startswith("Low memory headroom")]


@pytest.mark.parametrize(
    ("limit", "peak", "want"),
    [
        ("1000", 840.0, None),  # 84%
        ("1000", 849.9, None),  # just under the threshold
        (
            "1000",
            850.0,
            "Low memory headroom — used 850 MB of 1000 MB (85%) · consider raising StateMemoryMb"
            " / 메모리 여유 부족 — 사용 850 MB / 한도 1000 MB(85%) · StateMemoryMb 증설 검토",
        ),
        ("1024", 860.1, None),  # 84.0%
        (
            "1024",
            870.5,
            "Low memory headroom — used 870 MB of 1024 MB (85%) · consider raising StateMemoryMb"
            " / 메모리 여유 부족 — 사용 870 MB / 한도 1024 MB(85%) · StateMemoryMb 증설 검토",
        ),
        (
            "1024",
            1023.0,
            "Low memory headroom — used 1023 MB of 1024 MB (99%) · consider raising StateMemoryMb"
            " / 메모리 여유 부족 — 사용 1023 MB / 한도 1024 MB(99%) · StateMemoryMb 증설 검토",
        ),
    ],
)
def test_memory_warning_starts_at_85_percent_of_the_install_memory(
    monkeypatch, tmp_path, capsys, limit, peak, want
):
    """Below 85%, nothing extra is printed (the one-line log's `mem_warn` is false);
    at 85% or more, exactly one warning line (same peak, same verdict)."""
    cycles, warnings = _run_with_peak(
        monkeypatch, tmp_path, capsys, peak_mb=peak, limit=limit
    )
    assert len(cycles) == 1 and cycles[0]["max_rss_life_mb"] == peak
    assert cycles[0]["mem_used_mb"] == peak and cycles[0]["mem_src"] == "meminfo"
    assert warnings == ([] if want is None else [want])
    assert cycles[0]["mem_warn"] is (want is not None)


@pytest.mark.parametrize("limit", [None, "", "abc", "0", "-1", " 1024"])
def test_memory_warning_without_a_usable_limit_never_fires_or_crashes(
    monkeypatch, tmp_path, capsys, limit
):
    """With the installed memory unknown (older template = no environment variable,
    not a number, 0), it neither dies nor warns, and the cycle publishes as usual."""
    cycles, warnings = _run_with_peak(
        monkeypatch, tmp_path, capsys, peak_mb=5000.0, limit=limit
    )
    assert warnings == []
    assert len(cycles) == 1 and cycles[0]["mem_warn"] is False
    assert cycles[0]["result"] == "written"


def test_memory_warning_also_on_a_failed_cycle_and_never_without_a_cycle(
    monkeypatch, tmp_path, capsys
):
    """A cycle where the engine failed still reports that cycle's peak (line
    `engine_failed`, one warning line). An invocation that did not run the engine
    (off) has no line and so no warning."""
    cycles, warnings = _run_with_peak(
        monkeypatch, tmp_path, capsys, peak_mb=900.0, limit="1000", exit_code=1
    )
    assert [c["result"] for c in cycles] == ["engine_failed"]
    assert cycles[0]["mem_warn"] is True and len(warnings) == 1
    off = T._FakeS3({h.STRUCTURE_LATEST_KEY: b"{}"})
    cycles, warnings = _run_with_peak(
        monkeypatch, tmp_path, capsys, peak_mb=900.0, limit="1000", s3=off
    )
    assert cycles == [] and warnings == []


# ── What the warning measures = the VM share that tracks Lambda REPORT's ─────────
#    `Max Memory Used` (2026-12-04, measured on real Lambda: REPORT 93.4% but rss
#    75.8%, so zero warnings) ───────────────────────────────────────────────────────


def test_the_warning_fires_on_the_vm_reading_even_when_the_process_rss_is_low(
    monkeypatch, tmp_path, capsys
):
    """The real Lambda case (size L, 1024 MB, 4 hours and 42 cycles): the VM uses
    956 MB (93%) while this process peaks at 776 MB (75%). The warning fires on the
    VM share.

    What breaks on screen if this fails: the function runs 70 MB short of the limit
    and the log has not one "consider raising" line. The customer finds out only
    after the monitoring screen freezes for 5 minutes in a cycle that ran out of
    memory."""
    cycles, warnings = _run_with_peak(
        monkeypatch, tmp_path, capsys, peak_mb=776.0, vm_used_mb=956.0, limit="1024"
    )
    assert len(cycles) == 1
    doc = cycles[0]
    # The old value is still carried, so both can be compared with REPORT on real Lambda
    assert doc["max_rss_life_mb"] == 776.0
    assert doc["mem_used_mb"] == 956.0 and doc["mem_src"] == "meminfo"
    assert doc["mem_total_mb"] == _FAKE_TOTAL_KB / 1024
    assert doc["mem_warn"] is True
    assert warnings == [
        "Low memory headroom — used 956 MB of 1024 MB (93%) · consider raising StateMemoryMb"
        " / 메모리 여유 부족 — 사용 956 MB / 한도 1024 MB(93%) · StateMemoryMb 증설 검토"
    ]


def test_without_meminfo_or_cgroup_the_warning_uses_rss_plus_the_documented_margin(
    monkeypatch, tmp_path, capsys
):
    """If neither `/proc/meminfo` nor the cgroup peak can be read, use rss + 180 MB
    (the gap measured on real Lambda). The one-line log says so with
    `mem_src = rss+180`."""
    cycles, warnings = _run_with_peak(
        monkeypatch, tmp_path, capsys, peak_mb=700.0, limit="1024", meminfo=False
    )
    doc = cycles[0]
    assert doc["mem_src"] == f"rss+{h.RSS_MARGIN_MB}" == "rss+180"
    assert doc["mem_used_mb"] == 880.0 and doc["mem_total_mb"] is None
    assert doc["mem_cg_peak_mb"] is None
    assert doc["mem_warn"] is True and len(warnings) == 1  # 700 is 68%, 880 is 85%


def test_the_vm_reading_keeps_the_containers_life_peak(monkeypatch, tmp_path, capsys):
    """A warm container keeps the previous cycle's VM-share peak (956) even when the
    next cycle is lower (600). Same sense as `max_rss_life_mb`; a cold start counts
    again."""
    _run_with_peak(
        monkeypatch, tmp_path, capsys, peak_mb=776.0, vm_used_mb=956.0, limit="1024"
    )
    cycles, warnings = _run_with_peak(
        monkeypatch, tmp_path, capsys, peak_mb=776.0, vm_used_mb=600.0, limit="1024"
    )
    assert cycles[0]["mem_used_mb"] == 956.0 and len(warnings) == 1


# ── The reader functions, on fake file contents ─────────────────────────────────────


LAMBDA_MEMINFO = """MemTotal:        1048576 kB
MemFree:          102400 kB
MemAvailable:      69632 kB
Buffers:               0 kB
Cached:            51200 kB
SwapCached:            0 kB
"""


def test_meminfo_reader_takes_total_minus_available(tmp_path):
    """MemTotal - MemAvailable (kB to MB), and MemTotal. On a 1 GB VM, MemAvailable
    68 MB = 956 MB used."""
    path = tmp_path / "meminfo"
    path.write_text(LAMBDA_MEMINFO, encoding="ascii")
    assert h.read_meminfo_mb(str(path)) == (956.0, 1024.0)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "MemTotal:        1048576 kB\nMemFree:  1 kB\n",  # no MemAvailable (a very old kernel)
        "MemAvailable:   69632 kB\n",  # no MemTotal
        "MemTotal:   abc kB\nMemAvailable:   1 kB\n",
        "MemTotal:   0 kB\nMemAvailable:   0 kB\n",
    ],
)
def test_meminfo_reader_returns_none_on_unusable_content(tmp_path, content):
    path = tmp_path / "meminfo"
    path.write_text(content, encoding="ascii")
    assert h.read_meminfo_mb(str(path)) is None


def test_meminfo_reader_returns_none_without_the_file(tmp_path):
    assert h.read_meminfo_mb(str(tmp_path / "absent")) is None


def test_cgroup_reader_takes_the_first_readable_peak(tmp_path):
    """Without v2 `memory.peak`, v1 `memory.max_usage_in_bytes`; bytes to MB. If the
    value is not a number (`max`), go on to the next file."""
    v2 = tmp_path / "memory.peak"
    v1 = tmp_path / "memory.max_usage_in_bytes"
    v1.write_text(f"{900 * 1024 * 1024}\n", encoding="ascii")
    assert h.read_cgroup_peak_mb((str(v2), str(v1))) == 900.0
    v2.write_text("max\n", encoding="ascii")
    assert h.read_cgroup_peak_mb((str(v2), str(v1))) == 900.0
    v2.write_text(f"{512 * 1024 * 1024}\n", encoding="ascii")
    assert h.read_cgroup_peak_mb((str(v2), str(v1))) == 512.0
    assert h.read_cgroup_peak_mb((str(tmp_path / "none"),)) is None


@pytest.mark.parametrize(
    ("rss_peak", "rss_now", "meminfo", "cgroup", "want"),
    [
        # 1: VM share + how far this process dropped from its peak (776 - 700) = the
        #    VM share when this process was at its peak
        (776.0, 700.0, (880.0, 1024.0), 990.0, (956.0, "meminfo")),
        # Nothing is added if now is higher; if current resident memory is unknown,
        # the sample as is
        (776.0, 800.0, (880.0, 1024.0), None, (880.0, "meminfo")),
        (776.0, None, (880.0, 1024.0), None, (880.0, "meminfo")),
        (
            776.0,
            700.0,
            None,
            990.0,
            (990.0, "cgroup"),
        ),  # 2: cgroup only without meminfo
        (776.0, 700.0, None, None, (956.0, "rss+180")),  # 3: rss + 180 without both
    ],
)
def test_vm_memory_used_picks_meminfo_then_cgroup_then_rss_margin(
    rss_peak, rss_now, meminfo, cgroup, want
):
    assert h.vm_memory_used_mb(rss_peak, rss_now, meminfo, cgroup) == want
