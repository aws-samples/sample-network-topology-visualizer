"""사용량 계산 예산(ADR 0011 D8~D11 · 관측 1.19.0 O14 · 계획 `docs/plans/utilization-budget-plan.md` §3 · §6.1 · §11.2) — PR-3.

계획(`plan_cycle`)은 읽기 **전에** 구조 · 직전 문서 · 관측 시각 · 설치 값만으로 단계 · 긴 칸 조각 · 한도 차례를 정한다. 각 검사는
**틀린 규칙과 값이 갈리는** 입력을 쓴다(그 규칙을 깨는 브레이크가 `engine/prove-breaks.sh` 에 있다 — 실패할 수 없는 어서션은 미측정이다).

번호 = 계획 §11.2 표(E1~E7 · E13 · E15~E17 · E20 · E21 · E24 · E25). 마감(시간 안전망 · `nettopo:deadline`) 갈래는 PR-4 다(E8 · E9 · E12 · E14 ·
E19 · E22 · E23) — 이 파일의 「엔진이 내는 모양」 시험이 그 축만 빠졌다는 것을 이름으로 적는다.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import random
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import util_world
from fakes import (
    ACCOUNT,
    REGION,
    FakeAws,
    FakeMinuteCloudWatch,
    FakeServiceQuotas,
    client_error,
    factory,
    factory_by_service,
)
from jsonschema import Draft202012Validator
from util_golden import CallLog, _defaults, synthetic_factory

from nettopo import cli
from nettopo import utilization as U
from nettopo.collect import collect
from nettopo.metrics import MetricLayer
from nettopo.model import Scope
from nettopo.observe import OBSERVED_RESOURCE_TYPES, build_observation
from nettopo.utilization import (
    BUDGET,
    DEFAULT_INSTALL,
    LEVELS,
    Cell,
    Install,
    RateSpec,
    Series,
    compute_utilization,
    monitor_estimate,
    plan_counts,
    plan_cycle,
    plan_rates,
)

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "observation_oracle_budget",
    ROOT / "schema" / "tests" / "test_observation_schema.py",
)
assert _spec is not None and _spec.loader is not None
ORACLE = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ORACLE)
# 사용량 몫만 재는 스키마(같은 정의 · 같은 파일 — 스키마 브레이크가 여기에도 걸린다)
PART = Draft202012Validator(
    {
        "$schema": ORACLE.SCHEMA["$schema"],
        "$defs": ORACLE.SCHEMA["$defs"],
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "utilization": ORACLE.SCHEMA["properties"]["utilization"],
            "utilization_plan": ORACLE.SCHEMA["properties"]["utilization_plan"],
        },
    }
)

UTC = timezone.utc
AT = "2026-10-04T12:00:30Z"
T0 = datetime(2026, 10, 4, 12, 0, 30, tzinfo=UTC)
LONG = (10080, 43200, 129600)
SHORT = (15, 60, 1440)
# 한 바퀴 = 1주기(조각 = 긴 칸 전부) — 단계 · 굵힘만 잴 때(계획의 나눠 계산하기는 기본 예산으로 따로 잰다)
ROUND1 = replace(BUDGET, round_cycles=1, round_cycles_stretched=1)
# 마감 · 사용량 실패 축(PR-4) — 엔진은 아직 내지 않는다(시간 안전망 · 사용량 단계 경계)
PR4_AXES = {
    "deadline_long",
    "deadline_short",
    "failed",
    "limit_deadline",
    "refresh_deadline",
}


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def later(minutes: float) -> str:
    return stamp(T0 + timedelta(minutes=minutes))


def nid(kind: str, native: str, *, account: str = ACCOUNT, region: str = REGION) -> str:
    return f"{kind}/{account}/{region}/{native}"


def node(
    kind: str,
    native: str,
    *,
    account: str = ACCOUNT,
    region: str = REGION,
    parent: str | None = None,
    **attributes: Any,
) -> dict[str, Any]:
    return {
        "id": nid(kind, native, account=account, region=region),
        "type": kind,
        "account_id": account,
        "region": region,
        "native_id": native,
        "arn": None,
        "name": None,
        "parent_id": parent,
        "attributes": attributes,
    }


def world(
    nodes: list[dict[str, Any]],
    *,
    regions: tuple[str, ...] = (REGION,),
) -> dict[str, Any]:
    return {
        "scope": {"account_ids": [ACCOUNT], "regions": list(regions)},
        "nodes": nodes,
        "edges": [],
    }


def nats(count: int, *, region: str = REGION, tag: str = "a") -> list[dict[str, Any]]:
    """NAT 하나 = 측정 둘(바이트 계열 2 · 포트 할당 오류 계열 1 · 단위 60)."""
    return [
        node("nat_gateway", f"nat-0{tag}{i:015d}", region=region, state="available")
        for i in range(count)
    ]


def ec2s(count: int) -> list[dict[str, Any]]:
    """EC2 하나 = 측정 하나(계열 2 · 단위 300 — 기본 모니터링 5분 점)."""
    return [node("ec2_instance", f"i-0{i:016x}", state="running") for i in range(count)]


def count_place(region: str) -> list[dict[str, Any]]:
    """한 곳의 개수 한도 — 코드 9개(VPC 6 · 보안 그룹 · NACL · 라우트)."""
    vpc = node(
        "vpc",
        f"vpc-0{region.replace('-', '')}",
        region=region,
        cidr_blocks=["10.0.0.0/16"],
    )
    return [
        vpc,
        node(
            "security_group",
            f"sg-0{region.replace('-', '')}",
            region=region,
            parent=vpc["id"],
            ingress_ipv4_rule_count=3,
            ingress_ipv6_rule_count=0,
            egress_ipv4_rule_count=1,
            egress_ipv6_rule_count=0,
        ),
        node(
            "network_acl",
            f"acl-0{region.replace('-', '')}",
            region=region,
            parent=vpc["id"],
            ingress_entry_count=3,
            egress_entry_count=2,
        ),
        node(
            "route_table",
            f"rtb-0{region.replace('-', '')}",
            region=region,
            parent=vpc["id"],
            ipv4_route_count=4,
            ipv6_route_count=0,
            propagated_route_count=0,
        ),
    ]


REGIONS20 = (
    "us-east-1",
    "us-east-2",
    "us-west-1",
    "us-west-2",
    "ca-central-1",
    "eu-west-1",
    "eu-west-2",
    "eu-west-3",
    "eu-central-1",
    "eu-north-1",
    "ap-northeast-1",
    "ap-northeast-2",
    "ap-northeast-3",
    "ap-southeast-1",
    "ap-southeast-2",
    "ap-south-1",
    "sa-east-1",
    "me-south-1",
    "af-south-1",
    "il-central-1",
)


def run(
    topology: dict[str, Any],
    *,
    at: str = AT,
    previous: dict[str, Any] | None = None,
    cw: Any = None,
    quotas: Any = None,
    budget: U.Budget = BUDGET,
    install: Install = DEFAULT_INSTALL,
    monitor_s: float | None = None,
) -> U.UtilizationResult:
    make = factory_by_service(
        {
            "cloudwatch": cw if cw is not None else FakeMinuteCloudWatch(),
            "service-quotas": quotas if quotas is not None else FakeServiceQuotas(),
        }
    )
    return compute_utilization(
        topology,
        None,
        metric_factory=make,
        quota_factory=make,
        at=at,
        previous=previous,
        budget=budget,
        install=install,
        monitor_s=monitor_s,
    )


def as_previous(result: U.UtilizationResult, at: str) -> dict[str, Any]:
    """상태 함수가 넘기는 직전 문서의 몫(게시된 `state-latest.json` 의 사용량 · 관측 시각)."""
    return {
        "run": {"observed_at": at},
        "layers": {"describe": True, "metric": False, "utilization": True},
        "utilization": result.items,
        "utilization_plan": result.plan_doc,
    }


def contract_problems(
    result: U.UtilizationResult,
    at: str,
    topology: dict[str, Any],
    *,
    rounds: bool = True,
) -> list[str]:
    """엔진이 낸 사용량 몫이 계약 안인가 — 스키마(같은 정의) + `schema/tests` 오라클 전부(계획 §10 「엔진이 같은 모양을 만들어 검증」).

    `rounds=False` = 한 바퀴 길이를 일부러 바꾼 예산(ROUND1)으로 돈 결과 — 「단계 ↔ 한 바퀴」 짝(엔진 상수 대조)만 뺀다.
    """
    doc = as_previous(result, at)
    out = [
        e.message
        for e in PART.iter_errors(
            {k: doc[k] for k in ("utilization", "utilization_plan")}
        )
    ]
    out += ORACLE.utilization_order_problems(doc)
    out += ORACLE.dangling_utilization(doc, topology)
    out += ORACLE.utilization_table_problems(doc, topology)
    out += ORACLE.utilization_window_problems(doc)
    out += ORACLE.utilization_window_set_problems(doc)
    plan = ORACLE.utilization_plan_problems(doc)
    out += plan if rounds else [p for p in plan if "한 바퀴" not in p]
    out += ORACLE.utilization_refresh_problems(doc)
    out += ORACLE.utilization_reason_problems(doc)
    out += ORACLE.utilization_quota_problems(doc)
    return out


def windows(result: U.UtilizationResult) -> dict[tuple[str, str, int], dict[str, Any]]:
    return {
        (i["target_id"], m["measure"], w["minutes"]): w
        for i in result.items
        for m in i["measures"]
        for w in m.get("windows", [])
    }


def measures(result: U.UtilizationResult) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (i["target_id"], m["measure"]): m for i in result.items for m in i["measures"]
    }


def computed_now(result: U.UtilizationResult, at: str) -> set[tuple[str, str, int]]:
    return {
        k
        for k, w in windows(result).items()
        if k[2] in LONG and w.get("computed_at") == at
    }


class FailingReads:
    """기간이 `days` 인 읽기만 `error` 로 거절하는 지표 가짜(나머지는 속 가짜에 넘긴다)."""

    def __init__(self, inner: Any, days: int, error: Exception) -> None:
        self._inner, self._span, self._error = inner, timedelta(days=days), error
        self.calls = 0

    def get_metric_data(self, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        if kwargs["EndTime"] - kwargs["StartTime"] == self._span:
            raise self._error
        return self._inner.get_metric_data(**kwargs)


THROTTLED = client_error("Throttling", "GetMetricData")


# ─────────────────────────────────────────────── 계약 표 ↔ 엔진 상수


def test_the_contract_tables_agree_with_the_engine_constants() -> None:
    """`schema/tests` 의 단계 → 한 바퀴 표 · 굵힘 · 이월 최대 나이는 엔진 상수의 사본이다(PR-2 가 표를 만들며 「PR-3 이 대조한다」고 적었다)."""
    assert ORACLE.ROUND_CYCLES == {
        LEVELS[0]: BUDGET.round_cycles,
        LEVELS[1]: BUDGET.round_cycles,
        LEVELS[2]: BUDGET.round_cycles_stretched,
        LEVELS[3]: BUDGET.round_cycles_stretched,
    }
    assert ORACLE.COARSE_LEVELS == set(LEVELS[1:])
    assert (ORACLE.COARSE_MINUTES, ORACLE.COARSE_STEP) == (
        U.WEEK_MINUTES,
        BUDGET.week_step_coarse,
    )
    assert ORACLE.MAX_CARRY_SECONDS == BUDGET.max_carry_s
    assert ORACLE.LONG_WINDOWS == set(U.LONG_MINUTES) == set(LONG)
    assert set(
        ORACLE.SCHEMA["properties"]["utilization_plan"]["properties"]["level"]["enum"]
    ) == set(LEVELS) | {"failed"}
    # 설치 값 기본 = 스택 A 템플릿 기본값(상태 함수가 넘기지 않는 옛 템플릿 · 로컬 CLI)
    template = (ROOT / "infra" / "stack-a-collector.yaml").read_text(encoding="utf-8")
    for name, value in (
        ("StateTimeoutSeconds", DEFAULT_INSTALL.timeout_s),
        ("StateMemoryMb", DEFAULT_INSTALL.memory_mb),
    ):
        block = template.split(f"\n  {name}:\n", 1)[1].split("\n\n", 1)[0]
        assert f"Default: {value}\n" in block + "\n", (name, block)


# ─────────────────────────────────────────────── E1 계획은 입력만의 함수


def test_the_plan_is_a_function_of_its_inputs_only() -> None:
    """같은 입력 두 번 = 같은 계획 · 측정·한도·직전 문서의 순서를 섞어도 같은 계획(dict · 목록 순서에 기대지 않는다)."""
    topology = world(nats(6) + ec2s(3) + count_place(REGION))
    first = run(topology, cw=FakeMinuteCloudWatch())
    previous = as_previous(first, AT)
    rates = plan_rates(topology)
    counts = plan_counts(topology, None)
    a = plan_cycle(rates, counts, previous, later(5), monitor_s=60.0)
    assert a == plan_cycle(rates, counts, previous, later(5), monitor_s=60.0)
    assert a.level == "normal", (
        "전제: 평소 단계(모든 측정이 계산 대상 — 측정 순서가 계획에 드러날 자리가 있다)"
    )
    shuffled = json.loads(json.dumps(previous))
    shuffled["utilization"].reverse()
    for item in shuffled["utilization"]:
        item["measures"].reverse()
        for m in item["measures"]:
            m.get("windows", []).reverse()
    mixed = rates[::2] + rates[1::2]
    assert mixed != rates, "전제: 측정 순서가 실제로 바뀌었다"
    assert a == plan_cycle(
        list(reversed(mixed)),
        list(reversed(counts)),
        shuffled,
        later(5),
        monitor_s=60.0,
    )
    # 구조 문서의 노드 순서도 — 산출(배열 · 단계)이 같다
    flipped = {**topology, "nodes": list(reversed(topology["nodes"]))}
    one = run(topology, previous=previous, at=later(5))
    two = run(flipped, previous=previous, at=later(5))
    assert (one.items, one.plan_doc) == (two.items, two.plan_doc)


# ─────────────────────────────────────────────── E2 단계 사다리


# 계수를 2의 거듭제곱으로 둔 예산 — 계획 크기가 이진 소수로 정확히 떨어져 「예산과 똑같은 계획」(경계)을 잴 수 있다
EXACT = replace(BUDGET, c_point_s=2.0**-20, round_cycles=16, round_cycles_stretched=32)


def ladder_seconds(
    places: list[int],
    level: str,
    budget: U.Budget,
    *,
    memory_mb: int = DEFAULT_INSTALL.memory_mb,
) -> float:
    """시험이 따로 센 계획 크기 W(D8 · 계획 §3.2) — 곳마다 단위 60 계열 `n` 개. 호출 = 곳·읽기마다 ⌈계열 ÷ cap⌉ · 점 = 요청한 점."""

    def calls(n: int, points: int) -> int:
        return -(-n // max(1, min(500, 100_800 // points)))

    week = 10080 * 60 // (60 if level == "normal" else 300)
    rounds = (
        budget.round_cycles
        if level in ("normal", "week_coarse")
        else budget.round_cycles_stretched
    )
    longs = (week, 43200 * 60 // 300, 129600 * 60 // 3600)
    short_calls = sum(calls(n, 1440) for n in places)
    short_points = sum(n * 1440 for n in places)
    long_calls = sum(calls(n, p) for n in places for p in longs)
    long_points = sum(n * p for n in places for p in longs)
    point_s = budget.c_point_s * max(1.0, 1769 / memory_mb)
    return budget.c_call_s * (short_calls + long_calls / rounds) + point_s * (
        short_points + long_points / rounds
    )


def test_the_ladder_takes_the_first_rung_that_fits_and_the_boundary_fits() -> None:
    """a → b → c → d 순서 · `W ≤ U` 면 그 단계(경계 포함). NAT 50개 = 한 곳 계열 150 — 네 단계가 서로 다른 크기다."""
    topology = world(nats(50))
    rates = plan_rates(topology)
    target = EXACT.target_s(DEFAULT_INSTALL)
    w = {lv: ladder_seconds([150], lv, EXACT) for lv in LEVELS[:3]}
    assert w["normal"] > w["week_coarse"] > w["round_stretched"], w
    step = 2.0**-24
    for budget_s, level in (
        (w["normal"], "normal"),
        (w["normal"] - step, "week_coarse"),
        (w["week_coarse"] - step, "round_stretched"),
        (w["round_stretched"] - step, "over_budget"),
    ):
        plan = plan_cycle(
            rates, [], None, AT, monitor_s=target - budget_s, budget=EXACT
        )
        assert plan.budget_s == budget_s, "전제: 예산이 정확히 그 값이다"
        assert plan.level == level, (budget_s, plan.level, w)
        if level != "over_budget":
            assert plan.planned_s == w[level], (
                "계획 크기 = 곳·읽기 올림 셈(시험이 따로 센 값)"
            )
            assert plan.excluded == ()
        else:
            assert plan.planned_s <= budget_s and plan.excluded


def test_a_bigger_structure_never_gets_a_higher_rung() -> None:
    """크기를 키우면 단계가 내려가지 않는다(단조 · 한 바퀴 평균이라 조각 구성에 흔들리지 않는다 — 독립 검토)."""
    seen: list[str] = []
    for n in range(50, 651, 50):
        plan = plan_cycle(plan_rates(world(nats(n))), [], None, AT, monitor_s=130.0)
        seen.append(plan.level)
    ranks = [LEVELS.index(lv) for lv in seen]
    assert ranks == sorted(ranks), seen
    assert set(seen) == set(LEVELS), f"전제: 쓸어 보기가 네 단계를 다 지난다 — {seen}"


# ─────────────────────────────────────────────── E3 긴 칸은 나눠서 · 가장 오래된 것부터


def test_long_cells_ride_forward_and_refresh_by_rounds() -> None:
    """한 바퀴(12주기)에 긴 칸 전부 한 번 이상 · 가장 오래된 것부터 · 이월은 직전 줄 그대로 · 짧은 창은 매 주기 · 새 자원은 다음 조각 맨 앞.

    NAT 9개 = 측정 18 = 긴 칸 54(12 의 배수가 아니다 — 조각 ⌈54 ÷ 12⌉ = 5 · 두 번 계산되는 칸 ≤ 12×5 − 54 = 6).
    """
    topology = world(nats(9))
    make = synthetic_factory(CallLog(), FakeServiceQuotas())
    cells = [(s.target_id, s.measure, m) for s in plan_rates(topology) for m in LONG]
    assert len(cells) == 54
    last: dict[tuple[str, str, int], str] = {}
    counted: dict[tuple[str, str, int], int] = dict.fromkeys(cells, 0)
    previous: dict[str, Any] | None = None
    before: dict[tuple[str, str, int], dict[str, Any]] = {}
    for k in range(12):
        at = later(5 * k)
        result = compute_utilization(
            topology,
            None,
            metric_factory=make,
            quota_factory=make,
            at=at,
            previous=previous,
        )
        rows = windows(result)
        now = computed_now(result, at)
        assert len(now) == 5, (k, len(now))
        assert {c.cell for c in result.stats.plan.long_slice} == now

        # 가장 오래된 것부터 — 조각의 어느 칸도 조각 밖의 어느 칸보다 젊지 않다(값 없음 = 가장 늙음)
        def age(cell: tuple[str, str, int], at: str = at) -> float:
            seen_at = last.get(cell)
            return (
                float("inf")
                if seen_at is None
                else (
                    datetime.fromisoformat(at.replace("Z", "+00:00"))
                    - datetime.fromisoformat(seen_at.replace("Z", "+00:00"))
                ).total_seconds()
            )

        assert min(age(c) for c in now) >= max(age(c) for c in cells if c not in now), k
        for cell in cells:
            w = rows[cell]
            if cell in now:
                counted[cell] += 1
            elif cell in last:
                assert w == before[cell], f"이월 = 직전 줄 그대로 {cell}"
            else:
                assert w == {"minutes": cell[2], "pending": True}
        for (t, m, minutes), w in rows.items():
            if minutes in SHORT:
                assert w["computed_at"] == at, "짧은 묶음은 매 주기"
        assert contract_problems(result, at, topology) == []
        for cell in now:
            last[cell] = at
        before = rows
        previous = as_previous(result, at)
    assert all(n >= 1 for n in counted.values()), "한 바퀴 안에 전부 한 번 이상"
    assert sum(counted.values()) == 60
    assert sum(1 for n in counted.values() if n > 1) <= 12 * 5 - 54
    assert result.stats.pending == 0, "한 바퀴가 끝나면 「계산 중」 0"
    # 새 자원 — 다음 조각 맨 앞(값 없는 칸)
    grown = world(nats(9) + nats(1, tag="b"))
    at = later(60)
    result = compute_utilization(
        grown, None, metric_factory=make, quota_factory=make, at=at, previous=previous
    )
    fresh = {
        (s.target_id, s.measure, m) for s in plan_rates(grown) for m in LONG
    } - set(cells)
    assert len(fresh) == 6
    assert computed_now(result, at) <= fresh and len(computed_now(result, at)) == 5
    assert [c.cell in fresh for c in result.stats.plan.long_slice] == [True] * 5


class DeniedPlace:
    """한 곳(리전)의 지표 읽기를 늘 거부하는 가짜 — 권한이 빠진 계정·리전(실계정 녹화에서 측정 527 중 23 이 이랬다)."""

    def __init__(self) -> None:
        self.calls: list[timedelta] = []

    def get_metric_data(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs["EndTime"] - kwargs["StartTime"])
        raise client_error("AccessDenied", "GetMetricData")


def test_a_measure_that_cannot_be_read_does_not_hold_the_slice() -> None:
    """🔶 짧은 읽기가 계속 거부되는 측정(측정째 못 읽음)의 긴 칸이 조각 맨 앞을 차지하지 않는다 — 읽히는 측정의 긴 칸은 한 바퀴(12주기) 안에
    다 차고, 거부된 곳에는 처음 주기 뒤로 긴 읽기를 보내지 않는다(PR-3 녹화 재생에서 찾은 결함 · 계획 M1b 「13주기 안에 계산 중 0」).

    NAT 9개(읽힘 · 긴 칸 54) + 3개(거부 · 긴 칸 18) = 72 → 조각 ⌈72 ÷ 12⌉ = 6. 거부된 칸이 값 없는 칸(맨 앞)으로 서면 바퀴가 갈수록 조각을 더
    차지해 12주기 뒤에도 「계산 중」이 남는다.
    """
    readable, denied_region = REGIONS20[0], REGIONS20[3]
    topology = world(
        nats(9, region=readable) + nats(3, region=denied_region, tag="d"),
        regions=(readable, denied_region),
    )
    denied = DeniedPlace()
    good = synthetic_factory(CallLog(), FakeServiceQuotas())

    def make(account_id: str, region: str, service: str) -> Any:
        if service == "cloudwatch" and region == denied_region:
            return denied
        return good(account_id, region, service)

    previous: dict[str, Any] | None = None
    seen = 0
    for k in range(12):
        at = later(5 * k)
        result = compute_utilization(
            topology,
            None,
            metric_factory=make,
            quota_factory=make,
            at=at,
            previous=previous,
        )
        blocked = [
            m for (t, _m), m in measures(result).items() if f"/{denied_region}/" in t
        ]
        assert len(blocked) == 6 and all(
            m["unread"]["code"] == "access_denied" for m in blocked
        )
        if k >= 1:
            assert all(
                f"/{denied_region}/" not in c.target_id
                for c in result.stats.plan.long_slice
            ), (k, "거부된 측정의 칸이 조각에 들었다")
            assert denied.calls[seen:] == [timedelta(days=1)], (
                "처음 주기 뒤로 거부된 곳에는 짧은 읽기 한 번만"
            )
        seen = len(denied.calls)
        previous = as_previous(result, at)
    assert result.stats.pending == 0, "읽히는 측정의 긴 칸은 한 바퀴 안에 다 찬다"


def test_the_first_round_mixes_kinds_by_the_name_hash() -> None:
    """첫 바퀴(전부 값 없음 · 같은 나이)의 조각마다 종류가 섞인다 — 한 조각에 한 종류 ≤ 그 종류 몫의 2배(독립 검토 · 계획 §3.2).

    `target_id` 순이면 첫 조각들이 한 종류로 뭉친다(EC2 조각만 싸고 다른 조각은 비싸다). 300 측정 × 3 = 900 칸 → 조각 75 · 종류마다 몫 25.
    """
    topology = world(
        ec2s(100)
        + [node("lambda_function", f"fn-{i:04d}") for i in range(100)]
        + [node("cloudfront", f"E{i:013d}") for i in range(100)]
    )
    rates = plan_rates(topology)
    assert len(rates) == 300
    done: dict[tuple[str, str, int], str] = {}
    seen: set[tuple[str, str, int]] = set()
    for k in range(12):
        at = later(5 * k)
        previous = {
            "run": {"observed_at": later(5 * (k - 1))},
            "utilization": [
                {
                    "target_id": t,
                    "measures": [
                        {
                            "measure": m,
                            "windows": [
                                {
                                    "minutes": mm,
                                    "step_seconds": 300,
                                    "covered_seconds": 0,
                                    "computed_at": done[(t, m, mm)],
                                }
                                for mm in LONG
                                if (t, m, mm) in done
                            ],
                        }
                    ],
                }
                for t, m in sorted({(t, m) for t, m, _mm in done})
            ],
        }
        plan = plan_cycle(rates, [], previous, at, monitor_s=60.0)
        assert plan.level == "normal" and len(plan.long_slice) == 75
        kinds: dict[str, int] = {}
        for c in plan.long_slice:
            kind = c.target_id.split("/")[0]
            kinds[kind] = kinds.get(kind, 0) + 1
        assert max(kinds.values()) <= 2 * 300 // 12, (k, kinds)
        for c in plan.long_slice:
            assert c.cell not in seen, "N 이 12 의 배수면 첫 바퀴에 정확히 한 번"
            seen.add(c.cell)
            done[c.cell] = at
    assert len(seen) == 900


# ─────────────────────────────────────────────── E4 계산 중 — 0 도 「?」도 아니다


def test_the_first_cycle_marks_the_rest_pending_without_a_value() -> None:
    """처음 켠 주기 — 조각 밖 긴 칸은 `pending` 이고 값 · 시각 · 단위 키가 하나도 없다(계약: 값 없는 갈래)."""
    topology = world(nats(6) + ec2s(3))
    result = run(topology)
    rows = windows(result)
    now = computed_now(result, AT)
    assert len(now) == 4  # ⌈45 ÷ 12⌉
    pending = [w for k, w in rows.items() if k[2] in LONG and k not in now]
    assert len(pending) == 41 == result.stats.pending
    assert all(w == {"minutes": w["minutes"], "pending": True} for w in pending)
    assert contract_problems(result, AT, topology) == []


# ─────────────────────────────────────────────── E5 1주 굵힘


def _plan_at(
    topology: dict[str, Any], budget_s: float, budget: U.Budget
) -> U.CyclePlan:
    return plan_cycle(
        plan_rates(topology),
        plan_counts(topology, None),
        None,
        AT,
        monitor_s=budget.target_s(DEFAULT_INSTALL) - budget_s,
        budget=budget,
    )


def _week_coarse_budget_s(topology: dict[str, Any], budget: U.Budget) -> float:
    """평소 단계의 계획 크기 바로 아래 예산(→ b 단계)."""
    normal = _plan_at(topology, 1e9, budget)
    assert normal.level == "normal"
    return normal.planned_s - 1e-6


def test_the_week_coarsens_only_where_the_level_widened_the_step() -> None:
    """b 단계 이상 = 1주 300 + `coarsened` · EC2 = 300 이고 표지 없음(원래 5분) · 1달·3달 · 짧은 묶음은 그대로(D10)."""
    topology = world(
        nats(2)
        + ec2s(2)
        + [
            node(
                "transit_gateway_attachment",
                "tgw-attach-0aaa1111bbbb0001",
                state="available",
                resource_type="peering",
                transit_gateway_id="tgw-0aaa1111bbbb2222",
            )
        ]
    )
    coarse_s = _week_coarse_budget_s(topology, ROUND1)
    target = ROUND1.target_s(DEFAULT_INSTALL)
    normal = run(topology, budget=ROUND1, monitor_s=0.0)
    coarse = run(topology, budget=ROUND1, monitor_s=target - coarse_s)
    assert (normal.plan_doc["level"], coarse.plan_doc["level"]) == (
        "normal",
        "week_coarse",
    )
    for result, level in ((normal, "normal"), (coarse, "week_coarse")):
        for (target_id, _m, minutes), w in windows(result).items():
            ec2 = target_id.startswith("ec2_instance/")
            assert w["computed_at"] == AT, (
                "전제: 한 바퀴 = 1주기 — 전부 이번에 계산했다"
            )
            want_step = {15: 60, 60: 60, 1440: 60, 10080: 60, 43200: 300, 129600: 3600}[
                minutes
            ]
            if minutes == 10080 and level != "normal":
                want_step = 300
            if ec2:
                want_step = max(want_step, 300)
            assert w["step_seconds"] == want_step, (target_id, minutes, level)
            want_coarse = minutes == 10080 and level != "normal" and not ec2
            assert ("coarsened" in w) is want_coarse, (target_id, minutes, level)
            if want_coarse:
                assert w["coarsened"] is True
        assert contract_problems(result, AT, topology, rounds=False) == []


# ─────────────────────────────────────────────── E6 d — 정해진 우선순위


EXPECTED_PRIORITY = (
    (
        "transit_gateway_attachment",
        "direct_connect_virtual_interface",
        "nat_gateway",
        "network_firewall",
        "vpn_connection",
        "vpc_endpoint",
        "global_accelerator",
    ),
    ("load_balancer", "cloudfront", "api_gateway"),
    ("rds_db_instance", "elasticache_cluster", "lambda_function", "ec2_instance"),
)


def test_the_priority_table_is_the_approved_order_and_covers_every_rate_builder() -> (
    None
):
    """d 의 우선순위(사용자 결정 2026-11-30 §19-1 · 계획 §3.3) — 네트워크 길목 → 들어오는 곳 → 워크로드 · 새 종류가 조용히 꼴찌가 되지 않게."""
    assert EXPECTED_PRIORITY == U.PRIORITY
    table = {kind for tier in EXPECTED_PRIORITY for kind in tier}
    assert set(U._RATE_BUILDERS) <= table, sorted(set(U._RATE_BUILDERS) - table)


def _spec(target_id: str, measure: str) -> RateSpec:
    series = Series(
        ACCOUNT,
        REGION,
        "AWS/Test",
        f"{target_id}|{measure}",
        "Sum",
        (("Id", target_id),),
    )
    return RateSpec(
        target_id,
        measure,
        "rate",
        "bit_per_second",
        (Cell((series,)),),
        "sum",
        8,
        "always",
    )


def test_over_budget_drops_measures_from_the_bottom_of_the_fixed_order() -> None:
    """예산을 줄여 가며 남는 측정 = 늘 우선순위 순서의 앞쪽(칸 → target_id → measure · 표 밖 종류는 맨 뒤 · 주기마다 돌려 가며 빼지 않는다)."""
    kinds = [k for tier in EXPECTED_PRIORITY for k in tier]
    specs = [_spec(f"{k}/{ACCOUNT}/{REGION}/x1", "bandwidth") for k in kinds]
    specs += [
        _spec(f"transit_gateway_attachment/{ACCOUNT}/{REGION}/x0", "packet_rate"),
        _spec(f"transit_gateway_attachment/{ACCOUNT}/{REGION}/x0", "bandwidth"),
        _spec(f"new_service/{ACCOUNT}/{REGION}/x0", "bandwidth"),
        _spec(f"ec2_instance/{ACCOUNT}/{REGION}/x0", "bandwidth"),
    ]

    def tier(s: RateSpec) -> int:
        kind = s.target_id.split("/")[0]
        return next(
            (i for i, t in enumerate(EXPECTED_PRIORITY) if kind in t),
            len(EXPECTED_PRIORITY),
        )

    order = [
        (s.target_id, s.measure)
        for s in sorted(specs, key=lambda s: (tier(s), s.target_id, s.measure))
    ]
    # 전제(시험이 따로 세운 순서) — 칸 1 의 첫째 = target_id 가 가장 앞인 길목 · 같은 자원은 measure 순 · 표 밖 종류는 맨 뒤
    assert order[0][0].startswith("direct_connect_virtual_interface/")
    tgw = f"transit_gateway_attachment/{ACCOUNT}/{REGION}/x0"
    assert order.index((tgw, "bandwidth")) + 1 == order.index((tgw, "packet_rate"))
    assert order.index(
        (f"ec2_instance/{ACCOUNT}/{REGION}/x0", "bandwidth")
    ) > order.index((f"cloudfront/{ACCOUNT}/{REGION}/x1", "bandwidth"))
    assert order[-1][0].startswith("new_service/")
    shuffled = specs[:]
    random.Random(7).shuffle(shuffled)
    lengths: list[int] = []
    for i in range(400):
        budget_s = 0.5 + i * 0.002
        plan = plan_cycle(shuffled, [], None, AT, monitor_s=150.0 - budget_s)
        if plan.level != "over_budget":
            break
        kept = len(plan.included)
        assert set(plan.included) == set(order[:kept]), (budget_s, plan.included)
        assert set(plan.excluded) == set(order[kept:])
        lengths.append(kept)
    assert lengths == sorted(lengths), "예산이 크면 덜 뺀다"
    assert len(set(lengths)) == len(order), (
        f"전제: 빠지는 순서의 모든 자리를 지났다 — {sorted(set(lengths))}"
    )


def test_excluded_measures_say_over_budget_unless_a_value_rides_forward() -> None:
    """뺀 측정 — 짧은 창 = `over_budget` · 긴 창 = 이월 값이 있으면 그대로(나이가 는다) · 없으면 `over_budget`."""
    topology = world(nats(3) + [node("lambda_function", f"fn-{i}") for i in range(3)])
    nat_keys = {
        (s.target_id, s.measure)
        for s in plan_rates(topology)
        if s.target_id.startswith("nat_gateway/")
    }
    rates = plan_rates(topology)
    budget_s = next(
        b / 1000
        for b in range(1, 200_000)
        if set(plan_cycle(rates, [], None, AT, monitor_s=150.0 - b / 1000).included)
        == nat_keys
    )
    fn0 = nid("lambda_function", "fn-0")
    carried = {
        "minutes": 43200,
        "step_seconds": 300,
        "peak": 1.0,
        "average": 0.5,
        "total": 10.0,
        "covered_seconds": 2592000,
        "computed_at": later(-60),
    }
    previous = {
        "run": {"observed_at": later(-5)},
        "utilization": [
            {
                "target_id": fn0,
                "measures": [{"measure": "invocations", "windows": [carried]}],
            }
        ],
    }
    result = run(topology, previous=previous, monitor_s=150.0 - budget_s)
    assert (
        result.plan_doc["level"] == "over_budget"
        and set(result.stats.plan.included) == nat_keys
    )
    rows = windows(result)
    for i in range(3):
        target = nid("lambda_function", f"fn-{i}")
        for minutes in SHORT + LONG:
            w = rows[(target, "invocations", minutes)]
            if (i, minutes) == (0, 43200):
                assert w == carried, "뺀 측정의 긴 칸 — 이월 값 그대로"
            else:
                assert w == {"minutes": minutes, "over_budget": True}
    assert result.stats.over_budget == 3
    assert contract_problems(result, AT, topology) == []


# ─────────────────────────────────────────────── E7 · E21 서비스 한도 = 키마다 하루 한 번


def _slot(account: str, region: str, code: str) -> int:
    """시험이 따로 센 키의 하루 자리(sha256 → 정수 mod 86,400 · 계획 §3.4)."""
    return (
        int(hashlib.sha256(f"{account}|{region}|{code}".encode()).hexdigest(), 16)
        % 86_400
    )


def sgs(count: int) -> list[dict[str, Any]]:
    return [
        node(
            "security_group",
            f"sg-0{i:016x}",
            ingress_ipv4_rule_count=i % 7,
            ingress_ipv6_rule_count=0,
            egress_ipv4_rule_count=1,
            egress_ipv6_rule_count=0,
        )
        for i in range(count)
    ]


SG_CODE = "L-0EA8095F"


def test_quota_calls_follow_keys_not_resources() -> None:
    """보안 그룹 1,000개 한 곳 → `GetServiceQuota` 1번(그 곳의 코드 수) — 호출은 (계정, 리전, 코드)로 는다(D11)."""
    quotas = FakeServiceQuotas(applied={SG_CODE: 100.0})
    result = run(world(sgs(1000)), quotas=quotas)
    assert quotas.calls == [("GetServiceQuota", "vpc", SG_CODE)]
    ms = [
        m for m in measures(result).values() if m["measure"] == "security_group_rules"
    ]
    assert len(ms) == 1000
    assert {(m["limit"], m["limit_source"], m["limit_read_at"]) for m in ms} == {
        (100, "account_quota", AT)
    }


def test_quotas_refresh_daily() -> None:
    """성공한 값 = 하루 자리마다(23시간 뒤 0회 · 24시간 뒤 다시) · 실패한 값 = 1시간 뒤 · 그 사이엔 이월(읽은 시각 그대로)."""
    topology = world(sgs(3))
    # 처음 읽는 때 = 그 키의 하루 자리 1초 뒤 — 다음 자리는 24시간 뒤(1초 모자라게)다
    start = T0.replace(hour=0, minute=0, second=0) + timedelta(
        seconds=_slot(ACCOUNT, REGION, SG_CODE) + 1
    )
    first_at = stamp(start)
    ok = FakeServiceQuotas(applied={SG_CODE: 100.0})
    first = run(topology, at=first_at, quotas=ok)
    assert len(ok.calls) == 1
    previous = as_previous(first, first_at)
    for hours, calls in ((23, 1), (24, 2)):
        at = stamp(start + timedelta(hours=hours))
        result = run(topology, at=at, quotas=ok, previous=previous)
        assert len(ok.calls) == calls, (hours, ok.calls)
        m = next(iter(measures(result).values()))
        assert m["limit_read_at"] == (first_at if hours == 23 else at)
    denied = client_error("AccessDeniedException", "GetServiceQuota")
    failing = FakeServiceQuotas(applied_error=denied, default_error=denied)
    first = run(topology, at=first_at, quotas=failing)
    assert len(failing.calls) == 2, "키 하나 = 호출 ≤ 2(계정 값 → AWS 기본값)"
    m = next(iter(measures(first).values()))
    assert (m["limit_source"], m["limit_reason"]["code"], m["limit_read_at"]) == (
        "default_quota",
        "access_denied",
        first_at,
    )
    previous = as_previous(first, first_at)
    for minutes, calls in ((30, 2), (60, 4)):
        at = stamp(start + timedelta(minutes=minutes))
        result = run(topology, at=at, quotas=failing, previous=previous)
        assert len(failing.calls) == calls, (minutes, failing.calls)
        m = next(iter(measures(result).values()))
        assert m["limit_read_at"] == (first_at if minutes == 30 else at)
        assert m["limit_reason"]["code"] == "access_denied"


def test_quota_reads_per_cycle_stay_between_12_and_150_keys() -> None:
    """한 주기 = 차례인 키 중 앞에서부터 clamp(⌊남는 예산 ÷ 2·c_quota⌋, 12, 150) 개 · 못 읽은 키 = 문서 기본값 + 「확인 중」."""
    big = world([n for r in REGIONS20 for n in count_place(r)], regions=REGIONS20)
    result = run(big, quotas=FakeServiceQuotas(defaults=_defaults()), monitor_s=0.0)
    plan = result.stats.plan
    assert (plan.quota_due, len(plan.quota_read)) == (180, 150)
    pending = [m for m in measures(result).values() if m.get("limit_pending")]
    keys = {
        (t.split("/")[1], t.split("/")[2], m["quota_code"])
        for (t, _n), m in measures(result).items()
        if m.get("limit_pending")
    }
    assert len(keys) == 30 == result.stats.quota_pending
    for m in pending:
        assert (
            m["limit_source"] == "default_quota"
            and "limit_read_at" not in m
            and "limit_reason" not in m
        )
        assert m["limit"] == dict(_defaults())[m["quota_code"]]
    assert contract_problems(result, AT, big) == []
    # 다음 주기 — 읽은 적 없는 키가 맨 앞(30 키 · 150 안) · 읽은 키는 이월
    nxt = run(
        big,
        at=later(5),
        previous=as_previous(result, AT),
        quotas=FakeServiceQuotas(defaults=_defaults()),
        monitor_s=0.0,
    )
    assert len(nxt.stats.plan.quota_read) >= 30 and nxt.stats.quota_pending == 0
    # 이튿날 — 읽은 150 키가 다시 차례(하루 자리가 지났다) + 읽은 적 없는 30 키 = 180 · 150 만 읽는다 → 읽은 적 없는 키가 **맨 앞**
    day2 = run(
        big,
        at=later(25 * 60),
        previous=as_previous(result, AT),
        quotas=FakeServiceQuotas(defaults=_defaults()),
        monitor_s=0.0,
    )
    assert (day2.stats.plan.quota_due, len(day2.stats.plan.quota_read)) == (180, 150)
    assert day2.stats.quota_pending == 0, (
        "읽은 적 없는 키를 먼저 읽는다(확인 중이 하루를 더 가지 않게)"
    )
    small = world(
        [n for r in REGIONS20[:3] for n in count_place(r)], regions=REGIONS20[:3]
    )
    tight = run(small, quotas=FakeServiceQuotas(defaults=_defaults()), monitor_s=149.0)
    assert (tight.stats.plan.quota_due, len(tight.stats.plan.quota_read)) == (27, 12), (
        "최소 12 키 = 한 곳의 코드 전부"
    )
    assert tight.stats.quota_pending == 15
    # 남는 예산 = U − W(이번 계획) — 사용량 계산이 예산을 거의 다 쓰면 한도는 최소(12)만 읽는다
    busy = world(small["nodes"] + nats(100), regions=REGIONS20[:3])
    probe = plan_cycle(
        plan_rates(busy), plan_counts(busy, None), None, AT, monitor_s=0.0
    )
    assert probe.level == "normal" and probe.planned_s > 5
    room_left = run(
        busy,
        quotas=FakeServiceQuotas(defaults=_defaults()),
        monitor_s=BUDGET.target_s(DEFAULT_INSTALL) - probe.planned_s - 3.0,
    )
    assert room_left.stats.plan.level == "normal"
    assert len(room_left.stats.plan.quota_read) == 12, "⌊3 초 ÷ 0.5⌋ = 6 → 최소 12"


def test_quota_keys_come_back_at_their_own_daily_slot() -> None:
    """키 108개를 처음 켠 주기에 읽은 뒤 이틀을 5분 주기로 흘리면 — 각 키는 **자기 하루 자리가 든 5분 칸의 주기**에 다시 읽히고(하루에 한 번),
    실시간을 꺼 자리를 놓친 키는 다시 켠 첫 주기에 읽힌다. 처음 켠 주기의 몰림이 이튿날 다시 오지 않는다(독립 검토 · D11)."""
    regions = REGIONS20[:12]
    topology = world([n for r in regions for n in count_place(r)], regions=regions)
    gap = (T0 + timedelta(hours=30), T0 + timedelta(hours=34))
    cycles = [T0 + timedelta(minutes=5 * j) for j in range(0, 2 * 288 + 1)]
    cycles = [t for t in cycles if not (gap[0] <= t < gap[1])]
    reads: dict[tuple[str, str, str], list[datetime]] = {}
    previous: dict[str, Any] | None = None
    quotas = FakeServiceQuotas(defaults=_defaults())
    for t in cycles:
        at = stamp(t)
        result = run(topology, at=at, previous=previous, quotas=quotas, monitor_s=0.0)
        for (target, _measure), m in measures(result).items():
            if m.get("limit_read_at") == at:
                key = (target.split("/")[1], target.split("/")[2], m["quota_code"])
                if not reads.get(key) or reads[key][-1] != t:
                    reads.setdefault(key, []).append(t)
        previous = as_previous(result, at)
    assert len(reads) == 108
    together = 0
    for (account, region, code), got in reads.items():
        slot = _slot(account, region, code)
        want = [T0]
        for d in range(3):
            moment = T0.replace(hour=0, minute=0, second=0) + timedelta(
                days=d, seconds=slot
            )
            if T0 < moment <= cycles[-1]:
                want.append(next(t for t in cycles if t >= moment))
        assert got == want, (code, region, got, want)
        together = max(together, sum(1 for g in reads.values() if got[1] in g))
    assert together < 10, (
        f"한 주기에 함께 읽히는 키가 많다({together}) — 하루 자리가 흩어지지 않았다"
    )


def test_quota_keys_never_change_the_level() -> None:
    """🔴 계획 크기 W 에 한도 호출을 넣지 않는다(D11 · 계획 §3.2) — 처음 켠 주기의 한도 몰림이 단계를 흔들면 같은 구조의 단계가 켠 직후와
    다음 날이 다르다. 한도 키 180개(호출 ≤ 360)를 더해도 단계 · 계획 크기가 같다."""
    rates = plan_rates(world(nats(100)))
    counts = plan_counts(
        world([n for r in REGIONS20 for n in count_place(r)], regions=REGIONS20), None
    )
    bare = plan_cycle(rates, [], None, AT, monitor_s=0.0)
    budget_s = (
        bare.planned_s + 1.0
    )  # 한도 호출 몫(2 × 0.25 × 180 = 90 초)을 넣으면 넘는다
    monitor = BUDGET.target_s(DEFAULT_INSTALL) - budget_s
    alone = plan_cycle(rates, [], None, AT, monitor_s=monitor)
    both = plan_cycle(rates, counts, None, AT, monitor_s=monitor)
    assert (alone.level, both.level) == ("normal", "normal")
    assert alone.planned_s == both.planned_s and both.quota_due == 180


def _sg_doc(observed: str | None, rows: list[dict[str, Any]]) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "utilization": [
            {
                "target_id": nid("security_group", f"sg-0{i:016x}"),
                "measures": [
                    {
                        "measure": "security_group_rules",
                        "kind": "count",
                        "unit": "count",
                        **row,
                    }
                ],
            }
            for i, row in enumerate(rows)
        ]
    }
    if observed is not None:
        doc["run"] = {"observed_at": observed}
    return doc


def test_the_previous_document_gives_each_key_its_read_time() -> None:
    """직전 문서의 한도 상태(계획 §6.1 `_previous_index`) — 같은 키를 실은 측정이 여럿이면 **가장 이른** 읽은 시각 · 읽은 시각이 없는 관측
    1.18.0 문서는 그 문서의 `observed_at` 에 읽은 것으로(올린 첫 주기에 몰리지 않게) · `limit_pending` 이던 키는 「읽은 적 없음」."""
    topology = world(sgs(2))
    slot = T0.replace(hour=0, minute=0, second=0) + timedelta(
        seconds=_slot(ACCOUNT, REGION, SG_CODE)
    )
    at = stamp(slot + timedelta(hours=1))
    read = {
        "limit": 60,
        "limit_source": "default_quota",
        "quota_code": SG_CODE,
        "now": {"used": 1},
    }
    cases = (
        # (직전 문서, 이번에 읽나) — 이른 시각(자리 전)과 늦은 시각(자리 뒤)이 섞이면 이른 쪽 → 차례
        (
            _sg_doc(
                stamp(slot + timedelta(minutes=55)),
                [
                    {**read, "limit_read_at": stamp(slot - timedelta(hours=1))},
                    {**read, "limit_read_at": stamp(slot + timedelta(minutes=1))},
                ],
            ),
            True,
        ),
        (
            _sg_doc(
                stamp(slot + timedelta(minutes=55)),
                [
                    {**read, "limit_read_at": stamp(slot + timedelta(minutes=1))},
                    {**read, "limit_read_at": stamp(slot - timedelta(hours=1))},
                ],
            ),
            True,
        ),
        # 관측 1.18.0(읽은 시각 키 없음) · 그 문서가 자리 뒤에 관측됐다 → 아직 차례가 아니다(이월)
        (_sg_doc(stamp(slot + timedelta(minutes=55)), [read, read]), False),
        # 확인 중이던 키 → 읽은 적 없음 → 차례
        (
            _sg_doc(
                stamp(slot + timedelta(minutes=55)),
                [
                    {
                        "limit": 60,
                        "limit_source": "default_quota",
                        "quota_code": SG_CODE,
                        "limit_pending": True,
                        "now": {"used": 1},
                    }
                ]
                * 2,
            ),
            True,
        ),
    )
    for previous, due in cases:
        quotas = FakeServiceQuotas(defaults=_defaults())
        result = run(topology, at=at, previous=previous, quotas=quotas)
        assert (len(quotas.calls) > 0) is due, (previous, quotas.calls)
        m = next(iter(measures(result).values()))
        if not due:
            assert m["limit_read_at"] == previous["run"]["observed_at"], (
                "1.18.0 문서의 관측 시각이 읽은 시각으로 이월된다"
            )
        assert contract_problems(result, at, topology) == []


def test_values_from_the_future_are_not_carried() -> None:
    """직전 문서가 이번 관측보다 늦다(시계가 뒤로 갔다) — 그 문서의 긴 칸 · 한도를 이월하면 `computed_at`/`limit_read_at` > `observed_at`
    (계약 밖 문서)이다. 이월하지 않는다: 긴 칸 = 값 없음(조각 맨 앞 · 조각 밖이면 계산 중) · 한도 = 읽은 적 없음."""
    topology = world(nats(4) + sgs(1))
    ahead = run(
        topology,
        at=later(10),
        budget=ROUND1,
        quotas=FakeServiceQuotas(defaults=_defaults()),
    )
    quotas = FakeServiceQuotas(defaults=_defaults())
    result = run(topology, at=AT, previous=as_previous(ahead, later(10)), quotas=quotas)
    for (_t, _m, minutes), w in windows(result).items():
        if minutes in LONG:
            assert w.get("computed_at", AT) == AT, w
    assert quotas.calls, "미래에 읽었다는 한도는 읽은 적 없는 것으로 — 다시 읽는다"
    assert contract_problems(result, AT, topology) == []


def test_a_planned_read_without_a_result_is_a_defect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """계획한 읽기(계열이 있는 측정)의 결과가 없다 = 실행기 결함 — 빈 읽기로 접어 「값 없음」을 조용히 세우지 않는다(결함은 삼키지 않는다).

    계열이 하나도 없는 측정(빌더가 만들지 않는다)만 옛 코드처럼 빈 읽기로 접는다 — 이 길이 그것과 갈린다는 것을 잰다.
    """
    real = U._execute

    def lossy(*args: Any, **kwargs: Any) -> Any:
        done = real(*args, **kwargs)
        done.folded.pop(sorted(done.folded)[0])
        return done

    monkeypatch.setattr(U, "_execute", lossy)
    with pytest.raises(RuntimeError, match="실행 결과가 없다"):
        run(world(nats(2)))


def test_build_observation_refuses_usage_without_its_plan() -> None:
    """엔진은 사용량을 켠 문서에 단계를 **늘** 싣는다(관측 1.19.0 · O14) — 한쪽만 주면 거부한다(스키마는 요구하지 않으므로 여기서 지킨다)."""
    topology, state = _state_world(AT)
    result = run(topology)
    with pytest.raises(ValueError, match="utilization_plan"):
        build_observation(
            state,
            topology=topology,
            observed_at=AT,
            tool_version="test",
            utilization=result.items,
        )
    with pytest.raises(ValueError, match="utilization_plan"):
        build_observation(
            state,
            topology=topology,
            observed_at=AT,
            tool_version="test",
            utilization_plan=result.plan_doc,
        )
    document, _ = build_observation(
        state,
        topology=topology,
        observed_at=AT,
        tool_version="test",
        utilization=result.items,
        utilization_plan=result.plan_doc,
    )
    assert (
        document["utilization_plan"] == result.plan_doc
        and ORACLE.errors(document) == []
    )


# ─────────────────────────────────────────────── E13 이월 최대 나이 24시간


def test_carry_older_than_a_day_falls_back_to_pending() -> None:
    """25시간 묵은 긴 칸 = 버리고 「계산 중」(사흘 전 추세를 「지금 추세」로 보이지 않게) · 23시간 = 이월(사용자 결정 2026-11-30 §19-2)."""
    topology = world(nats(4))
    full = run(topology, budget=ROUND1)
    previous = as_previous(full, AT)
    stale = run(topology, at=later(25 * 60), previous=previous)
    rows = windows(stale)
    now = computed_now(stale, later(25 * 60))
    assert len(now) == 2  # ⌈24 ÷ 12⌉
    for key, w in rows.items():
        if key[2] in LONG and key not in now:
            assert w == {"minutes": key[2], "pending": True}, key
    fresh = run(topology, at=later(23 * 60), previous=previous)
    rows = windows(fresh)
    now = computed_now(fresh, later(23 * 60))
    carried = [w for k, w in rows.items() if k[2] in LONG and k not in now]
    assert len(carried) == 22 and all(w["computed_at"] == AT for w in carried)
    assert contract_problems(fresh, later(23 * 60), topology) == []
    assert contract_problems(stale, later(25 * 60), topology) == []


# ─────────────────────────────────────────────── E15 · E20 긴 칸의 읽기 실패는 그 칸에서 멈춘다


def test_a_long_read_failure_stops_in_its_cell_and_a_short_failure_is_the_whole_measure() -> (
    None
):
    """1주 읽기만 거절 → 짧은 창 · 1달 · 3달은 계산됨 · 1주 = 그 창만 `unread`(이유 그대로) · 짧은 읽기 거절 = 측정째 `unread`(오늘 규칙)."""
    topology = world(nats(4))
    week_fails = FailingReads(FakeMinuteCloudWatch(), 7, THROTTLED)
    result = run(topology, cw=week_fails, budget=ROUND1)
    for (_t, _m, minutes), w in windows(result).items():
        if minutes == 10080:
            assert (
                set(w) == {"minutes", "unread"} and w["unread"]["code"] == "throttled"
            )
            assert w["unread"]["api"] == "cloudwatch:GetMetricData"
        else:
            assert w["computed_at"] == AT
    assert all("unread" not in m for m in measures(result).values())
    assert result.stats.window_unread == 8
    assert contract_problems(result, AT, topology, rounds=False) == []
    day_fails = FailingReads(FakeMinuteCloudWatch(), 1, THROTTLED)
    result = run(topology, cw=day_fails, budget=ROUND1)
    for m in measures(result).values():
        assert m["unread"]["code"] == "throttled" and "windows" not in m


def test_a_slice_cell_that_fails_to_refresh_keeps_its_old_value_and_says_so() -> None:
    """이번 조각인데 다시 계산하지 못한 이월 칸 = 이전 값 + `refresh_unread`(그 이유) · 조각 밖 이월 칸엔 표지가 없다(E20 · 독립 검토)."""
    topology = world(nats(24))
    full = run(topology, budget=ROUND1, cw=FakeMinuteCloudWatch())
    before = windows(full)
    at = later(5)
    result = run(
        topology,
        at=at,
        previous=as_previous(full, AT),
        cw=FailingReads(FakeMinuteCloudWatch(), 7, THROTTLED),
    )
    rows = windows(result)
    slice_cells = {c.cell for c in result.stats.plan.long_slice}
    weeks = {c for c in slice_cells if c[2] == 10080}
    assert weeks and slice_cells - weeks, "전제: 조각에 1주 칸과 다른 칸이 둘 다 있다"
    for key, w in rows.items():
        if key in weeks:
            assert w == {**before[key], "refresh_unread": w["refresh_unread"]}
            assert w["refresh_unread"]["code"] == "throttled"
        elif key in slice_cells:
            assert w["computed_at"] == at and "refresh_unread" not in w
        elif key[2] in LONG:
            assert w == before[key], "조각 밖 — 직전 줄 그대로(표지 없음)"
    assert result.stats.refresh_unread == len(weeks)
    assert contract_problems(result, at, topology) == []
    # 표지는 「이번 시도」의 것 — 다음 주기에 조각 밖으로 이월되는 칸에는 옮기지 않는다
    marked = as_previous(result, at)
    for item in marked["utilization"]:
        for m in item["measures"]:
            for w in m.get("windows", []):
                if (
                    w["minutes"] in LONG
                    and "computed_at" in w
                    and "refresh_unread" not in w
                ):
                    w["refresh_unread"] = {
                        "code": "throttled",
                        "api": "cloudwatch:GetMetricData",
                        "message": None,
                    }
    again = run(topology, at=later(10), previous=marked)
    outside = [
        w
        for k, w in windows(again).items()
        if k[2] in LONG and k not in {c.cell for c in again.stats.plan.long_slice}
    ]
    assert outside and all("refresh_unread" not in w for w in outside)


# ─────────────────────────────────────────────── E16 모니터링 추정 = 층 조합마다


def test_the_monitor_estimate_uses_the_row_for_the_layer_combination() -> None:
    """`M = m_0 + m_pair·쌍 + m_node·노드` — 2층 켬/끔이 다른 줄을 쓴다 · 구조 문서만 본다(계획 §3.5 · E16)."""
    topology = world(nats(3), regions=("us-east-1", "us-west-2"))
    split = replace(
        BUDGET, mon=(("metric", 50.0, 2.5, 0.25), ("describe_only", 40.0, 2.0, 0.0))
    )
    assert (
        monitor_estimate(topology, metric=True, budget=split)
        == 50.0 + 2.5 * 2 + 0.25 * 3
    )
    assert monitor_estimate(topology, metric=False, budget=split) == 40.0 + 2.0 * 2
    assert (
        monitor_estimate(topology, metric=True)
        == monitor_estimate(topology, metric=False)
        == 55.0
    )


# ─────────────────────────────────────────────── E17 값 없는 창은 이월 재료가 아니다


def test_valueless_windows_never_ride_forward() -> None:
    """직전 문서의 `over_budget` · `unread` · `pending` 긴 칸 → 조각 밖이면 다시 `pending` · 조각 안이면 계산(옛 고리 = 「긴 기간이면 다」 주워 영원히 산다)."""
    topology = world(nats(6))
    marks = {
        10080: {"over_budget": True},
        43200: {
            "unread": {
                "code": "throttled",
                "api": "cloudwatch:GetMetricData",
                "message": None,
            }
        },
        129600: {"pending": True},
    }
    previous = {
        "run": {"observed_at": later(-5)},
        "utilization": [
            {
                "target_id": s.target_id,
                "measures": [
                    {
                        "measure": s.measure,
                        "windows": [{"minutes": m, **marks[m]} for m in LONG],
                    }
                ],
            }
            for s in plan_rates(topology)
        ],
    }
    result = run(topology, previous=previous)
    now = computed_now(result, AT)
    inside = outside = 0
    for key, w in windows(result).items():
        if key[2] not in LONG:
            continue
        if key in now:
            inside += 1
        else:
            assert w == {"minutes": key[2], "pending": True}, key
            outside += 1
    assert inside and outside
    assert contract_problems(result, AT, topology) == []


# ─────────────────────────────────────────────── E24 예산은 설치 값을 따른다 · 문서에 남는다


def test_the_budget_follows_the_install_and_is_written_down() -> None:
    """같은 구조 · 타임아웃 240/120 · 메모리 2048/1024 → 예산과 단계가 식대로 갈린다(T = 0.625 × 타임아웃 · 점당 × max(1, 1769 ÷ MB))."""
    topology = world(nats(1300))
    rates = plan_rates(topology)
    monitor = monitor_estimate(topology, metric=False)
    assert monitor == 52.5
    cases = {
        (240, 2048): "normal",
        (120, 2048): "over_budget",
        (240, 1024): "week_coarse",
    }
    for (timeout, memory), level in cases.items():
        install = Install(timeout_s=timeout, memory_mb=memory)
        budget_s = 0.625 * timeout - monitor
        w = [ladder_seconds([3900], lv, BUDGET, memory_mb=memory) for lv in LEVELS[:3]]
        expected = next(
            (lv for lv, x in zip(LEVELS, w) if x <= budget_s), "over_budget"
        )
        assert expected == level, (timeout, memory, w, budget_s)
        plan = plan_cycle(rates, [], None, AT, monitor_s=monitor, install=install)
        assert (plan.level, plan.budget_s) == (level, budget_s)
        assert U.plan_document(plan) == {
            "level": level,
            "round_cycles": {"normal": 12, "week_coarse": 12}.get(level, 24),
            "budget_seconds": round(budget_s, 3),
        }
    small = world(nats(2))
    install = Install(timeout_s=120, memory_mb=1024)
    a = run(small, install=install, monitor_s=monitor_estimate(small, metric=False))
    b = run(small, install=install, monitor_s=monitor_estimate(small, metric=False))
    assert json.dumps([a.items, a.plan_doc]) == json.dumps([b.items, b.plan_doc])
    assert a.plan_doc["budget_seconds"] == 22.5
    assert contract_problems(a, AT, small) == []


# ─────────────────────────────────────────────── E25 d 는 늘 하나 이상 뺀다


def test_over_budget_always_drops_something_because_d_counts_calls_per_place() -> None:
    """곳마다 계열이 적으면(NAT 하나 = 3계열) 호출은 곳·읽기마다 올림이다 — d 가 측정마다 「호출 몫」을 따로 더하면 실제보다 싸게 세어
    측정이 **전부** 들어간 d(단계 `over_budget` 인데 규모 초과 창 0)가 나온다. `W(c, 전부)` 가 예산을 1초 넘는 구조(독립 검토 · E25)."""
    topology = world(
        [n for r in REGIONS20 for n in nats(1, region=r)], regions=REGIONS20
    )
    w_c = ladder_seconds([3] * 20, "round_stretched", BUDGET)
    budget_s = w_c - 1.0
    result = run(topology, monitor_s=BUDGET.target_s(DEFAULT_INSTALL) - budget_s)
    plan = result.stats.plan
    assert plan.level == "over_budget"
    assert plan.excluded, "d 는 늘 하나 이상 뺀다"
    assert plan.planned_s <= budget_s
    over = [w for w in windows(result).values() if w.get("over_budget")]
    assert over
    assert contract_problems(result, AT, topology) == []


# ─────────────────────────────────────────────── CLI — 설치 값 · 층 조합이 계획에 닿는다(E24 · E16 의 배선)


def test_the_install_options_reach_the_budget_written_in_the_document(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--install-timeout-seconds` · `--install-memory-mb`(상태 함수가 템플릿 값을 넘긴다) → `utilization_plan.budget_seconds` · 기본 = 템플릿 기본값."""
    installs: list[Install] = []
    real = cli.compute_utilization

    def spy(*args: Any, **kwargs: Any) -> U.UtilizationResult:
        installs.append(kwargs["install"])
        return real(*args, **kwargs)

    monkeypatch.setattr(cli, "compute_utilization", spy)
    rc, out = util_world.observe(tmp_path / "default", util_world.AT)
    assert rc == 0
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["utilization_plan"] == {
        "budget_seconds": 97.5,
        "level": "normal",
        "round_cycles": 12,
    }
    assert ORACLE.errors(doc) == []
    printed = capsys.readouterr().out
    assert "사용량 단계 normal(한 바퀴 12주기 · 예산 97.5초" in printed
    assert "긴 칸 새로 7/84 · 계산 중 77" in printed
    rc, out = util_world.observe(
        tmp_path / "small",
        util_world.AT,
        extra=("--install-timeout-seconds", "120", "--install-memory-mb", "1024"),
    )
    assert rc == 0
    assert (
        json.loads(out.read_text(encoding="utf-8"))["utilization_plan"][
            "budget_seconds"
        ]
        == 22.5
    )
    # 메모리는 예산이 아니라 점당 시간(CPU 몫)을 정한다 — 문서의 숫자로는 안 보이므로 엔진에 넘긴 값을 잰다
    assert installs == [DEFAULT_INSTALL, Install(timeout_s=120, memory_mb=1024)]


@pytest.mark.parametrize("flag", ["--install-timeout-seconds", "--install-memory-mb"])
@pytest.mark.parametrize("value", ["0", "-5", "abc"])
def test_the_install_options_take_only_positive_integers(flag: str, value: str) -> None:
    with pytest.raises(SystemExit) as stop:
        cli.build_parser().parse_args(
            ["observe", "--topology", "t.json", "--out", "o.json", flag, value]
        )
    assert stop.value.code == 2


def test_the_monitor_estimate_follows_the_metric_layer_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[bool] = []
    real = cli.monitor_estimate

    def spy(topology: dict[str, Any], *, metric: bool) -> float:
        seen.append(metric)
        return real(topology, metric=metric)

    monkeypatch.setattr(cli, "monitor_estimate", spy)
    monkeypatch.setattr(cli, "read_metrics", lambda *_a, **_k: MetricLayer.off())
    assert util_world.observe(tmp_path / "off", util_world.AT)[0] == 0
    assert (
        util_world.observe(tmp_path / "on", util_world.AT, extra=("--metrics",))[0] == 0
    )
    assert seen == [False, True]


# ─────────────────────────────────────────────── 엔진이 내는 모양 = 계약(계획 §10 · 손으로 쓴 픽스처와 갈라지지 않게)


def _state_world(at: str) -> tuple[dict[str, Any], Any]:
    topology = util_world.structure()
    scope = Scope(
        account_ids=(ACCOUNT,),
        regions=(REGION,),
        resource_types=OBSERVED_RESOURCE_TYPES,
    )
    return topology, collect(
        scope, factory(FakeAws()), clock=lambda: at, with_state=True
    )


def test_the_engine_produces_every_budget_state_inside_the_contract() -> None:
    """가짜 계정 전체(수집기 출력)로 한 바퀴 + 낮은 단계들 + 읽기 실패 + 한도 차례를 돌려 **관측 문서 전체**가 스키마 · 오라클을 지킨다 ·
    픽스처 묶음이 싣는 새 상태(`BUDGET_AXES`)를 엔진이 직접 낸다 — 빠진 것은 PR-4(마감 · 사용량 실패) 몫뿐이다."""
    topology = util_world.structure()
    quotas = FakeServiceQuotas(defaults=_defaults())
    make = synthetic_factory(CallLog(), quotas)
    docs: list[dict[str, Any]] = []
    previous: dict[str, Any] | None = None

    def cycle(
        minutes: float, *, cw: Any = None, monitor_s: float | None = None
    ) -> U.UtilizationResult:
        nonlocal previous
        at = later(minutes)
        topo, state = _state_world(at)
        metric = (
            make
            if cw is None
            else (lambda a, r, s: quotas if s == "service-quotas" else cw)
        )
        result = compute_utilization(
            topo,
            state,
            metric_factory=metric,
            quota_factory=make,
            at=at,
            previous=previous,
            monitor_s=monitor_s,
        )
        document, dropped = build_observation(
            state,
            topology=topo,
            observed_at=at,
            tool_version="test",
            utilization=result.items,
            utilization_plan=result.plan_doc,
        )
        assert dropped == []
        assert ORACLE.errors(document) == [], ORACLE.errors(document)[:3]
        assert contract_problems(result, at, topo) == []
        assert not ORACLE.utilization_layer_mismatch(document)
        docs.append(document)
        previous = document
        return result

    first = cycle(0)
    assert first.stats.pending > 0 and first.stats.quota_read == 12
    # 1주 읽기 거절 — 이월 없는 조각 칸 = 그 창만 못 읽음
    failing = FailingReads(
        synthetic_factory(CallLog(), quotas)(ACCOUNT, REGION, "cloudwatch"),
        7,
        THROTTLED,
    )
    second = cycle(5, cw=failing)
    assert second.stats.window_unread >= 1, "전제: 조각에 이월 없는 1주 칸이 있었다"
    for k in range(2, 14):
        cycle(5 * k)
    assert docs[-1]["utilization"] and all(
        "pending" not in w
        for i in docs[-1]["utilization"]
        for m in i["measures"]
        for w in m.get("windows", [])
    ), "한 바퀴 뒤 「계산 중」 0"
    refreshed = cycle(70, cw=failing)
    assert refreshed.stats.refresh_unread >= 1, (
        "전제: 조각에 이월 값 있는 1주 칸이 있었다"
    )
    # 낮은 단계들 — 같은 구조 · 예산만 줄인다
    normal = plan_cycle(plan_rates(topology), [], previous, later(75), monitor_s=0.0)
    target = BUDGET.target_s(DEFAULT_INSTALL)
    coarse_seen = False
    for k in range(12):
        result = cycle(75 + 5 * k, monitor_s=target - (normal.planned_s - 1e-6))
        assert result.plan_doc["level"] == "week_coarse"
        coarse_seen |= any(
            w.get("coarsened")
            for i in docs[-1]["utilization"]
            for m in i["measures"]
            for w in m.get("windows", [])
        )
        if coarse_seen:
            break
    assert coarse_seen, "전제: b 단계에서 이번 조각의 1주 칸을 굵혔다"
    b = plan_cycle(
        plan_rates(topology),
        [],
        previous,
        later(140),
        monitor_s=target - (normal.planned_s - 1e-6),
    )
    assert b.level == "week_coarse"
    assert (
        cycle(140, monitor_s=target - (b.planned_s - 1e-6)).plan_doc["level"]
        == "round_stretched"
    )
    assert cycle(145, monitor_s=target - 1.0).plan_doc["level"] == "over_budget"
    # 한도 확인 중 — 키가 12 를 넘는 구조(세 곳)에서 남는 예산이 최소일 때
    regions = REGIONS20[:3]
    counts_only = world([n for r in regions for n in count_place(r)], regions=regions)
    pending = run(
        counts_only, quotas=FakeServiceQuotas(defaults=_defaults()), monitor_s=149.0
    )
    assert pending.stats.quota_pending == 15
    assert contract_problems(pending, AT, counts_only) == []
    docs.append(as_previous(pending, AT))
    missing = ORACLE.budget_axes_missing(docs)
    assert missing == sorted(PR4_AXES), missing
    assert {a for a in ORACLE.budget_axes(docs) if a.startswith("level:")} == {
        f"level:{lv}" for lv in LEVELS
    }
