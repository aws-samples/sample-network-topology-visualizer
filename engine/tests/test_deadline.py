"""시간 안전망(ADR 0011 D12 · ADR 0006 O14 ②′ · 계획 `docs/plans/utilization-budget-plan.md` §6.3 · §6.4 · §11.2 · §12) — PR-4.

번호 = 계획 §11.2 표: E8(끊기면 뒤가 빠지고 모니터링은 그대로) · E9(같은 입력 + 같은 끊긴 자리 = 같은 바이트 · 끊긴 단위 = 순서의 접미사) ·
E12(시계를 읽는 곳 = `collect.utc_now` · `deadline.py` 둘뿐) · E14(끊겨도 rc 0) · E19(사용량 결함이 모니터링을 멈추지 않는다) ·
E22(걸쇠) · E23(백스톱은 단계마다 받는다 · ENI 주인 찾기도 단위) · E20 · E21 의 마감 갈래(이전 값 표지 · 끊긴 한도 키) · H11 의 엔진 쪽
(마감을 받은 실행만 전용 클라이언트 설정). 각 검사는 **틀린 규칙과 값이 갈리는** 입력을 쓴다 — 그 규칙을 깨는 브레이크가
`engine/prove-breaks.sh` 에 있다(실패할 수 없는 어서션은 미측정이다).

가짜 시계 = `util_world.Tick`(읽을 때마다 1 초) · 단위 필요 시간 = 전부 1 초 · 엔진 예비 0 → 마감 D 초 = 다 끝낸 단위 k = D − 1(계획 §12 「같은 k
를 만드는 법」). 네트워크 0 · 계정 = 마스킹된 예시 계열(`111122223333`).
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import test_flowlogs as FL
import test_lb_targets as LBT
import test_w3_flowlogs as W3
import util_world
from fakes import (
    ACCOUNT,
    REGION,
    FakeAws,
    FakeServiceQuotas,
    factory,
    factory_by_service,
)
from test_utilization_budget import (
    ORACLE,
    T0,
    as_previous,
    contract_problems,
    measures,
    stamp,
    windows,
)
from util_golden import CallLog, _defaults, synthetic_factory

from nettopo import cli
from nettopo import deadline as D
from nettopo import flowlogs
from nettopo import utilization as U
from nettopo.awsguard import ReadOnlyViolation, default_config, state_function_config
from nettopo.collect import collect
from nettopo.deadline import (
    DEADLINE_API,
    DEADLINE_REASON,
    Deadline,
    DeadlineReached,
)
from nettopo.flowlogs import read_flow_logs
from nettopo.metrics import read_metrics
from nettopo.model import Scope
from nettopo.observe import OBSERVED_RESOURCE_TYPES, _merge_flow_log_sources
from nettopo.serialize import dumps
from nettopo.sources import detect_sources
from nettopo.utilization import compute_utilization

ROOT = Path(__file__).resolve().parents[2]
DEADLINE_ROW = {"code": "timeout", "api": DEADLINE_API, "message": None}
AT = util_world.AT
SHORT = (15, 60, 1440)
LONG = (10080, 43200, 129600)


@pytest.fixture
def ticking(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """가짜 시계 + 단위 필요 시간 1 초 — 그리고 단위를 묻는 순서(단계, 번호)를 적는다(끊지 않은 실행의 단위 목록 = 끊긴 자리의 좌표)."""
    monkeypatch.setattr(D, "CLOCK", util_world.Tick())
    monkeypatch.setattr(D, "NEEDS", util_world.UNIT_NEEDS)
    asked: list[tuple[str, int]] = []
    real = Deadline.step

    def step(self: Deadline, phase: str, unit: int, need_s: float) -> bool:
        asked.append((phase, unit))
        return real(self, phase, unit, need_s)

    monkeypatch.setattr(Deadline, "step", step)
    return asked


def observe(
    tmp: Path,
    name: str,
    *,
    deadline: float | None = None,
    utilization: bool = True,
    previous: Path | None = None,
    at: str = AT,
) -> tuple[int, dict[str, Any], dict[str, Any]]:
    """가짜 세계(2층 켬)의 관측 한 주기 → (rc, 문서, 통계). `deadline` = `--deadline-seconds`(없으면 마감 없음)."""
    stats = tmp / f"{name}.stats.json"
    extra = ["--metrics", "--stats-out", str(stats)]
    if deadline is not None:
        extra += ["--deadline-seconds", str(deadline)]
    rc, out = util_world.observe(
        tmp,
        at,
        previous=previous,
        extra=tuple(extra),
        utilization=utilization,
        name=f"{name}.json",
    )
    doc = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    got = json.loads(stats.read_text(encoding="utf-8")) if stats.exists() else {}
    return rc, doc, got


def monitoring(doc: dict[str, Any]) -> str:
    """사용량과 무관한 몫(관측 행 · coverage) — 바이트로 견준다."""
    return dumps({"observations": doc["observations"], "coverage": doc["coverage"]})


# ─────────────────────────────────────────────── E22 걸쇠


def test_the_latch_stops_every_later_unit_even_a_small_one() -> None:
    """E22 — 큰 단위가 모자란 뒤에 작은 단위가 남은 시간에 들어가도 **하지 않는다**(고르면 「끊긴 것 = 순서의 뒤쪽」이 깨진다)."""
    deadline = Deadline(30.0, reserve_s=0.0, clock=lambda: 0.0)
    assert deadline.step("collect", 0, 20.0)
    assert not deadline.step("collect", 1, 40.0), "전제: 큰 단위는 모자라다"
    assert not deadline.allows(1.0), (
        "작은 단위가 남은 시간(30 초)에 들어가도 걸쇠가 막는다"
    )
    assert not deadline.step("metrics", 0, 1.0)
    assert deadline.cut_at == ("collect", 1), "끊긴 자리는 처음 한 번만 적는다"
    assert deadline.stopped


def test_a_backstop_cut_latches_too() -> None:
    """백스톱이 단위 안에서 울린 자리(`cut`)도 걸쇠를 건다 — 그 뒤 단위는 시간이 남아도 하지 않는다."""
    deadline = Deadline(1000.0, reserve_s=0.0, clock=lambda: 0.0)
    deadline.cut("metrics", 3)
    assert not deadline.step("sources", 0, 0.0)
    assert deadline.cut_at == ("metrics", 3)


def test_the_engine_reserve_grows_with_the_structure_and_never_shrinks() -> None:
    """엔진 예비 = max(10 초, 노드 × 0.5 ms)(계획 §3.5) — 구조에서 센 노드 수로 키운다 · 줄이지 않는다."""
    assert D.NEEDS.reserve_s(100) == 10.0
    assert D.NEEDS.reserve_s(100_000) == pytest.approx(50.0)
    deadline = Deadline(200.0, clock=lambda: 0.0)
    deadline.widen_reserve(D.NEEDS.reserve_s(100_000))
    assert deadline.left() == pytest.approx(150.0)
    deadline.widen_reserve(1.0)
    assert deadline.left() == pytest.approx(150.0)


# ─────────────────────────────────────────────── E12 시계를 읽는 곳


_CLOCK_FUNCS = {
    "time",
    "time_ns",
    "monotonic",
    "monotonic_ns",
    "perf_counter",
    "perf_counter_ns",
    "process_time",
    "process_time_ns",
    "thread_time",
    "thread_time_ns",
}
_ARGLESS = {"localtime", "gmtime", "ctime"}
_DATETIME_FUNCS = {"now", "utcnow", "today"}


def _clock_reads(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "time":
            for alias in node.names:
                if alias.name in _CLOCK_FUNCS | _ARGLESS:
                    found.append((node.lineno, f"from time import {alias.name}"))
        if not isinstance(node, ast.Attribute) or not isinstance(node.value, ast.Name):
            continue
        base, attr = node.value.id, node.attr
        if base == "time" and attr in _CLOCK_FUNCS:
            found.append((node.lineno, f"time.{attr}"))
        if base in ("datetime", "date") and attr in _DATETIME_FUNCS:
            found.append((node.lineno, f"{base}.{attr}"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "time"
            and node.func.attr in _ARGLESS
            and not node.args
        ):
            found.append((node.lineno, f"time.{node.func.attr}()"))
    return found


def test_the_clock_is_read_only_by_the_observation_time_and_the_deadline() -> None:
    """E12 — 엔진에서 시계를 읽는 곳은 `collect.utc_now`(관측 시각)와 `deadline.py`(끊긴 자리) 둘뿐이다(불변식 ② 의 두 예외).

    🔁 (독립 검토) 호출만이 아니라 **이름 참조**도 센다 — `f = time.monotonic` 처럼 값으로 넘기면 호출 자리가 다른 파일로 숨는다."""
    src = ROOT / "engine" / "src" / "nettopo"
    allowed = {
        "deadline.py": None,  # 이 파일 전부(마감 · 단계 시간)
    }
    bad: list[str] = []
    seen_utc_now = False
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(src).as_posix()
        reads = _clock_reads(path)
        if rel in allowed:
            continue
        if rel == "collect.py":
            tree = ast.parse(path.read_text(encoding="utf-8"))
            fn = next(
                n
                for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name == "utc_now"
            )
            span = range(fn.lineno, (fn.end_lineno or fn.lineno) + 1)
            inside = [r for r in reads if r[0] in span]
            seen_utc_now = bool(inside)
            reads = [r for r in reads if r[0] not in span]
        bad += [f"{rel}:{line} {what}" for line, what in reads]
    assert seen_utc_now, (
        "전제: 관측 시각(`collect.utc_now`)이 시계를 읽는 것을 이 검사가 본다"
    )
    assert bad == [], bad


# ─────────────────────────────────────────────── E8 · E14 사용량에서 끊김


def _uncut(
    tmp: Path, ticking: list[tuple[str, int]]
) -> tuple[dict[str, Any], list[tuple[str, int]]]:
    rc, doc, stats = observe(tmp, "uncut", deadline=1e6)
    assert rc == 0 and stats["cut"] is None
    asked = list(ticking)
    ticking.clear()
    return doc, asked


def test_a_cut_in_usage_keeps_monitoring_whole_and_says_time_short(
    tmp_path: Path, ticking: list[tuple[str, int]]
) -> None:
    """E8 · E14 — 사용량 단계 중간에서 끊으면 rc 0 · 문서는 계약 안 · 짧은 창 = 「시간 부족」 · 이번 조각 긴 칸 = 「시간 부족」(🔴 「계산 중」이
    아니다) · 조각 밖 긴 칸 = 끊기지 않은 실행과 같다 · 차례였던 한도 키 = 기본 한도 + 마감 이유 · 관측 행·coverage = 사용량 끈 실행과 바이트 같다."""
    full, asked = _uncut(tmp_path, ticking)
    first_util = next(
        i for i, (phase, _u) in enumerate(asked) if phase.startswith("util_")
    )
    first_quota = next(
        i for i, (phase, _u) in enumerate(asked) if phase == "util_quota"
    )
    assert first_quota - first_util >= 2, (
        "전제: 짧은 묶음 단위가 둘 이상이다(가운데서 끊는다)"
    )
    k = first_util + 1  # 짧은 묶음 첫 단위만 하고 끊는다
    rc, cut, stats = observe(tmp_path, "cut", deadline=k + 1)
    assert rc == 0
    assert stats["cut"] == {"phase": asked[k][0], "unit": asked[k][1]}
    assert ORACLE.errors(cut) == [], ORACLE.errors(cut)[:3]
    rc_off, off, _ = observe(tmp_path, "off", deadline=k + 1, utilization=False)
    assert rc_off == 0
    assert monitoring(cut) == monitoring(off), (
        "사용량의 끊김이 모니터링을 바꿨다(사용량은 맨 뒤 단계다)"
    )
    assert monitoring(cut) == monitoring(full)

    plan = U.plan_cycle(
        U.plan_rates(json.loads((tmp_path / "topology.json").read_text())),
        U.plan_counts(json.loads((tmp_path / "topology.json").read_text()), None),
        None,
        AT,
        monitor_s=U.monitor_estimate(
            json.loads((tmp_path / "topology.json").read_text()), metric=True
        ),
    )
    done = k - first_util
    finished_short = {
        m for unit in plan.units[:done] if unit.phase == "short" for m in unit.done
    }
    whole = {
        (i["target_id"], m["measure"]): m
        for i in full["utilization"]
        for m in i["measures"]
    }
    got = {
        (i["target_id"], m["measure"]): m
        for i in cut["utilization"]
        for m in i["measures"]
    }
    slice_cells = {
        (key, w["minutes"])
        for key, m in whole.items()
        for w in m.get("windows", [])
        if w["minutes"] in LONG and w.get("computed_at") == full["run"]["observed_at"]
    }
    assert slice_cells, "전제: 끊기지 않은 실행이 이번 조각의 긴 칸을 계산했다"
    short_cut = pending_in_slice = 0
    for key, m in got.items():
        if m["kind"] == "count":
            continue
        rows = {w["minutes"]: w for w in m["windows"]}
        for minutes in SHORT:
            if key in finished_short:
                assert (
                    rows[minutes]
                    == {w["minutes"]: w for w in whole[key]["windows"]}[minutes]
                )
            else:
                assert rows[minutes] == {"minutes": minutes, "unread": DEADLINE_ROW}
                short_cut += 1
        for minutes in LONG:
            if (key, minutes) in slice_cells:
                assert rows[minutes] == {"minutes": minutes, "unread": DEADLINE_ROW}, (
                    "이번 조각인데 끊긴 칸(이월 없음) = 「시간 부족」"
                )
                pending_in_slice += "pending" in rows[minutes]
            else:
                assert (
                    rows[minutes]
                    == {w["minutes"]: w for w in whole[key]["windows"]}[minutes]
                ), "조각 밖 긴 칸은 끊김과 무관하다"
    assert short_cut > 0 and pending_in_slice == 0
    quota_cut = [
        m
        for m in got.values()
        if m.get("quota_code")
        and (m.get("limit_reason") or {}).get("api") == DEADLINE_API
    ]
    assert quota_cut and all(
        m["limit_source"] == "default_quota"
        and "limit_read_at" not in m
        and not m.get("limit_pending")
        for m in quota_cut
    ), (
        "차례였는데 끊긴 한도 키(이월 없음) = 기본 한도 + 마감 이유(「확인 중」이 아니다 · E21)"
    )
    assert stats["timed_out"] > 0 and stats["quota_cut"] > 0
    assert stats["units_done"] == done


def test_without_a_deadline_the_bytes_are_those_of_an_uncut_large_deadline(
    tmp_path: Path, ticking: list[tuple[str, int]]
) -> None:
    """E9 — 마감 없음(로컬 · 시험 · 구조 빌드) = 같은 버전에 끊기지 않는 큰 마감을 준 실행과 같은 바이트(②′)."""
    rc, none, stats = observe(tmp_path, "none")
    assert rc == 0 and stats["cut"] is None and stats["deadline_s"] is None
    full, _asked = _uncut(tmp_path, ticking)
    assert dumps(none) == dumps(full)


def test_each_cut_position_gives_its_own_bytes_and_cuts_a_suffix(
    tmp_path: Path, ticking: list[tuple[str, int]]
) -> None:
    """E9 · 결정론 ③ — 끊긴 자리 k = 0…n 마다 두 번 = 같은 바이트 · 끊긴 자리 = 그 순서의 k 번째 단위 · 끊긴 단위 = 순서의 접미사 ·
    1층(쌍 묶음 · ENI 찾기)·2층에서 끊는 k 포함 · 자리가 다르면 바이트가 다르다(끊김이 결과를 바꾼다 = 판별력)."""
    _full, asked = _uncut(tmp_path, ticking)
    n = len(asked)
    phases = [p for p, _u in asked]
    assert phases[0] == "collect" and "eni_lookup" in phases and "metrics" in phases
    first_util = min(i for i, p in enumerate(phases) if p.startswith("util_"))
    assert phases.index("metrics") < first_util
    topology = json.loads((tmp_path / "topology.json").read_text(encoding="utf-8"))
    plan = U.plan_cycle(
        U.plan_rates(topology),
        U.plan_counts(topology, None),
        None,
        AT,
        monitor_s=U.monitor_estimate(topology, metric=True),
    )
    rated = {(s.target_id, s.measure) for s in U.plan_rates(topology)}
    digests: dict[int, str] = {}
    for k in range(n + 1):
        ticking.clear()
        rc, first, stats = observe(tmp_path, f"k{k}a", deadline=k + 1)
        rc2, second, _ = observe(tmp_path, f"k{k}b", deadline=k + 1)
        assert rc == rc2 == 0
        assert dumps(first) == dumps(second), (
            f"k={k}: 같은 입력 + 같은 끊긴 자리인데 바이트가 다르다"
        )
        if k < n:
            assert stats["cut"] == {"phase": asked[k][0], "unit": asked[k][1]}, k
        else:
            assert stats["cut"] is None
        # 접미사 — 「시간 부족」인 측정 = 계획 순서에서 k 번째 단위부터 끝나는 측정(앞의 단위는 다 했다 · 뒤는 하나도 안 했다)
        done = max(0, k - first_util)
        finished = {
            m for unit in plan.units[:done] if unit.phase == "short" for m in unit.done
        }
        short_cut = {
            (i["target_id"], m["measure"])
            for i in first["utilization"]
            for m in i["measures"]
            if any(
                w.get("unread") == DEADLINE_ROW and w["minutes"] in SHORT
                for w in m.get("windows", [])
            )
        }
        assert short_cut == rated - finished, k
        # 긴 칸도 — 이번 주기에 계산된 칸 = k 번째 단위 앞에서 끝난 긴 칸 단위의 칸뿐(뒤의 아무 단위도 골라 하지 않았다)
        finished_long = {
            (m, unit.read.minutes)
            for unit in plan.units[:done]
            if unit.phase == "long" and unit.read is not None
            for m in unit.done
        }
        computed_long = {
            ((i["target_id"], m["measure"]), w["minutes"])
            for i in first["utilization"]
            for m in i["measures"]
            for w in m.get("windows", [])
            if w["minutes"] in LONG
            and w.get("computed_at") == first["run"]["observed_at"]
        }
        assert computed_long == finished_long, k
        assert ORACLE.errors(first) == [], (k, ORACLE.errors(first)[:2])
        digests[k] = dumps(first)
    # 같은 자리끼리만 같다 — 일이 없던 단위(묻는 ENI 가 없는 찾기)만 앞 자리와 같을 수 있다
    for k in range(1, n + 1):
        if digests[k] == digests[k - 1]:
            assert asked[k - 1][0] == "eni_lookup", (k, asked[k - 1])
    assert len(set(digests.values())) >= n + 1 - phases.count("eni_lookup")


def test_a_layer_one_cut_marks_the_remaining_pairs_and_their_metric_rows(
    tmp_path: Path, ticking: list[tuple[str, int]]
) -> None:
    """E8 의 1층 판 — 쌍 묶음에서 끊으면 남은 쌍의 (계정, 리전, 종류) describe = `error` + 마감 이유 · 그 쌍의 metric 칸도 같은 이유(「확인하지
    못한 영역」 · 🔴 `skipped` 가 아니다 — 부를 수 없었던 것이 아니라 시간이 없었다) · 사용량 짧은 창 = 「시간 부족」 · rc 0 · 계약 안."""
    rc, doc, stats = observe(tmp_path, "k0", deadline=1)
    assert rc == 0 and stats["cut"] == {"phase": "collect", "unit": 0}
    assert ORACLE.errors(doc) == [], ORACLE.errors(doc)[:3]
    rows = [
        c
        for c in doc["coverage"]
        if c["account_id"] == ACCOUNT and c["region"] == REGION
    ]
    assert rows and all(
        c["status"] == "error"
        and c["reason"] == DEADLINE_ROW
        and c["item_count"] is None
        for c in rows
    ), {(c["layer"], c["status"]) for c in rows}
    assert {c["layer"] for c in rows} == {"describe", "metric"}
    unread = [
        w
        for i in doc["utilization"]
        for m in i["measures"]
        for w in m.get("windows", [])
        if w.get("unread") == DEADLINE_ROW
    ]
    assert unread, "사용량도 같은 걸쇠로 끊겼다"
    # 이력은 끊긴 칸을 「제외」로 센다 — 직전 문서에 있던 자원을 「없어졌다」로 적지 않는다(ADR 0011 D12 · 못 읽은 칸 규칙 그대로)
    ticking.clear()
    rc, whole, _ = observe(tmp_path, "whole", deadline=1e6)
    assert rc == 0 and whole["observations"]
    rc, again, _ = observe(
        tmp_path, "again", deadline=1, previous=tmp_path / "whole.json"
    )
    assert rc == 0
    assert not [c for c in again["changes"] if c["kind"] == "resource_removed"], (
        "시간 부족으로 못 읽은 칸의 자원을 삭제로 적었다"
    )


# ─────────────────────────────────────────────── E20 · E21 의 마감 갈래(엔진 단계 · 한 바퀴 이어 돌리기)


def _cycle(
    minutes: float,
    previous: dict[str, Any] | None,
    *,
    deadline: Deadline | None = None,
) -> U.UtilizationResult:
    topology = util_world.structure()
    quotas = FakeServiceQuotas(defaults=_defaults())
    make = synthetic_factory(CallLog(), quotas)
    at = stamp(T0 + timedelta(minutes=minutes))
    return compute_utilization(
        topology,
        None,
        metric_factory=make,
        quota_factory=make,
        at=at,
        previous=previous,
        deadline=deadline,
    )


def test_a_cut_slice_cell_with_a_value_says_the_refresh_failed_and_keeps_the_value() -> (
    None
):
    """E20 마감 갈래 — 한 바퀴를 다 돈 뒤 긴 칸 조각 첫 단위에서 끊으면 이번 조각 칸 = 이월 값 그대로 + `refresh_unread`(마감 이유) · 조각 밖
    이월 칸에는 표지가 없다 · 짧은 창은 그대로 계산됨(짧은 묶음 · 한도는 끝났다)."""
    previous: dict[str, Any] | None = None
    for k in range(13):
        result = _cycle(5 * k, previous)
        previous = as_previous(result, stamp(T0 + timedelta(minutes=5 * k)))
    at = stamp(T0 + timedelta(minutes=65))
    plan = U.plan_cycle(
        U.plan_rates(util_world.structure()),
        U.plan_counts(util_world.structure(), None),
        previous,
        at,
        monitor_s=U.monitor_estimate(util_world.structure(), metric=False),
    )
    first_long = next(i for i, u in enumerate(plan.units) if u.phase == "long")
    ticks = iter(range(10_000))
    clock = lambda: float(next(ticks))  # noqa: E731 — 단위마다 1 초
    cut = _cycle(
        65,
        previous,
        deadline=Deadline(
            first_long + 1, reserve_s=0.0, clock=clock, needs=util_world.UNIT_NEEDS
        ),
    )
    slice_cells = {c.cell for c in plan.long_slice}
    marked = carried_plain = 0
    for key, w in windows(cut).items():
        if key[2] not in LONG:
            assert "computed_at" in w and w["computed_at"] == at, key
            continue
        if key in slice_cells:
            assert w.get("refresh_unread") == DEADLINE_ROW, key
            assert w["computed_at"] < at
            marked += 1
        elif "computed_at" in w:
            assert "refresh_unread" not in w, key
            carried_plain += 1
    assert marked == len(slice_cells) > 0 and carried_plain > 0
    assert contract_problems(cut, at, util_world.structure()) == []
    assert cut.stats is not None and cut.stats.timed_out == len(slice_cells)


def test_a_due_quota_key_cut_by_the_deadline_is_not_left_pending() -> None:
    """E21 마감 갈래 — 이번 주기의 차례였는데 끊긴 한도 키: 이월 값이 없으면 문서 기본값 + `limit_reason {timeout · nettopo:deadline}`(「!」) ·
    🔴 「확인 중」(`limit_pending`)이 아니다 — 그러면 매 주기 끊기는 설치에서 영원히 「확인 중」이다. 이월 값이 있으면 그 값 그대로."""
    plan = U.plan_cycle(
        U.plan_rates(util_world.structure()),
        U.plan_counts(util_world.structure(), None),
        None,
        stamp(T0),
        monitor_s=U.monitor_estimate(util_world.structure(), metric=False),
    )
    first_quota = next(i for i, u in enumerate(plan.units) if u.phase == "quota")
    ticks = iter(range(10_000))
    cut = _cycle(
        0,
        None,
        deadline=Deadline(
            first_quota + 1,
            reserve_s=0.0,
            clock=lambda: float(next(ticks)),
            needs=util_world.UNIT_NEEDS,
        ),
    )
    due = {(q[0], q[1], q[3]) for q in plan.quota_read}
    assert due, "전제: 처음 켠 주기라 차례인 키가 있다"
    seen = 0
    for (target, _measure), m in measures(cut).items():
        if not m.get("quota_code"):
            continue
        _t, account, region, _n = target.split("/", 3)
        if (account, region, m["quota_code"]) in due:
            assert m.get("limit_reason") == DEADLINE_ROW and not m.get("limit_pending")
            assert "limit_read_at" not in m and m["limit_source"] == "default_quota"
            seen += 1
    assert seen > 0
    assert contract_problems(cut, stamp(T0), util_world.structure()) == []
    # 이월 값이 있는 키는 그 값 그대로 — 끊김이 읽어 둔 한도를 지우지 않는다
    whole = _cycle(0, None)
    previous = as_previous(whole, stamp(T0))
    later = stamp(T0 + timedelta(days=1, minutes=5))
    replan = U.plan_cycle(
        U.plan_rates(util_world.structure()),
        U.plan_counts(util_world.structure(), None),
        previous,
        later,
        monitor_s=U.monitor_estimate(util_world.structure(), metric=False),
    )
    first_quota = next(i for i, u in enumerate(replan.units) if u.phase == "quota")
    ticks2 = iter(range(10_000))
    again = _cycle(
        60 * 24 + 5,
        previous,
        deadline=Deadline(
            first_quota + 1,
            reserve_s=0.0,
            clock=lambda: float(next(ticks2)),
            needs=util_world.UNIT_NEEDS,
        ),
    )
    carried = [
        m
        for m in measures(again).values()
        if m.get("quota_code") and m.get("limit_read_at") == stamp(T0)
    ]
    assert carried and all("limit_reason" not in m for m in carried)


# ─────────────────────────────────────────────── E19 사용량 결함


def test_a_usage_defect_does_not_stop_monitoring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """E19 — 사용량 조립에 결함(가짜 예외)이 나도 rc 0 · 관측 행·coverage = 사용량 끈 실행 · `utilization_plan.level = failed` · rate·events
    측정 전부 측정째 `unread {api_error · nettopo:utilization · 예외 종류 이름}` · 개수 측정은 그대로 · 로그에 결함 한 줄 + 스택(결함을 숨기지 않는다)."""
    rc_off, off, _ = observe(tmp_path, "off", utilization=False)

    def broken(*_a: Any, **_k: Any) -> Any:
        raise KeyError("가짜 결함")

    monkeypatch.setattr(U, "_assemble", broken)
    rc, doc, stats = observe(tmp_path, "failed")
    assert rc == rc_off == 0
    assert monitoring(doc) == monitoring(off)
    assert doc["utilization_plan"]["level"] == "failed"
    assert stats["level"] == "failed" and stats["failure"] == "KeyError"
    assert ORACLE.errors(doc) == [], ORACLE.errors(doc)[:3]
    kinds = {m["kind"] for i in doc["utilization"] for m in i["measures"]}
    assert {"rate", "count"} <= kinds
    for item in doc["utilization"]:
        for m in item["measures"]:
            if m["kind"] in ("rate", "events"):
                assert (
                    m.get("unread")
                    == {
                        "code": "api_error",
                        "api": "nettopo:utilization",
                        "message": "KeyError",
                    }
                    and "windows" not in m
                )
    err = capsys.readouterr().err
    assert "사용량 단계 결함(개발) — KeyError" in err and "Traceback" in err


def test_a_usage_defect_before_the_plan_leaves_an_empty_usage_array(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E19 의 둘째 모양 — 계획도 못 서면 `utilization: []` + `level = failed`(⑫) · 모니터링은 그대로."""
    rc_off, off, _ = observe(tmp_path, "off", utilization=False)

    def broken(*_a: Any, **_k: Any) -> Any:
        raise ValueError("가짜 계획 결함")

    monkeypatch.setattr(U, "_plan", broken)
    rc, doc, _ = observe(tmp_path, "failed")
    assert (
        rc == 0
        and doc["utilization"] == []
        and doc["utilization_plan"]["level"] == "failed"
    )
    assert monitoring(doc) == monitoring(off)
    assert ORACLE.errors(doc) == [], ORACLE.errors(doc)[:3]


def test_a_read_only_violation_in_usage_is_still_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E19 의 짝 — `ReadOnlyViolation` 은 경계가 받지 않는다(불변식 ① · 부분 실패가 아니라 결함) → rc 2 · 문서 없음."""

    def violation(*_a: Any, **_k: Any) -> Any:
        raise ReadOnlyViolation("가짜 쓰기 호출")

    monkeypatch.setattr(cli, "compute_utilization", violation)
    rc, doc, _ = observe(tmp_path, "violation")
    assert rc == 2 and doc == {}


# ─────────────────────────────────────────────── E23 백스톱은 단계마다 받는다 · ENI 찾기도 단위


class _Ring:
    """부르면 백스톱이 울린 것처럼 `DeadlineReached` 를 던지는 클라이언트(어느 메서드든)."""

    def __getattr__(self, name: str) -> Any:
        def ring(*_a: Any, **_k: Any) -> Any:
            raise DeadlineReached("가짜 백스톱")

        return ring


def _state() -> Any:
    scope = Scope(
        account_ids=(ACCOUNT,),
        regions=(REGION,),
        resource_types=OBSERVED_RESOURCE_TYPES,
    )
    return collect(scope, factory(FakeAws()), clock=lambda: AT, with_state=True)


def test_a_backstop_inside_layer_two_is_caught_there() -> None:
    """E23 — 2층 호출 안에서 백스톱이 울려도 그 단계가 받아 「끊긴 자리」로 적고 남은 칸 = 마감 이유(받은 것이 없다 — 반쯤 된 결과 없음)."""
    deadline = Deadline(1e6, reserve_s=0.0, clock=lambda: 0.0)
    layer = read_metrics(_state(), lambda a, r, s: _Ring(), at=AT, deadline=deadline)
    assert deadline.cut_at == ("metrics", 0)
    assert layer.failures and all(
        v == ("error", DEADLINE_REASON) for v in layer.failures.values()
    )
    assert layer.readings == {}


def test_a_backstop_inside_source_detection_is_caught_there() -> None:
    """E23 — 출처 탐지 안에서 울려도 받는다 · 그 탐지부터 끝까지 「모름」(+ 마감 이유) · 「꺼짐」이 아니다."""
    deadline = Deadline(1e6, reserve_s=0.0, clock=lambda: 0.0)
    snapshot = _state()
    scan = detect_sources(
        snapshot.scope, lambda a, r, s: _Ring(), snapshot=snapshot, deadline=deadline
    )
    assert deadline.cut_at == ("sources", 0)
    assert scan.found and all(s.state == "unknown" for s in scan.found)
    assert all(str(s.why).startswith(DEADLINE_API) for s in scan.found)


def test_deadline_sentence_is_the_contract_fixture_sentence() -> None:
    """화면 번역(렌더러 검사 195 ③ · 196 ①)이 읽는 엔진 문장 = 계약 픽스처의 문장 — 마감으로 끊긴 출처의 `why` 는
    「nettopo:deadline: <DEADLINE_TEXT>」 하나이고, 계약 픽스처(`partial-failure.deadline.json`)의 끊긴 출처가 그 글자 그대로다.
    🔁 2026-12-01 정정 — 흐름 로그 단계에서 끊긴 로그의 **이유 줄(`why`)** 이 그 <DEADLINE_TEXT> 다(정정 전에는 `detail` · 이유 줄은 「읽기 한도」).
    렌더러 검사(120 ⑥ · 138 · 196 ①)는 끊긴 로그를 지을 때 픽스처 출처 why 의 <문장>을 그 로그의 `why` 로 싣는다 — 여기서 엔진의 흐름 로그
    이유 줄 == 그 <문장> 을 같이 못 박아 엔진 → 픽스처 → 화면이 한 글자로 묶인다. 🔴 엔진 문장을 바꾸면 여기서 먼저 깨진다 — 계약 픽스처와
    영어 표(`renderer/i18n-en.js`)를 같이 고친다(사용자 지시 2026-12-01 「영어 판도 모든 것에서」 · 렌더러 검사 195 가 영어 표 쪽을 잰다)."""
    deadline = Deadline(1e6, reserve_s=0.0, clock=lambda: 0.0)
    snapshot = _state()
    scan = detect_sources(
        snapshot.scope, lambda a, r, s: _Ring(), snapshot=snapshot, deadline=deadline
    )
    whys = {str(s.why) for s in scan.found}
    assert whys == {f"{DEADLINE_API}: {D.DEADLINE_TEXT}"}
    doc = json.loads(
        (ROOT / "fixtures" / "observation" / "partial-failure.deadline.json").read_text(
            encoding="utf-8"
        )
    )
    cut = [s for s in doc["sources"] if s["state"] == "unknown"]
    assert cut and {s["why"] for s in cut} == whys
    late = Deadline(3.0, reserve_s=0.0, clock=lambda: 0.0)
    reading = read_flow_logs(FL.world(), [FL.fl()], _never, at=FL.AT, deadline=late)
    tails = {s["why"].removeprefix(f"{DEADLINE_API}: ") for s in cut}
    assert {r.why for r in reading.resources} == tails


def _never(*_a: Any) -> Any:
    raise AssertionError(
        "끊긴 자리 뒤에서 클라이언트를 만들었다(크로스계정이면 AssumeRole · 지표면 돈)"
    )


def test_source_detection_stops_at_its_boundary() -> None:
    """출처 — 단위 시작 전에 시간이 없으면 묻지도 않는다(클라이언트 0) · 전부 「모름」 + 마감 이유 · 끊긴 자리 = 출처 첫 단위."""
    deadline = Deadline(3.0, reserve_s=0.0, clock=lambda: 0.0)
    snapshot = _state()
    scan = detect_sources(snapshot.scope, _never, snapshot=snapshot, deadline=deadline)
    assert deadline.cut_at == ("sources", 0)
    assert scan.found and all(
        s.state == "unknown" and str(s.why).startswith(DEADLINE_API) for s in scan.found
    )


def test_flow_log_reading_stops_at_its_boundary() -> None:
    """흐름 로그 — 로그 하나 시작 전에 시간이 없으면 읽지 않는다(클라이언트 0) · `used: false` + `capped` + 이유 줄 = 마감 문장 · 끊긴 자리 = 첫 로그.

    🔁 2026-12-01 정정(사용자 승인 「추천대로」) — 이유 줄(`why`)이 `capped` 의 「읽기 한도에 닿아 …」면 화면 title 둘째 줄이 첫 줄(마감)과
    어긋난다. 줄 바이트 전체로 견준다: 이유 줄 = 마감 문장 · `detail` 키 없음(같은 문장을 두 번 싣지 않는다)."""
    deadline = Deadline(3.0, reserve_s=0.0, clock=lambda: 0.0)
    reading = read_flow_logs(FL.world(), [FL.fl()], _never, at=FL.AT, deadline=deadline)
    assert deadline.cut_at == ("flow_logs", 0)
    assert [r.to_dict() for r in reading.resources] == [
        {
            "id": "fl-0000000000000001",
            "level": "vpc",
            "attached_to": FL.nid("vpc", FL.VPC),
            "used": False,
            "why_code": "capped",
            "why": D.DEADLINE_TEXT,
        }
    ]


def test_a_backstop_inside_a_flow_log_read_is_caught_there() -> None:
    """E23 — 흐름 로그를 읽는 중에 울려도 받는다 · 그 로그부터 끝까지 `used: false`(도구가 스스로 멈춘 한도 · 기존 모양) + 이유 줄 = 마감 문장."""
    deadline = Deadline(1e6, reserve_s=0.0, clock=lambda: 0.0)
    logs = [
        FL.fl("fl-0000000000000001"),
        FL.fl("fl-0000000000000002", dest="/other/group"),
    ]
    reading = read_flow_logs(
        FL.world(), logs, lambda a, r, s: _Ring(), at=FL.AT, deadline=deadline
    )
    assert deadline.cut_at == ("flow_logs", 0)
    assert {r.id: (r.used, r.why_code, r.why, r.detail) for r in reading.resources} == {
        "fl-0000000000000001": (False, "capped", D.DEADLINE_TEXT, None),
        "fl-0000000000000002": (False, "capped", D.DEADLINE_TEXT, None),
    }


def test_a_tgw_flow_log_cut_by_the_deadline_says_the_deadline() -> None:
    """TGW 로그(`_Run.tgw` — VPC 로그와 다른 길로 `settle` 에 간다)도 끊기면 이유 줄 = 마감 문장 · `detail` 없음 · 클라이언트 0."""
    deadline = Deadline(3.0, reserve_s=0.0, clock=lambda: 0.0)
    reading = read_flow_logs(
        W3.tgw_world(), [W3.tgw_fl()], _never, at=FL.AT, deadline=deadline
    )
    assert deadline.cut_at == ("flow_logs", 0)
    assert [
        (r.level, r.used, r.why_code, r.why, r.detail) for r in reading.resources
    ] == [("transit_gateway", False, "capped", D.DEADLINE_TEXT, None)]


def test_a_flow_log_source_cut_whole_says_the_deadline() -> None:
    """로그가 전부 끊긴 출처 행의 `why`(`observe._merge_flow_log_sources` 가 로그들의 같은 이유를 올린다 — 화면 배너 출처 줄의 사유)도 마감 문장이다.
    🔴 정정 전에는 「읽기 한도에 닿아 거기까지 읽은 기록만 쓴다」가 올라갔다 — 한 줄도 읽지 않은 주기에 「한도」."""
    deadline = Deadline(3.0, reserve_s=0.0, clock=lambda: 0.0)
    logs = [
        FL.fl("fl-0000000000000001"),
        FL.fl("fl-0000000000000002", dest="/other/group"),
    ]
    reading = read_flow_logs(FL.world(), logs, _never, at=FL.AT, deadline=deadline)
    rows = _merge_flow_log_sources(
        [{"kind": "vpc_flow_log", "state": "on", "used": False}], reading.resources
    )
    assert [(r["used"], r["why"]) for r in rows] == [(False, D.DEADLINE_TEXT)]
    assert {e["why"] for e in rows[0]["resources"]} == {D.DEADLINE_TEXT}


# 🔴 진짜 한도(`_Stop("capped")` · 시간 안전망과 무관)의 줄 = 이 정정 전 엔진(8d78f10)이 낸 바이트 그대로다(사용자 승인 2026-12-01 「진짜 한도는 그대로」).
#    값은 정정 전 엔진으로 같은 입력을 돌려 받은 것을 옮겨 적었다 — 마감을 고치다 `capped` 의 문장(`flowlogs.WHY`)을 바꾸거나 진짜 한도에도
#    마감 문장을 달면 여기서 깨진다.
CAP_WHY = "읽기 한도에 닿아 거기까지 읽은 기록만 쓴다"
CAP_SPENT = "실행 1회 읽기 예산(호출·기록·풀린 크기)이 다 떨어져 거기서 멈췄다 — 남은 기록은 읽지 않았다"


def test_a_genuine_read_limit_keeps_its_own_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """진짜 한도 셋 — 목록을 받기 전에 예산이 떨어진 VPC 로그(못 읽음 · `settle`) · 한도에 닿아 일부만 읽은 VPC 로그(`_merge`) ·
    목록 전에 떨어진 TGW 로그(`_Run.tgw`) — 의 줄 바이트가 정정 전과 같다(이유 줄 = 「읽기 한도」 · 마감 문장 0)."""
    vpc = FL.nid("vpc", FL.VPC)
    monkeypatch.setattr(flowlogs, "MAX_CALLS", 1)
    unread = FL.read([FL.fl()], FL.Clients(FL.cwl(FL.trip())))
    tgw = read_flow_logs(
        W3.tgw_world(),
        [W3.tgw_fl()],
        FL.Clients(FL.cwl([W3.tgw_line()], group=W3.TGW_GROUP)),
        at=FL.AT,
    )
    monkeypatch.undo()
    monkeypatch.setattr(flowlogs, "MAX_RECORDS", 2)
    partial = FL.read(
        [FL.fl()], FL.Clients(FL.cwl([*FL.trip(), *FL.trip(srcport=40001)]))
    )
    head = {"id": "fl-0000000000000001", "level": "vpc", "attached_to": vpc}
    assert [r.to_dict() for r in unread.resources] == [
        {**head, "used": False, "why_code": "capped", "why": CAP_WHY}
    ]
    assert [r.to_dict() for r in partial.resources] == [
        {
            **head,
            "used": True,
            "why_code": "capped",
            "why": CAP_WHY,
            "detail": CAP_SPENT,
        }
    ]
    assert [r.to_dict() for r in tgw.resources] == [
        {
            "id": W3.TGW_LOG,
            "level": "transit_gateway",
            "attached_to": FL.nid("transit_gateway", W3.TGW),
            "used": False,
            "why_code": "capped",
            "why": CAP_WHY,
        }
    ]


def test_a_backstop_inside_a_usage_unit_is_caught_and_the_unit_is_discarded() -> None:
    """E23 — 사용량 단위 안에서 울려도 받는다 · 그 단위는 「안 한 것」(원자적) · 짧은 창 = 「시간 부족」 · 결과는 계약 안."""
    topology = util_world.structure()
    deadline = Deadline(1e6, reserve_s=0.0, clock=lambda: 0.0)
    quotas = FakeServiceQuotas(defaults=_defaults())
    result = compute_utilization(
        topology,
        None,
        metric_factory=lambda a, r, s: quotas if s == "service-quotas" else _Ring(),
        quota_factory=factory_by_service({"service-quotas": quotas}),
        at=AT,
        deadline=deadline,
    )
    assert deadline.cut_at == ("util_short", 0)
    assert result.stats is not None and result.stats.done_units == 0
    assert all(
        w == {"minutes": w["minutes"], "unread": DEADLINE_ROW}
        for key, w in windows(result).items()
        if key[2] in SHORT
    )
    assert contract_problems(result, AT, topology) == []


def test_the_eni_owner_lookups_are_units_of_layer_one() -> None:
    """E23 — 1층 뒤 ENI 주인 찾기(LB 사설 IP)도 단위다: 쌍 묶음은 됐는데 찾기 앞에서 시간이 없으면 묻지 않고 그 LB 에 마감 이유(「주인을
    못 찾음」 경로 그대로) · 끊긴 자리 = 찾기."""
    times = iter([0.0, 0.0, 95.0, 95.0, 95.0, 95.0])
    deadline = Deadline(100.0, reserve_s=0.0, clock=lambda: next(times))
    snap = collect(
        LBT.SCOPE,
        factory(LBT.W.world()),
        clock=lambda: LBT.CLOCK,
        deadline=deadline,
    )
    assert deadline.cut_at == ("eni_lookup", 0)
    nlb = next(n for n in snap.nodes if n.id == LBT.lb("edge-nlb"))
    assert nlb.partial and DEADLINE_REASON in nlb.partial_reasons
    assert all(c.status == "ok" for c in snap.coverage), "쌍 묶음은 끝났다"


# ─────────────────────────────────────────────── H11 엔진 쪽 — 전용 클라이언트 설정은 마감을 받은 실행만


def _configs_seen(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    seen: list[Any] = []
    real = util_world.fake_aws

    def spying(at: str, **kw: Any) -> Any:
        ctx = real(at, **kw)

        class Wrapped:
            def __enter__(self) -> Any:
                got = ctx.__enter__()
                inner = cli.read_only_client

                def client(service: str, **k: Any) -> Any:
                    seen.append(k.get("config"))
                    return inner(service, **k)

                cli.read_only_client = client  # type: ignore[assignment]
                return got

            def __exit__(self, *exc: Any) -> Any:
                return ctx.__exit__(*exc)

        return Wrapped()

    monkeypatch.setattr(util_world, "fake_aws", spying)
    return seen


def test_only_a_run_with_a_deadline_uses_the_state_function_client_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H11(엔진 쪽) — 마감을 받은 실행(= 상태 함수)의 클라이언트 = 전용 설정(연결 5 · 읽기 20 · 재시도 3) · 마감 없는 실행(로컬 · 시험)은
    설정을 넘기지 않는다(`default_config`) — 결정론 · 구조 빌드와 같은 기본."""
    seen = _configs_seen(monkeypatch)
    rc, _doc, _ = observe(tmp_path, "local")
    assert rc == 0 and seen and all(c is None for c in seen)
    seen.clear()
    rc, _doc, _ = observe(tmp_path, "state", deadline=1e6)
    assert rc == 0 and seen
    for config in seen:
        assert config is not None
        assert (config.connect_timeout, config.read_timeout) == (5, 20)
        assert config.retries["max_attempts"] == 3
    base = default_config()
    state = state_function_config()
    assert base.retries["max_attempts"] == 5 and state.retries["max_attempts"] == 3


def test_the_structure_build_never_gets_a_deadline_or_the_state_config() -> None:
    """H11 — 구조 빌드(`nettopo collect`)에는 마감 인자가 없다(그래서 전용 설정도 없다 · 구조 문서 바이트 그대로)."""
    parser = cli.build_parser()
    collect_parser = parser._subparsers._group_actions[0].choices["collect"]
    flags = {o for action in collect_parser._actions for o in action.option_strings}
    assert "--deadline-seconds" not in flags and "--stats-out" not in flags
    source = (ROOT / "engine" / "src" / "nettopo" / "cli.py").read_text(
        encoding="utf-8"
    )
    run_collect = source[
        source.index("def _run_collect(") : source.index("def _read_json_object(")
    ]
    assert "state_function_config" not in run_collect


# ─────────────────────────────────────────────── E9 프로세스 갈라 재기(끊긴 자리 고정)


def test_a_fixed_cut_gives_the_same_bytes_across_hash_seeds(tmp_path: Path) -> None:
    """E9 · E18 — 같은 끊긴 자리면 `PYTHONHASHSEED` 가 다른 두 프로세스에서도 같은 바이트(집합 순서 누수 · 한 프로세스 안의 두 번은 못 잡는다)."""
    outs = []
    for seed in ("0", "1"):
        env = {
            **os.environ,
            "PYTHONHASHSEED": seed,
            "NETTOPO_TEST_TICK": "1",
        }
        work = tmp_path / f"seed{seed}"
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "engine" / "tests" / "util_world.py"),
                str(work),
                AT,
                "--",
                "--metrics",
                "--deadline-seconds",
                "12",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr[-2000:]
        outs.append(Path(proc.stdout.strip().splitlines()[-1]).read_bytes())
    assert outs[0] == outs[1]
    doc = json.loads(outs[0])
    assert any(
        w.get("unread") == DEADLINE_ROW
        for i in doc["utilization"]
        for m in i["measures"]
        for w in m.get("windows", [])
    ), "전제: 마감 12 초면 사용량 안에서 끊긴다"


def test_the_engine_now_produces_the_deadline_and_failure_states(
    tmp_path: Path, ticking: list[tuple[str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR-3 의 「엔진이 내는 모양」 시험이 이름으로 남겨 둔 PR-4 축 다섯(`PR4_AXES`)을 이제 엔진이 직접 낸다 — 마감 짧은 창 · 마감 긴 칸 ·
    마감 한도 · 이전 값의 마감 · 사용량 실패 — 그리고 전부 계약 안이다(픽스처 묶음과 엔진이 갈라지지 않게 · 계획 §10)."""
    from test_utilization_budget import PR4_AXES

    _full, asked = _uncut(tmp_path, ticking)
    first_util = next(
        i for i, (phase, _u) in enumerate(asked) if phase.startswith("util_")
    )
    _rc, cut, _ = observe(tmp_path, "cut", deadline=first_util + 2)
    previous: dict[str, Any] | None = None
    for k in range(13):
        result = _cycle(5 * k, previous)
        previous = as_previous(result, stamp(T0 + timedelta(minutes=5 * k)))
    plan = U.plan_cycle(
        U.plan_rates(util_world.structure()),
        U.plan_counts(util_world.structure(), None),
        previous,
        stamp(T0 + timedelta(minutes=65)),
        monitor_s=U.monitor_estimate(util_world.structure(), metric=False),
    )
    first_long = next(i for i, u in enumerate(plan.units) if u.phase == "long")
    ticks = iter(range(10_000))
    refresh = _cycle(
        65,
        previous,
        deadline=Deadline(
            first_long + 1,
            reserve_s=0.0,
            clock=lambda: float(next(ticks)),
            needs=util_world.UNIT_NEEDS,
        ),
    )

    def broken(*_a: Any, **_k: Any) -> Any:
        raise KeyError("가짜 결함")

    monkeypatch.setattr(U, "_assemble", broken)
    _rc, failed, _ = observe(tmp_path, "failed")
    docs = [cut, as_previous(refresh, stamp(T0 + timedelta(minutes=65))), failed]
    assert PR4_AXES <= ORACLE.budget_axes(docs), sorted(
        PR4_AXES - ORACLE.budget_axes(docs)
    )
    for doc in (cut, failed):
        assert ORACLE.errors(doc) == [], ORACLE.errors(doc)[:3]
