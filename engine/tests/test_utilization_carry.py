"""사용량을 껐다 켜도 1주 · 1달 · 3달을 이어받는다(ADR 0011 D13 · 사용자 승인 2026-12-02).

결함(개발 계정 실측 2026-12-02): 사용량을 끈 주기의 문서에는 사용량이 없다 → 모니터링을 켠 채 사용량만 쉬었다 다시 켠 첫 주기의 직전 문서에
이월할 칸이 없다 → 조각 밖 긴 칸 전부 「계산 중」(처음 켬과 같은 수 · 한 시간 동안). 모니터링까지 끈 쉼은 아무것도 게시하지 않아 이어받았다.

고친 것: 상태 함수가 켬 → 끔 주기에 남긴 「사용량을 실은 마지막 문서」를 `--utilization-previous` 로 받는다. 이월 재료 = 사용량을 실은 문서 중
관측이 더 늦은 것(`carry_source`) · 이력 입력은 그대로 `--previous` · 24시간 · 값 없는 창 · 한도 하루 자리 규칙은 그대로.

세계 = `util_world`(가짜 계정 · 측정 28 = 긴 칸 84 · 한 바퀴 12주기 = 조각 7). 각 검사는 **틀린 규칙과 값이 갈리는** 입력을 쓴다(그 규칙을 깨는
브레이크가 `engine/prove-breaks.sh` 「사용량 이어받기(D13)」 절에 있다).
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import util_world
from test_utilization_budget import ORACLE

from nettopo import cli
from nettopo import deadline as D
from nettopo import utilization as U
from nettopo.deadline import DEADLINE_API, Deadline
from nettopo.serialize import dumps

LONG = (10080, 43200, 129600)
T0 = datetime(2026, 10, 4, 12, 0, 30, tzinfo=timezone.utc)
assert util_world.AT == "2026-10-04T12:00:30Z"
WARM = 12  # 켬 12주기(0 · 5 · … · 55분) = 한 바퀴 — 긴 칸 전부 값이 있다
LAST_ON = 5 * (WARM - 1)  # 55분
REENABLE = LAST_ON + 6 * 60  # 6시간 쉼 뒤 다시 켠 첫 주기
OFF = (
    LAST_ON + 5,
    LAST_ON + 3 * 60,
    REENABLE - 5,
)  # 쉼 동안의 사용량 끈 주기(모니터링은 켬)
TOTAL = 84
SLICE = math.ceil(TOTAL / 12)  # 7
DEADLINE_ROW = {"code": "timeout", "api": DEADLINE_API, "message": None}


def at(minutes: float) -> str:
    return (T0 + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def cycle(
    work: Path,
    minutes: float,
    *,
    previous: Path | None = None,
    kept: Path | None = None,
    utilization: bool = True,
    extra: tuple[str, ...] = (),
    name: str | None = None,
) -> Path:
    """가짜 세계의 관측 한 주기(CLI 끝까지) — 산출물 경로. `kept` = `--utilization-previous`(상태 함수가 넘기는 사본)."""
    args = list(extra)
    if kept is not None:
        args += ["--utilization-previous", str(kept)]
    rc, out = util_world.observe(
        work,
        at(minutes),
        previous=previous,
        extra=tuple(args),
        utilization=utilization,
        name=name,
    )
    assert rc == 0
    return out


def load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def long_windows(doc: dict[str, Any]) -> dict[tuple[str, str, int], dict[str, Any]]:
    return {
        (i["target_id"], m["measure"], w["minutes"]): w
        for i in doc.get("utilization") or []
        for m in i["measures"]
        for w in m.get("windows") or []
        if w["minutes"] in LONG
    }


def pending(doc: dict[str, Any]) -> int:
    return sum(1 for w in long_windows(doc).values() if w.get("pending"))


def contract(doc: dict[str, Any], work: Path) -> list[str]:
    """관측 계약(스키마 + `schema/tests` 사용량 오라클) — 이어받은 문서도 계약 안이다(이월 나이 ≤ 24시간 · 값 없는 갈래 · 이전 값 표지 …)."""
    topology = load(work / "topology.json")
    return [
        *ORACLE.errors(doc),
        *ORACLE.utilization_order_problems(doc),
        *ORACLE.dangling_utilization(doc, topology),
        *ORACLE.utilization_table_problems(doc, topology),
        *ORACLE.utilization_window_problems(doc),
        *ORACLE.utilization_window_set_problems(doc),
        *ORACLE.utilization_plan_problems(doc),
        *ORACLE.utilization_refresh_problems(doc),
        *ORACLE.utilization_reason_problems(doc),
        *ORACLE.utilization_quota_problems(doc),
    ]


@pytest.fixture(scope="module")
def warm(tmp_path_factory: pytest.TempPathFactory) -> list[Path]:
    """켬 12주기(한 바퀴) — 마지막 문서는 긴 칸 84 전부 값이 있다(「계산 중」 0)."""
    work = tmp_path_factory.mktemp("warm")
    docs: list[Path] = []
    previous: Path | None = None
    for k in range(WARM):
        previous = cycle(work, 5 * k, previous=previous)
        docs.append(previous)
    last = load(docs[-1])
    assert len(long_windows(last)) == TOTAL and pending(last) == 0, (
        "전제: 한 바퀴 뒤 긴 칸 전부 값"
    )
    return docs


def _break_with_monitoring_on(work: Path, last_on: Path) -> Path:
    """(모니터링 켬 · 사용량 끔) 주기 셋 — 마지막 끈 문서(그 주기의 `state-latest.json`)."""
    previous = last_on
    for minutes in OFF:
        previous = cycle(work, minutes, previous=previous, utilization=False)
        doc = load(previous)
        assert "utilization" not in doc and "utilization" not in doc["layers"], (
            "전제: 끈 주기의 문서에는 사용량이 없다"
        )
    return previous


# ─────────────────────────────────────────────── 결함 재현과 고침


def test_a_break_with_monitoring_on_carries_every_long_cell_with_the_kept_document(
    warm: list[Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """D13 — 켬 12주기 → (모니터링 켬 · 사용량 끔) 6시간 3주기 → 켬.

    - 사본 없이(고치기 전 길) = 다시 켠 첫 주기 `pending` 77 = 처음 켬과 같다(84 − ⌈84 ÷ 12⌉) — 결함이 그대로 재현된다.
    - 사본을 주면 = `pending` 0 · 조각 7칸만 새로 계산 · 나머지 긴 칸 = 사본의 줄 **그대로**(`computed_at` 그대로 — 나이가 보인다).
    - 로그 한 줄이 이월 재료를 말한다(「왜 계산 중인가」를 가른다).
    """
    last = warm[-1]
    off = _break_with_monitoring_on(tmp_path, last)
    without = load(cycle(tmp_path, REENABLE, previous=off, name="without.json"))
    assert len(long_windows(without)) == TOTAL
    assert pending(without) == TOTAL - SLICE == 77, (
        "전제: 고치기 전 결함(처음 켬과 같다)"
    )
    capsys.readouterr()
    carried = load(cycle(tmp_path, REENABLE, previous=off, kept=last, name="with.json"))
    out = capsys.readouterr().out
    assert pending(carried) == 0
    now = at(REENABLE)
    rows = long_windows(carried)
    fresh = {k for k, w in rows.items() if w.get("computed_at") == now}
    assert len(fresh) == SLICE
    before = long_windows(load(last))
    for key, w in rows.items():
        if key not in fresh:
            assert w == before[key], f"이월 = 사본의 줄 그대로 {key}"
    assert contract(carried, tmp_path) == []
    assert (
        f"사용량 이월 재료 — 사용량을 실은 마지막 문서(사본 · 관측 {at(LAST_ON)})"
        in out
    )


def test_the_carried_usage_equals_a_break_with_monitoring_off(
    warm: list[Path], tmp_path: Path
) -> None:
    """D13 오라클 — 「사용량만 끈 쉼 + 사본」의 사용량 몫이 「모니터링까지 끈 쉼」(아무것도 게시하지 않아 직전 문서 = 그 사용량 문서 · 고치기 전에도
    이어받던 길)과 **바이트가 같다**(같은 마지막 사용량 문서 · 같은 관측 시각). 같은 쉼이 끄는 방법에 따라 갈리지 않는다."""
    last = warm[-1]
    off = _break_with_monitoring_on(tmp_path, last)
    carried = load(cycle(tmp_path, REENABLE, previous=off, kept=last, name="c.json"))
    paused = load(cycle(tmp_path, REENABLE, previous=last, name="p.json"))
    assert pending(paused) == 0, "전제: 모니터링까지 끈 쉼은 고치기 전에도 이어받았다"
    for key in ("utilization", "utilization_plan"):
        assert dumps({key: carried[key]}) == dumps({key: paused[key]}), key


def test_a_break_longer_than_a_day_falls_back_to_pending_even_with_the_kept_document(
    warm: list[Path], tmp_path: Path
) -> None:
    """24시간 최대 나이(D9 · 계획 §19-2 · R13)는 사본에도 그대로다 — 25시간 쉼 = 조각 밖 긴 칸 전부 「계산 중」(값 · 시각 · 단위 없음 · 처음 켬과 같은 77) ·
    가장 오래된 칸이 23시간 55분인 쉼 = 다 이어받는다(0)."""
    last = warm[-1]
    off = cycle(tmp_path, LAST_ON + 5, previous=last, utilization=False)
    late = LAST_ON + 25 * 60
    stale = load(cycle(tmp_path, late, previous=off, kept=last, name="stale.json"))
    assert pending(stale) == TOTAL - SLICE
    for key, w in long_windows(stale).items():
        if w.get("computed_at") != at(late):
            assert w == {"minutes": key[2], "pending": True}, key
    inside = LAST_ON + 23 * 60  # 가장 오래된 칸(0분에 계산) = 23시간 55분
    fresh = load(cycle(tmp_path, inside, previous=off, kept=last, name="inside.json"))
    assert pending(fresh) == 0
    assert contract(stale, tmp_path) == [] and contract(fresh, tmp_path) == []


# ─────────────────────────────────────────────── 고르는 규칙(`carry_source`)


def test_an_older_kept_document_never_hides_a_newer_previous_one(
    warm: list[Path], tmp_path: Path
) -> None:
    """평소 켬 → 켬(직전 문서도 사용량을 실었다)에 오래된 사본을 같이 줘도 **바이트가 같다** — 관측이 더 늦은 문서가 재료다.
    거꾸로 사본이 더 늦으면(직전 문서 = 오래된 사용량 문서) 사본이 재료다 — 사용량 몫이 「직전 문서 = 사본」인 실행과 같다."""
    older, newest = warm[5], warm[-1]
    alone = cycle(tmp_path, LAST_ON + 5, previous=newest, name="alone.json")
    both = cycle(tmp_path, LAST_ON + 5, previous=newest, kept=older, name="both.json")
    assert both.read_bytes() == alone.read_bytes()
    flipped = load(
        cycle(tmp_path, LAST_ON + 5, previous=older, kept=newest, name="flip.json")
    )
    direct = load(alone)
    for key in ("utilization", "utilization_plan"):
        assert dumps({key: flipped[key]}) == dumps({key: direct[key]}), key


def _doc(
    observed_at: str | None,
    *,
    util: bool = True,
    tag: str = "",
    failed: bool = False,
    level: str = "normal",
) -> dict[str, Any]:
    run = {} if observed_at is None else {"observed_at": observed_at}
    doc: dict[str, Any] = {
        "run": run,
        "layers": {"utilization": True} if util else {"metric": False},
        "tag": tag,
    }
    if util:
        doc["utilization_plan"] = {"level": "failed" if failed else level}
    return doc


@pytest.mark.parametrize(
    ("previous", "kept", "want"),
    [
        (
            _doc(at(60), util=False),
            _doc(at(55)),
            "kept",
        ),  # 끈 문서가 더 늦어도 재료가 아니다
        (_doc(at(60)), _doc(at(55)), "previous"),  # 더 늦은 사용량 문서
        (_doc(at(55)), _doc(at(60)), "kept"),
        (_doc(at(60), tag="p"), _doc(at(60), tag="k"), "previous"),  # 같으면 직전 문서
        (_doc(None), _doc(at(55)), "kept"),  # 시각을 못 읽으면 가장 이르게
        (
            _doc(at(60), util=False),
            _doc(at(55), util=False),
            None,
        ),  # 둘 다 없으면 처음 켬
        (None, None, None),
        (_doc(at(60)), None, "previous"),
        # D13-2 — 결함 문서는 좋은 문서가 있으면 고르지 않는다(더 늦어도) · 좋은 문서가 없을 때만 쓴다(한도 읽은 시각은 싣는다)
        (_doc(at(60), failed=True), _doc(at(55)), "kept"),
        (_doc(at(60)), _doc(at(65), failed=True), "previous"),
        (_doc(at(60), failed=True), None, "previous"),
        (None, _doc(at(60), failed=True), "kept"),
        (_doc(at(55), failed=True), _doc(at(60), failed=True), "kept"),
        (_doc(at(60), failed=True), _doc(at(65), util=False), "previous"),
        # 「규모 초과」 단계도 좋은 문서다(긴 칸을 싣는다) — 결함은 `failed` 하나뿐
        (_doc(at(60), level="over_budget"), _doc(at(55)), "previous"),
    ],
)
def test_the_carry_source_is_the_newest_document_with_usage(
    previous: dict[str, Any] | None, kept: dict[str, Any] | None, want: str | None
) -> None:
    got = U.carry_source(previous, kept)
    assert got is {"previous": previous, "kept": kept, None: None}[want]


def test_history_keeps_comparing_with_the_previous_document_only(
    warm: list[Path], tmp_path: Path
) -> None:
    """🔴 사본은 사용량 단계에만 간다 — 이력(`history` · `changes`)과 모니터링 몫은 사본을 주든 말든 같다(이력 입력 = `--previous` 하나 · ADR 0004 D4).
    사본 = **다른 기준선**의 사용량 문서(따로 시작한 한 주기)라 이력이 사본을 보면 기준선이 갈린다."""
    off = cycle(tmp_path, LAST_ON + 5, previous=warm[-1], utilization=False)
    other = tmp_path / "other"
    stray = cycle(
        other, LAST_ON - 25
    )  # 직전 문서 없이 시작한 사용량 문서 — 기준선 = 30분
    assert load(stray)["history"]["baseline_at"] != load(off)["history"]["baseline_at"]
    plain = load(cycle(tmp_path, LAST_ON + 10, previous=off, name="plain.json"))
    kept = load(
        cycle(tmp_path, LAST_ON + 10, previous=off, kept=stray, name="kept.json")
    )
    for key in ("history", "changes", "observations", "coverage", "run", "layers"):
        assert dumps({key: kept[key]}) == dumps({key: plain[key]}), key
    assert dumps({"u": kept["utilization"]}) != dumps({"u": plain["utilization"]}), (
        "전제: 사본이 사용량 몫을 실제로 바꿨다"
    )


# ─────────────────────────────────────────────── 못 읽음 · 안 켬 · 메모리


@pytest.mark.parametrize(
    ("content", "said"),
    [
        (None, "사용량 이어받기 문서가 없다"),
        (b"{not json", "사용량 이어받기 문서가 JSON 이 아니다"),
        (b"[]", "사용량 이어받기 문서의 최상위가 객체가 아니다"),
    ],
)
def test_an_unreadable_kept_document_warns_and_changes_nothing(
    warm: list[Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    content: bytes | None,
    said: str,
) -> None:
    """사본을 못 읽어도 관측은 그대로다(rc 0 · 바이트 = 사본 없는 실행) — 대신 **경고**로 말한다(말없이 처음부터 차면 사람은 이유를 모른다)."""
    off = cycle(tmp_path, LAST_ON + 5, previous=warm[-1], utilization=False)
    kept = tmp_path / "kept.json"
    if content is not None:
        kept.write_bytes(content)
    base = cycle(tmp_path, LAST_ON + 10, previous=off, name="base.json").read_bytes()
    capsys.readouterr()
    got = cycle(tmp_path, LAST_ON + 10, previous=off, kept=kept, name="got.json")
    err = capsys.readouterr().err
    assert got.read_bytes() == base
    assert f"⚠ 사용량 {said}" in err


def test_the_kept_document_is_reduced_to_its_usage_part(warm: list[Path]) -> None:
    """사본은 읽자마자 사용량 몫만 남긴다(관측 시각 · 층 · 사용량 · 사용량 단계) — 다시 켠 주기에 직전 문서(이력)와 사본 한 장을 통째로 둘 다 쥐지 않는다."""
    part, warning = cli._load_utilization_previous(warm[-1])
    full = load(warm[-1])
    assert warning is None and part is not None
    assert set(part) == {"run", "layers", "utilization", "utilization_plan"}
    assert part["run"] == {"observed_at": full["run"]["observed_at"]}
    assert (
        part["layers"] == full["layers"] and part["utilization"] == full["utilization"]
    )
    assert part["utilization_plan"] == full["utilization_plan"]
    assert len(json.dumps(part)) < len(json.dumps(full)), "전제: 버린 몫이 있다"


def test_a_kept_document_without_the_utilization_flag_only_warns(
    warm: list[Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--utilization` 없이 사본만 주면 쓰지 않는다 — 바이트 = 사본 없는 실행 · 말없이 넘기지 않고 경고(옆 `--metrics-profile` 경고와 같은 규율)."""
    base = cycle(
        tmp_path, LAST_ON + 5, previous=warm[-1], utilization=False, name="b.json"
    )
    capsys.readouterr()
    got = cycle(
        tmp_path,
        LAST_ON + 5,
        previous=warm[-1],
        kept=warm[-1],
        utilization=False,
        name="g.json",
    )
    assert got.read_bytes() == base.read_bytes()
    assert (
        "--utilization-previous 를 줬지만 --utilization 이 없다"
        in capsys.readouterr().err
    )


# ─────────────────────────────────────────────── 여러 창 · R-03 — 껐다 켜기가 되풀이


def test_toggling_usage_on_and_off_keeps_the_round_going(tmp_path: Path) -> None:
    """여러 창이 사용량을 껐다 켰다 해도(R-03) 긴 칸은 처음부터가 아니라 **이어서** 돈다 — 켠 주기마다 「계산 중」이 조각(7)만큼 준다(77 · 70 · … · 0) ·
    켠 주기 12번이면 한 바퀴가 끝난다(긴 칸 84 전부 한 번 이상). 사본 없이(고치기 전) = 켤 때마다 77 로 되돌아간다."""

    def toggle(
        work: Path, with_kept: bool
    ) -> tuple[list[int], set[tuple[str, str, int]]]:
        previous: Path | None = None
        kept: Path | None = None
        counts: list[int] = []
        seen: set[tuple[str, str, int]] = set()
        minutes = 0
        for k in range(12):
            on = cycle(
                work,
                minutes,
                previous=previous,
                kept=kept if with_kept else None,
                name=f"on{k}.json",
            )
            doc = load(on)
            counts.append(pending(doc))
            seen |= {
                key
                for key, w in long_windows(doc).items()
                if w.get("computed_at") == at(minutes)
            }
            kept = on  # 상태 함수가 다음 켬 → 끔 주기에 남기는 문서 = 이 문서
            minutes += 5
            previous = cycle(
                work, minutes, previous=on, utilization=False, name=f"off{k}.json"
            )
            minutes += 5
        return counts, seen

    counts, seen = toggle(tmp_path / "with", True)
    assert counts == [TOTAL - SLICE * (k + 1) for k in range(12)]
    assert len(seen) == TOTAL
    restart, _ = toggle(tmp_path / "without", False)
    assert restart == [TOTAL - SLICE] * 12, "전제: 고치기 전에는 켤 때마다 처음부터"


# ─────────────────────────────────────────────── 시간 안전망(PR-4)


@pytest.fixture
def ticking(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """가짜 시계 + 단위 필요 시간 1 초(`test_deadline.py` 와 같은 꼴) — 단위를 묻는 순서(단계, 번호)를 적는다(끊긴 자리의 좌표)."""
    monkeypatch.setattr(D, "CLOCK", util_world.Tick())
    monkeypatch.setattr(D, "NEEDS", util_world.UNIT_NEEDS)
    asked: list[tuple[str, int]] = []
    real = Deadline.step

    def step(self: Deadline, phase: str, unit: int, need_s: float) -> bool:
        asked.append((phase, unit))
        return real(self, phase, unit, need_s)

    monkeypatch.setattr(Deadline, "step", step)
    return asked


def _cut_first_long_unit(
    work: Path,
    ticking: list[tuple[str, int]],
    *,
    previous: Path,
    kept: Path | None,
    name: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """다시 켠 첫 주기를 긴 칸 조각의 첫 단위에서 끊는다 — 끊지 않은 실행으로 단위 순서를 먼저 잰다(사본이 있으면 한도 차례가 달라 순서가 다르다)."""
    stats = work / f"{name}.uncut.stats.json"
    cycle(
        work,
        REENABLE,
        previous=previous,
        kept=kept,
        extra=("--deadline-seconds", "1000000", "--stats-out", str(stats)),
        name=f"{name}.uncut.json",
    )
    asked = list(ticking)
    ticking.clear()
    k = next(i for i, (phase, _u) in enumerate(asked) if phase == "util_long")
    stats = work / f"{name}.stats.json"
    doc = load(
        cycle(
            work,
            REENABLE,
            previous=previous,
            kept=kept,
            extra=("--deadline-seconds", str(k + 1), "--stats-out", str(stats)),
            name=f"{name}.json",
        )
    )
    got = json.loads(stats.read_text(encoding="utf-8"))
    assert got["cut"] == {"phase": asked[k][0], "unit": asked[k][1]}
    ticking.clear()
    return doc, got


def test_a_cut_on_the_first_cycle_back_keeps_the_old_values_and_says_so(
    warm: list[Path], tmp_path: Path, ticking: list[tuple[str, int]]
) -> None:
    """다시 켠 첫 주기가 긴 칸 조각 첫 단위에서 끊기면(시간 안전망) 이번 조각 칸 = 사본의 값 + 「이전 값 · 다시 계산 못 함」(마감 이유) — 「시간 부족」
    (값 없음)도 「계산 중」도 아니다 · `pending` 0. 사본이 없으면(고치기 전) 그 칸은 「시간 부족」이고 나머지는 「계산 중」 77 이다."""
    last = warm[-1]
    off = _break_with_monitoring_on(tmp_path, last)
    doc, stats = _cut_first_long_unit(
        tmp_path, ticking, previous=off, kept=last, name="kept"
    )
    now = at(REENABLE)
    before = long_windows(load(last))
    marked = 0
    for key, w in long_windows(doc).items():
        assert "pending" not in w and "unread" not in w, key
        assert w.get("computed_at") != now, f"끊긴 뒤 계산된 긴 칸이 있다 {key}"
        if "refresh_unread" in w:
            assert w["refresh_unread"] == DEADLINE_ROW, key
            assert {k: v for k, v in w.items() if k != "refresh_unread"} == before[key]
            marked += 1
        else:
            assert w == before[key], key
    assert marked == SLICE and stats["pending"] == 0
    assert contract(doc, tmp_path) == []
    bare, bare_stats = _cut_first_long_unit(
        tmp_path, ticking, previous=off, kept=None, name="bare"
    )
    short = [w for w in long_windows(bare).values() if w.get("unread") == DEADLINE_ROW]
    assert len(short) == SLICE and bare_stats["pending"] == TOTAL - SLICE, (
        "전제: 사본이 없으면 끊긴 조각 칸은 「시간 부족」(이월 값이 없다)"
    )


# ─────────────────────────────────────────────── D13-2 사용량 단계 결함 주기


def _failed_cycle(
    monkeypatch: pytest.MonkeyPatch,
    work: Path,
    minutes: float,
    *,
    previous: Path,
    kept: Path | None = None,
    name: str,
) -> Path:
    """사용량 조립에 결함이 난 한 주기(가짜 예외 — `test_deadline.py` E19 와 같은 꼴) — 문서는 `level = failed` · rate 측정 긴 창 없음."""
    with monkeypatch.context() as patch:

        def broken(*_a: Any, **_k: Any) -> Any:
            raise KeyError("가짜 결함")

        patch.setattr(U, "_assemble", broken)
        out = cycle(work, minutes, previous=previous, kept=kept, name=name)
    doc = load(out)
    assert doc["utilization_plan"]["level"] == "failed"
    assert not long_windows(doc), "전제: 결함 문서는 rate 측정의 긴 창을 싣지 않는다"
    return out


def test_a_failed_usage_cycle_no_longer_restarts_the_long_cells(
    warm: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D13-2 — 좋은 12주기 → 결함 1주기 → 좋은 주기: 사본(마지막 좋은 문서)을 주면 결함 문서가 더 늦어도 사본에서 이어받는다(`pending` 0 · 줄 그대로) ·
    사본 없이(고치기 전과 같은 입력) = 결함 문서에 긴 창이 없어 77 — 처리기가 결함 주기에 남기는 사본이 이 차이다."""
    last = warm[-1]
    failed = _failed_cycle(
        monkeypatch, tmp_path, LAST_ON + 5, previous=last, name="failed.json"
    )
    bare = load(cycle(tmp_path, LAST_ON + 10, previous=failed, name="bare.json"))
    assert pending(bare) == TOTAL - SLICE, "전제: 결함 다음 주기는 처음부터였다"
    back = load(
        cycle(tmp_path, LAST_ON + 10, previous=failed, kept=last, name="back.json")
    )
    assert pending(back) == 0
    now = at(LAST_ON + 10)
    before = long_windows(load(last))
    rows = long_windows(back)
    assert sum(1 for w in rows.values() if w.get("computed_at") == now) == SLICE
    for key, w in rows.items():
        if w.get("computed_at") != now:
            assert w == before[key], key
    assert contract(back, tmp_path) == []


def test_a_failure_longer_than_a_day_falls_back_to_pending(
    warm: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """결함이 하루 넘게 이어진 뒤 되살아나면 사본(마지막 좋은 문서)이 24시간을 넘어 「계산 중」(처음 켬과 같은 77 · D9 의 최대 나이 그대로)."""
    last = warm[-1]
    late = LAST_ON + 25 * 60
    failed = _failed_cycle(
        monkeypatch, tmp_path, late, previous=last, kept=last, name="failed.json"
    )
    back = load(cycle(tmp_path, late + 5, previous=failed, kept=last, name="b.json"))
    assert pending(back) == TOTAL - SLICE
    assert contract(back, tmp_path) == []


def test_without_a_good_document_the_failed_one_still_carries_the_quota_read_times(
    warm: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """좋은 문서가 없으면 결함 문서를 쓴다 — 결함 문서도 개수 측정의 한도 읽은 시각은 싣는다(오늘 동작 그대로): 다음 주기의 한도 읽은 시각 =
    결함 문서의 것(다시 다 읽지 않는다). 재료를 `None` 으로 두면 한도 키가 전부 「읽은 적 없음」이 되어 그 주기에 다시 읽힌다."""
    failed_path = _failed_cycle(
        monkeypatch, tmp_path, LAST_ON + 5, previous=warm[-1], name="failed.json"
    )
    failed = load(failed_path)
    back = load(cycle(tmp_path, LAST_ON + 10, previous=failed_path, name="b.json"))

    def read_at(doc: dict[str, Any]) -> dict[tuple[str, str], str]:
        return {
            (i["target_id"], m["measure"]): m["limit_read_at"]
            for i in doc["utilization"]
            for m in i["measures"]
            if m.get("limit_read_at")
        }

    want = read_at(failed)
    assert want and all(t < at(LAST_ON + 5) for t in want.values()), (
        "전제: 결함 문서가 좋은 문서의 한도 읽은 시각을 실었다"
    )
    assert read_at(back) == want


def test_a_failed_kept_document_is_still_seen_as_failed(
    warm: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """사본의 사용량 몫에도 단계가 남는다 — 결함 문서를 사본으로 받아도 결함으로 알아보고, 더 늦어도 좋은 직전 문서를 가리지 않는다."""
    failed_path = _failed_cycle(
        monkeypatch, tmp_path, LAST_ON + 5, previous=warm[-1], name="failed.json"
    )
    part, warning = cli._load_utilization_previous(failed_path)
    assert warning is None and part is not None and U.usage_failed(part)
    good = load(warm[-1])
    assert U.carry_source(good, part) is good
