"""불변식 ② — 같은 입력 스냅샷 → 바이트 동일 산출물.

`run.collected_at` 만 예외이므로, 시각이 다른 두 실행은 **원문 바이트는 달라야 하고**
`digest_excluding_collected_at` 은 같아야 한다. 둘 중 하나만 재면 절반이 미측정이다.
"""

from __future__ import annotations

import copy
import json
import re
import time
from typing import Any

from fakes import (
    ACCOUNT,
    PARTNER,
    REGION,
    SUBNETS,
    VPCS,
    FakeEc2,
    client_error,
    factory,
)
from nettopo.collect import collect
from nettopo.model import Scope
from nettopo.serialize import content_digest, digest_excluding_collected_at, to_json

SCOPE = Scope(
    account_ids=(ACCOUNT,), regions=(REGION,), resource_types=("vpc", "subnet")
)
# 쌍이 4개여야 「완료 순서 ≠ 요청 순서」를 만들 수 있다(쌍 하나는 스레드를 쓰지 않는다).
PAIR_SCOPE = Scope(
    account_ids=(ACCOUNT, PARTNER),
    regions=(REGION, "us-west-2"),
    resource_types=("vpc", "subnet"),
)
FIXED_CLOCK = "2026-01-02T03:04:05Z"


def run(*, vpcs=None, subnets=None, clock=FIXED_CLOCK) -> str:
    client = FakeEc2(vpcs=vpcs, subnets=subnets)
    return to_json(collect(SCOPE, factory(client), clock=lambda: clock))


def test_two_runs_are_byte_identical():
    assert run() == run()


def test_input_order_does_not_change_output():
    """AWS 응답 순서는 보장되지 않는다. 정렬이 코드에 없으면 여기서 깨진다."""
    forward = run()
    reversed_input = run(vpcs=list(reversed(VPCS)), subnets=list(reversed(SUBNETS)))
    assert forward == reversed_input


def test_tag_order_does_not_change_output():
    shuffled = copy.deepcopy(VPCS)
    for vpc in shuffled:
        vpc["Tags"] = list(reversed(vpc.get("Tags", [])))
    assert run() == run(vpcs=shuffled)


def test_only_collected_at_differs_between_runs():
    early = run(clock="2026-01-02T03:04:05Z")
    late = run(clock="2026-03-04T05:06:07Z")
    assert early != late, "collected_at 이 산출물에 들어가지 않았다"
    assert digest_excluding_collected_at(early) == digest_excluding_collected_at(late)


def test_digest_detects_a_real_content_change():
    """위 해시가 상수 함수가 아님을 보이는 대조군."""
    changed = copy.deepcopy(VPCS)
    changed[0]["CidrBlockAssociationSet"] = [{"CidrBlock": "10.99.0.0/16"}]
    assert digest_excluding_collected_at(run()) != digest_excluding_collected_at(
        run(vpcs=changed)
    )


def test_volatile_fields_are_not_collected():
    """`AvailableIpAddressCount` 는 초 단위로 변한다 — 담으면 결정론이 조용히 깨진다."""
    baseline = run()
    drifted = copy.deepcopy(SUBNETS)
    for subnet in drifted:
        subnet["AvailableIpAddressCount"] = subnet["AvailableIpAddressCount"] - 7
    assert baseline == run(subnets=drifted)


def _pairs_of(scope: Scope) -> list[tuple[str, str]]:
    return [(a, r) for a in scope.account_ids for r in scope.regions]


def test_pair_order_survives_pairs_finishing_out_of_order():
    """🔴 쌍을 **동시에** 부르므로 완료 순서는 네트워크 지연이 정한다 — 조립은 그것을 보면 안 된다.

    사람이 보는 결과: 같은 계정·같은 리전을 두 번 수집했는데 산출물 바이트가 달라진다. 그러면
    「무엇이 바뀌었나」(ADR 0004 D4 의 변경 이력)가 **매번 전부 바뀌었다**고 말하고 화면의 이력
    목록이 쓰레기로 찬다. 여기서는 **첫 쌍을 가장 느리게** 만들어 완료 순서를 뒤집는다.
    """
    pairs = _pairs_of(PAIR_SCOPE)
    assert len(pairs) == 4
    # 첫 쌍 0.24s … 마지막 쌍 0.06s → 완료 순서는 요청 순서의 역이다.
    delay = {pair: 0.06 * (len(pairs) - i) for i, pair in enumerate(pairs)}

    def slow(account_id: str, region: str, service: str) -> Any:
        time.sleep(delay[(account_id, region)])
        return FakeEc2()

    def quick(account_id: str, region: str, service: str) -> Any:
        return FakeEc2()

    slow_run = to_json(collect(PAIR_SCOPE, slow, clock=lambda: FIXED_CLOCK))
    quick_run = to_json(collect(PAIR_SCOPE, quick, clock=lambda: FIXED_CLOCK))
    assert slow_run == quick_run

    # 바이트가 같아도 「어느 순서로 적혔나」를 따로 말해 둔다 — FAIL 메시지가 읽히도록.
    seen: list[tuple[str, str]] = []
    for entry in collect(PAIR_SCOPE, slow, clock=lambda: FIXED_CLOCK).coverage:
        key = (entry.account_id, entry.region or "")
        if key not in seen:
            seen.append(key)
    assert seen == pairs


def test_pagination_is_merged():
    """가짜 클라이언트는 응답을 2장으로 쪼갠다 — 병합을 빼먹으면 개수가 준다."""
    document = collect(
        SCOPE, factory(FakeEc2()), clock=lambda: FIXED_CLOCK
    ).to_document()
    counts = {c["resource_type"]: c["item_count"] for c in document["coverage"]}
    assert counts == {"vpc": len(VPCS), "subnet": len(SUBNETS)}


def test_content_digest_is_written_and_ignores_only_the_collection_time():
    """관측 문서가 짝을 맞추는 값(`run.content_digest`)은 **내용이 같으면 같아야** 한다.

    다르면 사람이 보는 결과: 내용이 같은 매시 재수집마다 화면이 「구조가 바뀌었다 — 새 파일을
    받아라」를 띄운다(실측 2026-09-27: 연속 4회 수집이 `run` 밖 바이트 동일).
    """
    early = json.loads(run(clock="2026-01-02T03:04:05Z"))
    late = json.loads(run(clock="2026-03-04T05:06:07Z"))
    assert early["run"]["collected_at"] != late["run"]["collected_at"]
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", early["run"]["content_digest"])
    assert early["run"]["content_digest"] == late["run"]["content_digest"]
    # 적힌 값이 곧 다시 잰 값이다(지문 자신을 빼고 잰다 — 넣으면 자기 참조로 영영 안 맞는다).
    assert content_digest(early) == early["run"]["content_digest"]


def test_content_digest_ignores_what_could_not_be_read_when_the_picture_is_the_same():
    """#32 리뷰 2 (2026-09-28) — 못 읽은 것은 **구성 변경이 아니다**.

    다르면 사람이 보는 결과: 매시 재수집 한 번이 빈 자원 종류에서 AccessDenied·스로틀을 맞으면(불변식 ④ 의
    정상 경로) 카드·선은 그대로인데 실시간 화면이 「구성이 바뀌었다 — 파일을 다시 받아라」를 띄우고 상태를
    내린다. 다음 회차에 읽히면 또 띄운다.
    """

    def once(errors=None) -> dict:
        client = FakeEc2(subnets=[], errors=errors)
        return json.loads(
            to_json(collect(SCOPE, factory(client), clock=lambda: FIXED_CLOCK))
        )

    clean = once()
    denied = once({"describe_subnets": client_error("AccessDenied", "DescribeSubnets")})
    # 전제: 카드·선은 같고 읽기 결과만 다르다 — 아니면 이 테스트는 아무것도 재지 않는다.
    assert (clean["nodes"], clean["edges"]) == (denied["nodes"], denied["edges"])
    assert clean["coverage"] != denied["coverage"]
    assert clean["run"]["content_digest"] == denied["run"]["content_digest"]


def test_content_digest_changes_when_the_network_changes():
    """대조군 — 지문이 상수면 서브넷이 생겨도 화면이 옛 구조에 새 상태를 겹쳐 그린다."""
    changed = copy.deepcopy(VPCS)
    changed[0]["CidrBlockAssociationSet"] = [{"CidrBlock": "10.99.0.0/16"}]
    assert (
        json.loads(run())["run"]["content_digest"]
        != json.loads(run(vpcs=changed))["run"]["content_digest"]
    )


# ─────────────────────────────────────────────── 관측 쪽 — 사용량을 켠 `observe`(계획 §12 ①② · E18 · 관측 1.19.0)
# 🔴 관측 문서는 `run.observed_at` 하나만 시계에 기댄다(불변식 ②) — 같은 관측 시각 · 같은 구조 · 같은 직전 문서 · 같은 지표 응답이면
#    바이트가 같다. 사용량의 계획(단계 · 긴 칸 조각 · 한도 차례)도 이 입력만의 함수다(ADR 0011 D8 — 시계를 보지 않는다).
#    마감(끊긴 자리 k · PR-4)은 아직 없다 — 마감을 주지 않는 실행이 곧 「끊기지 않는 실행」이다.

UTIL_AT = ("2026-10-04T12:00:30Z", "2026-10-04T12:05:30Z")


def _two_cycles(workdir, topology=None) -> bytes:
    """처음 켠 주기 → 다음 주기(직전 문서 = 앞 주기 산출물). 둘째 주기의 바이트 — 이월 · 조각 · 한도 차례가 다 선다."""
    import util_world

    rc, first = util_world.observe(workdir, UTIL_AT[0], topology=topology)
    assert rc == 0
    rc, second = util_world.observe(workdir, UTIL_AT[1], previous=first)
    assert rc == 0
    return second.read_bytes()


def test_observe_with_utilization_is_byte_identical_twice(tmp_path):
    """① 사용량 켬 `observe` 두 번(같은 입력) = 같은 바이트 — 그리고 그 문서에 계획이 실제로 실렸다(빈 사용량이면 미측정)."""
    one = _two_cycles(tmp_path / "a")
    two = _two_cycles(tmp_path / "b")
    assert one == two
    doc = json.loads(one)
    assert doc["utilization_plan"]["level"] == "normal"
    kinds = {
        key
        for i in doc["utilization"]
        for m in i["measures"]
        for w in m.get("windows", [])
        for key in ("pending", "computed_at")
        if key in w
    }
    assert kinds == {"pending", "computed_at"}, (
        "전제: 계산된 창과 계산 중 창이 둘 다 있다"
    )


def test_observe_with_utilization_does_not_depend_on_node_order(tmp_path):
    """② 구조 문서의 노드 순서를 뒤집어도 같은 바이트(계획 · 조각 · 한도 순서가 입력 순서에 기대지 않는다)."""
    import util_world

    topology = util_world.structure()
    flipped = {**topology, "nodes": list(reversed(topology["nodes"]))}
    assert _two_cycles(tmp_path / "a", topology) == _two_cycles(tmp_path / "b", flipped)


def test_observe_with_utilization_is_byte_identical_across_hash_seeds(tmp_path):
    """E18 — **프로세스를 갈라** 잰다(독립 검토): `PYTHONHASHSEED` 가 다른 하위 프로세스 둘의 바이트가 같다.

    한 프로세스 안에서 두 번 돌리면 문자열 해시 순서에 기대는 누수(집합을 그대로 돌며 산출물을 만드는 코드)를 원리적으로 못 잡는다 —
    문자열 해시가 프로세스마다 다르기 때문이다. 앞 주기는 이 프로세스에서 · 둘째 주기를 씨앗 0 · 1 로 따로 돌린다.
    """
    import os
    import subprocess
    import sys
    from pathlib import Path

    import util_world

    rc, first = util_world.observe(tmp_path / "base", UTIL_AT[0])
    assert rc == 0
    script = Path(util_world.__file__)
    probe = "print(hash('nettopo-utilization'))"
    outs: list[bytes] = []
    hashes: list[str] = []
    for seed in ("0", "1"):
        env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONDONTWRITEBYTECODE": "1"}
        hashes.append(
            subprocess.run(
                [sys.executable, "-c", probe],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        )
        work = tmp_path / f"seed{seed}"
        done = subprocess.run(
            [sys.executable, str(script), str(work), UTIL_AT[1], str(first)],
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stderr[-2000:]
        outs.append(Path(done.stdout.strip().splitlines()[-1]).read_bytes())
    assert hashes[0] != hashes[1], "전제: 두 프로세스의 문자열 해시가 실제로 다르다"
    assert outs[0] == outs[1]
    assert json.loads(outs[0])["utilization_plan"], "전제: 사용량을 켠 문서다"


def test_carrying_across_a_break_is_byte_identical_across_hash_seeds(tmp_path):
    """D13 · E18 — 다시 켠 첫 주기(직전 문서 = 사용량 끈 문서 · `--utilization-previous` = 사용량을 실은 마지막 문서)를 씨앗 0 · 1 하위 프로세스로
    돌려도 바이트가 같고, 이 프로세스에서 돈 바이트와도 같다(같은 입력 → 같은 바이트 · 고르는 규칙은 문서의 관측 시각만 본다)."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    import util_world

    work = tmp_path / "base"
    rc, on = util_world.observe(work, UTIL_AT[0])
    assert rc == 0
    rc, kept = util_world.observe(work, UTIL_AT[1], previous=on)
    assert rc == 0
    rc, off = util_world.observe(
        work, "2026-10-04T12:10:30Z", previous=kept, utilization=False
    )
    assert rc == 0
    back = "2026-10-04T18:05:30Z"
    extra = ("--utilization-previous", str(kept))
    rc, mine = util_world.observe(tmp_path / "mine", back, previous=off, extra=extra)
    assert rc == 0
    script = Path(util_world.__file__)
    outs: list[bytes] = []
    for seed in ("0", "1"):
        env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONDONTWRITEBYTECODE": "1"}
        done = subprocess.run(
            [sys.executable, str(script), str(tmp_path / f"s{seed}"), back, str(off)]
            + ["--", *extra],
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stderr[-2000:]
        outs.append(Path(done.stdout.strip().splitlines()[-1]).read_bytes())
    assert outs[0] == outs[1] == mine.read_bytes()
    doc = json.loads(outs[0])
    carried = [
        w
        for i in doc["utilization"]
        for m in i["measures"]
        for w in m.get("windows", [])
        if w["minutes"] >= 10080 and w.get("computed_at") == UTIL_AT[0]
    ]
    assert carried, "전제: 사본에서 이어받은 긴 칸이 있다(처음 켠 주기의 조각)"


def test_the_cycle_plan_holds_no_sets():
    """E18 — 계획(`CyclePlan`)에 집합 필드가 없다: 정렬된 튜플만 돈다(집합을 그대로 돌며 단위 · 조각을 만들면 해시 씨앗에 기댄다)."""
    from dataclasses import fields

    import util_world

    from nettopo.utilization import plan_counts, plan_cycle, plan_rates

    topology = util_world.structure()
    plan = plan_cycle(
        plan_rates(topology),
        plan_counts(topology, None),
        None,
        UTIL_AT[0],
        monitor_s=60.0,
    )

    def no_sets(value) -> bool:
        if isinstance(value, (set, frozenset, dict)):
            return False
        if isinstance(value, tuple):
            return all(no_sets(v) for v in value)
        return True

    for f in fields(plan):
        assert no_sets(getattr(plan, f.name)), f.name
    assert plan.included and plan.long_slice and plan.units and plan.quota_read
