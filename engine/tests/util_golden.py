"""사용률 계산의 황금 파일(계획 `docs/plans/utilization-budget-plan.md` §11.2 E10 · PR-1).

PR-1 은 계산을 빠르게·작게 바꾸지만 **결과 바이트는 하나도 바꾸지 않는다**(계약·결과 0 변화). 그 약속을 재는 방법:
PR-1 **전** 코드로 아래 시나리오를 돌린 산출을 `golden/` 에 적어 두고, 지금 코드의 산출이 그 바이트와 같은지 본다
(`test_utilization.py::test_outputs_match_the_pre_pr1_golden_files`).

    python engine/tests/util_golden.py --write     # 🔴 PR-1 전 코드에서만 — 지금 코드로 다시 쓰면 대조가 사라진다

시나리오 두 갈래:

- **픽스처** — `fixtures/*.json`(구조 문서) · 가짜 계정 수집기 출력에 결정론 가짜 계열(`SyntheticCloudWatch` — 계열 이름의
  sha256 으로 나이 · 밀도 · 값을 정한다)을 붙인다. 모든 수집 종류 · 단위(60 · 300 · 3600) · 젊은 계열 · 빈 계열 · 같은 최댓값.
- **경계** — 응답을 일부러 거칠게(`RawCloudWatch`): 창 시작·끝에 정확히 걸친 점 · 창 밖 점 · 순서 뒤섞임 · 장 사이 중복 시각 ·
  소수 초 · 문자열·다른 시간대·시간대 없는 시각 · 같은 값 동점(-0.0 포함) · NaN · 무한대 · 값/시각 개수 어긋남 · 두 엔진 칸 ·
  같은 계열을 쓰는 측정 둘(E10b) · 이월 · 곳 하나의 클라이언트 실패.

호출 기록은 **첫 장 요청만** 적는다(곳 · 창 · 단위 · 질의 수) — 같은 호출 수(§6.1 「자르는 규칙 그대로」)를 잰다. 다음 장
(`NextToken`) 수는 묶음 안 계열의 점 수에 따라 달라질 수 있어(묶음 구성이 측정 순서로 바뀐다) 적지 않는다. 질의 전체는
(계열, 창, 단위) 정렬 목록으로 적는다 — 같은 계열을 두 번 묻거나 빠뜨리면 걸린다.

🔴 값은 5만 미만이다 — 합·속도가 12자리 정수가 되면 계정ID 검사(`scripts/check_no_account_ids.py`)에 걸린다.
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
GOLDEN_DIR = HERE / "golden"
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from fakes import (  # noqa: E402 — 위 경로를 넣은 뒤에 임포트한다(스크립트로도 돈다)
    ACCOUNT,
    REGION,
    FakeAws,
    FakeServiceQuotas,
    client_error,
    factory,
)
from nettopo.collect import SUPPORTED_RESOURCE_TYPES, collect  # noqa: E402
from nettopo.model import Scope, Snapshot  # noqa: E402
from nettopo.observe import OBSERVED_RESOURCE_TYPES  # noqa: E402
from nettopo.utilization import BUDGET, Budget, compute_utilization  # noqa: E402

# 🔁 PR-3(계획 §11.5 G-T) — 긴 칸은 이제 늘 나눠서 계산한다(D9). 황금 파일(PR-1 **전** 코드의 「전부 계산」)과 같은 일을 시키려면 한 바퀴 =
#    1주기(조각 = 긴 칸 전부)로 돈다 — 대조하는 것은 그대로 **접기 · 묶기**(같은 창 값 · 같은 질의 · 같은 호출)다. 나눠서 계산하기 ·
#    사다리 · 한도 차례는 `test_utilization_budget.py` 가 잰다. 🔴 제품의 계획은 늘 나눠서다 — 이 예산은 시험만 쓴다(계수는 CLI 로 열지 않는다).
FULL = replace(BUDGET, round_cycles=1, round_cycles_stretched=1)

AT = "2026-10-04T12:00:30Z"
# 단위마다 창 끝이 다르게 떨어지는 시각(60 → 12:07 · 300 → 12:05 · 3600 → 12:00)
AT_SKEW = "2026-10-04T12:07:45Z"
STRUCTURE_AT = "2026-10-04T11:00:00Z"
MASK64 = (1 << 64) - 1
UTC = timezone.utc


# ─────────────────────────────────────────────── 결정론 난수(플랫폼·해시 씨앗 무관)


def _seed(text: str) -> int:
    return int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:8], "big")


def _mix(seed: int, x: int) -> int:
    """splitmix64 — 정수 연산만(파이썬 `hash()` · `random` 을 쓰지 않는다)."""
    z = (seed + (x + 1) * 0x9E3779B97F4A7C15) & MASK64
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & MASK64
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & MASK64
    return z ^ (z >> 31)


def _query_key(account: str, region: str, query: dict[str, Any]) -> str:
    stat = query["MetricStat"]
    metric = stat["Metric"]
    dims = ",".join(
        f"{n}={v}"
        for n, v in sorted((d["Name"], d["Value"]) for d in metric["Dimensions"])
    )
    return "|".join(
        (account, region, metric["Namespace"], metric["MetricName"], stat["Stat"], dims)
    )


class CallLog:
    """첫 장 요청(곳 · 창 · 단위 · 질의 수)과 질의 전체(계열 · 창 · 단위)를 적는다."""

    def __init__(self) -> None:
        self.calls: list[list[Any]] = []
        self.queries: list[str] = []

    def record(self, account: str, region: str, kwargs: dict[str, Any]) -> None:
        if kwargs.get("NextToken"):
            return
        start = kwargs["StartTime"].strftime("%Y-%m-%dT%H:%M:%SZ")
        end = kwargs["EndTime"].strftime("%Y-%m-%dT%H:%M:%SZ")
        queries = kwargs["MetricDataQueries"]
        periods = sorted({int(q["MetricStat"]["Period"]) for q in queries})
        self.calls.append([account, region, start, end, periods, len(queries)])
        for q in queries:
            self.queries.append(
                f"{_query_key(account, region, q)}|{q['MetricStat']['Period']}|{start}|{end}"
            )

    def doc(self) -> dict[str, Any]:
        """🔴 계산을 **마친 뒤에** 부른다 — 그 전에 부르면 빈 기록이 실린다."""
        return {"calls": list(self.calls), "queries": sorted(self.queries)}


# ─────────────────────────────────────────────── 가짜 계열 — 결정론 · 밀도·나이·값이 계열마다 다르다

# (나이 초, 무게) — 0 = 점 없음. 긴 나이는 드물게(점이 많아 시험이 느려진다).
_AGES = (
    (0, 2),
    (2 * 3600, 3),
    (30 * 3600, 3),
    (4 * 86400, 2),
    (9 * 86400, 1),
    (35 * 86400, 1),
    (95 * 86400, 1),
)
# 256 분의 밀도 — 256 = 모든 단위
_DENSITIES = (256, 256, 200, 64, 9, 1)


def _pick(choices: tuple[tuple[int, int], ...], r: int) -> int:
    total = sum(w for _v, w in choices)
    r %= total
    for value, weight in choices:
        if r < weight:
            return value
        r -= weight
    raise AssertionError("도달하지 않는다")


class SyntheticCloudWatch:
    """아무 계열이나 묻는 단위대로 점을 지어 준다 — 단위 시작 = `StartTime + k × Period`(실제처럼 창 안만 · 오름차순).

    계열마다 sha256 씨앗으로 나이(그보다 오래된 단위는 없다) · 밀도(빈 단위) · 값의 모양(정수 · 소수 · 0 · 같은 최댓값)을
    정한다. 같은 계열 · 같은 단위 시작이면 어느 창에서 물어도 같은 값이다.
    """

    def __init__(self, account: str, region: str, log: CallLog) -> None:
        self._account = account
        self._region = region
        self._log = log

    def get_metric_data(self, **kwargs: Any) -> dict[str, Any]:
        self._log.record(self._account, self._region, kwargs)
        start = int(kwargs["StartTime"].timestamp())
        end = int(kwargs["EndTime"].timestamp())
        results = []
        for query in kwargs["MetricDataQueries"]:
            period = int(query["MetricStat"]["Period"])
            seed = _seed(_query_key(self._account, self._region, query))
            age = _pick(_AGES, _mix(seed, -1))
            density = _DENSITIES[_mix(seed, -2) % len(_DENSITIES)]
            shape = _mix(seed, -3) % 4
            stamps: list[datetime] = []
            values: list[float] = []
            first = end - age
            t = start
            if first > start:
                t = start + -(-(first - start) // period) * period
            while t < end:
                r = _mix(seed, t)
                if (r & 0xFF) < density:
                    raw = (r >> 8) % 50_000
                    if shape == 0:
                        value = float(raw)
                    elif shape == 1:
                        value = raw / 7.0
                    elif shape == 2:
                        value = (
                            0.0 if raw % 3 else float(raw % 40)
                        )  # 0 이 많고 같은 최댓값이 여러 번
                    else:
                        value = float(raw % 5) * 1234.5
                    stamps.append(datetime.fromtimestamp(t, UTC))
                    values.append(value)
                t += period
            results.append(
                {
                    "Id": query["Id"],
                    "StatusCode": "Complete",
                    "Timestamps": stamps,
                    "Values": values,
                }
            )
        return {"MetricDataResults": results, "Messages": []}


def synthetic_factory(
    log: CallLog,
    quotas: FakeServiceQuotas,
    *,
    fail: dict[tuple[str, str], Exception] | None = None,
) -> Callable[[str, str, str], Any]:
    def make(account_id: str, region: str, service: str) -> Any:
        if service == "service-quotas":
            return quotas
        assert service == "cloudwatch", service
        if fail and (account_id, region) in fail:
            raise fail[(account_id, region)]
        return SyntheticCloudWatch(account_id, region, log)

    return make


# ─────────────────────────────────────────────── 거친 응답 — 창을 무시하고 준 점을 그대로(엔진의 거르기를 잰다)


class RawCloudWatch:
    """계열 키(`_query_key`) → `[(시각 원소, 값)]` 를 **묻는 창·단위와 무관하게** 그대로 준다.

    `page_size` 를 주면 (질의, 점) 을 펼친 순서대로 그 수씩 끊고 `NextToken` 을 준다(장 사이 중복 시각이 생긴다).
    `mismatch` 계열은 장마다 시각을 하나 더 붙인다(값/시각 개수 어긋남 = 못 읽음).
    """

    def __init__(
        self,
        account: str,
        region: str,
        log: CallLog,
        raw: dict[str, list[tuple[Any, Any]]],
        *,
        page_size: int | None = None,
        mismatch: frozenset[str] = frozenset(),
    ) -> None:
        self._account = account
        self._region = region
        self._log = log
        self._raw = raw
        self._page_size = page_size
        self._mismatch = mismatch

    def get_metric_data(self, **kwargs: Any) -> dict[str, Any]:
        self._log.record(self._account, self._region, kwargs)
        flat: list[tuple[str, Any, Any]] = []
        keys: dict[str, str] = {}
        for query in kwargs["MetricDataQueries"]:
            key = _query_key(self._account, self._region, query)
            keys[query["Id"]] = key
            for stamp, value in self._raw.get(key, []):
                flat.append((query["Id"], stamp, value))
        offset = int(kwargs.get("NextToken") or 0)
        size = self._page_size or len(flat) or 1
        page = flat[offset : offset + size]
        results = {
            q["Id"]: {
                "Id": q["Id"],
                "StatusCode": "Complete",
                "Values": [],
                "Timestamps": [],
            }
            for q in kwargs["MetricDataQueries"]
        }
        for qid, stamp, value in page:
            results[qid]["Timestamps"].append(stamp)
            results[qid]["Values"].append(value)
        for qid, result in results.items():
            if keys[qid] in self._mismatch:
                result["Timestamps"].append(datetime(2026, 1, 1, tzinfo=UTC))
        response: dict[str, Any] = {
            "MetricDataResults": list(results.values()),
            "Messages": [],
        }
        if offset + size < len(flat):
            response["NextToken"] = str(offset + size)
        return response


# ─────────────────────────────────────────────── 구조


def _node(kind: str, native: str, *, account: str = ACCOUNT, region: str | None = REGION,
          parent: str | None = None, name: str | None = None, node_id: str | None = None,
          **attributes: Any) -> dict[str, Any]:  # fmt: skip
    return {
        "id": node_id or f"{kind}/{account}/{region}/{native}",
        "type": kind,
        "account_id": account,
        "region": region,
        "native_id": native,
        "arn": attributes.pop("arn", None),
        "name": name,
        "parent_id": parent,
        "attributes": attributes,
    }


def _edge(kind: str, source: str, target: str, **attributes: Any) -> dict[str, Any]:
    return {
        "id": f"{kind}:{source}->{target}",
        "type": kind,
        "source": source,
        "target": target,
        "attributes": attributes,
    }


TGW = "tgw-0aaa1111bbbb2222"
ATT = "tgw-attach-0aaa1111bbbb2222"
VPC = "vpc-0aaa1111bbbb2222"
NAT = "nat-0aaa1111bbbb2222"
ALB_DIM = "app/example-alb/0aaa1111bbbb2222"


def edge_topology() -> dict[str, Any]:
    """경계 시나리오의 구조 — 종류마다 하나씩(always · nonzero · events · level · 두 엔진 칸 · EC2 5분 · 같은 계열 둘)."""
    vpc = _node("vpc", VPC, cidr_blocks=["10.0.0.0/16"])
    subnets = [
        _node(
            "subnet",
            f"subnet-0aaa1111bbbb000{i}",
            parent=vpc["id"],
            availability_zone_id=az,
            availability_zone=f"us-east-1{'ab'[i]}",
            cidr_block=f"10.0.{i}.0/24",
        )
        for i, az in enumerate(("use1-az1", "use1-az2"))
    ]
    att = _node(
        "transit_gateway_attachment",
        ATT,
        state="available",
        resource_type="vpc",
        resource_id=VPC,
        transit_gateway_id=TGW,
    )
    nat = _node("nat_gateway", NAT, state="available")
    # 같은 NAT 를 가리키는 두 번째 노드(같은 계열을 쓰는 측정 둘 — E10b · 실구조에서는 0건)
    twin = _node(
        "nat_gateway",
        NAT,
        state="available",
        node_id=f"nat_gateway/{ACCOUNT}/{REGION}/{NAT}-twin",
    )
    alb = _node(
        "load_balancer",
        "example-alb",
        arn=f"arn:aws:elasticloadbalancing:{REGION}:{ACCOUNT}:loadbalancer/{ALB_DIM}",
        load_balancer_type="application",
        state="active",
    )
    fw = _node(
        "network_firewall", "app-fw", subnet_ids=[s["native_id"] for s in subnets]
    )
    vif = _node(
        "direct_connect_virtual_interface",
        "dxvif-fg0aaa1111",
        state="available",
        connection_id="dxcon-fg0aaa1111",
    )
    ec2 = _node("ec2_instance", "i-0aaa1111bbbb2222", state="running")
    fn = _node("lambda_function", "orders-fn")
    db = _node("rds_db_instance", "orders-db")
    rt = _node(
        "route_table",
        "rtb-0aaa1111",
        parent=vpc["id"],
        ipv4_route_count=312,
        ipv6_route_count=0,
        propagated_route_count=3,
    )
    return {
        "nodes": [vpc, *subnets, att, nat, twin, alb, fw, vif, ec2, fn, db, rt],
        "edges": [_edge("attachment", att["id"], vpc["id"], state="available")],
    }


def _key(namespace: str, metric: str, stat: str, dims: dict[str, str],
         *, account: str = ACCOUNT, region: str = REGION) -> str:  # fmt: skip
    joined = ",".join(f"{n}={v}" for n, v in sorted(dims.items()))
    return "|".join((account, region, namespace, metric, stat, joined))


def _edge_raw(at: str) -> dict[str, list[tuple[Any, Any]]]:
    """경계 점 — 창 시작·끝·밖 · 소수 초 · 순서 · 중복 · 시각 모양 · 동점 · NaN/무한대."""
    end = datetime.fromisoformat(at.replace("Z", "+00:00"))
    raw_s = int(end.timestamp())
    s60 = datetime.fromtimestamp(raw_s - raw_s % 60, UTC)
    s300 = datetime.fromtimestamp(raw_s - raw_s % 300, UTC)
    us = timedelta(microseconds=1)
    minute = timedelta(minutes=1)
    kst = timezone(timedelta(hours=9))

    def iso(moment: datetime, suffix: str = "Z") -> str:
        text = moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")
        if moment.microsecond:
            text += f".{moment.microsecond:06d}"
        return text + suffix

    tgw = {"TransitGateway": TGW, "TransitGatewayAttachment": ATT}
    att_in_1 = [
        (s60, 9.0),  # 창 끝 = 넣지 않는다
        (s60 - minute, 4.0),
        (s60 - timedelta(minutes=15), 7.0),  # 15분 창 시작 = 넣는다
        (s60 - timedelta(minutes=15) - us, 30.0),  # 15분 창 바로 앞(소수 초)
        (s60 - timedelta(seconds=0.5), 2.5),  # 끝 0.5초 전(소수 초)
        (s60 + minute, 99.0),  # 미래
        (s60 - timedelta(hours=24), 11.0),  # 24시간 창 시작
        (s60 - timedelta(hours=24, minutes=1), 12.0),
        (s60 - timedelta(days=7), 13.0),  # 1주 창 시작
        (s60 - timedelta(days=7) - us, 14.0),
        (s60 - timedelta(days=30), 15.0),
        (s60 - timedelta(days=90) - timedelta(hours=1), 16.0),
        (s60 - timedelta(days=89, hours=23), 17.0),
    ]
    # 내림차순 + 같은 시각 두 번(나중 값이 남는다) · 같은 최댓값 셋(가장 이른 것) · -0.0 과 0.0
    att_out_1 = [
        (s60 - 2 * minute, 30.0),
        (s60 - 3 * minute, -0.0),
        (s60 - 4 * minute, 0.0),
        (s60 - 5 * minute, 30.0),
        (s60 - 5 * minute, 31.0),
        (s60 - 6 * minute, 31.0),
        (s60 - timedelta(hours=30), 31.0),
        (s60 - 2 * minute, 5.0),
    ]
    att_in_2 = [  # 시각 모양 — 문자열 Z · +09:00 문자열 · 다른 시간대 · 시간대 없음(버린다) · 읽을 수 없는 문자열(버린다)
        (iso(s60 - minute), 1.0),
        (iso(s60 - 2 * minute, "+00:00"), 2.0),
        ((s60 - 3 * minute).astimezone(kst).isoformat(), 3.0),
        ((s60 - 4 * minute).astimezone(kst), 4.0),
        ((s60 - 5 * minute).replace(tzinfo=None), 500.0),
        ("not-a-time", 600.0),
        (iso(s60 - 6 * minute + timedelta(milliseconds=250)), 6.0),
        (s60 - timedelta(days=2, seconds=0.75), 7.0),
    ]
    # 「항상 보낸다」 + 첫 점이 소수 초 → 덮은 시간의 내림
    att_out_2 = [
        (s60 - timedelta(hours=3, seconds=-0.4), 1.0),
        (s60 - timedelta(hours=2), 2.0),
        (s60 - minute, 0.0),
    ]
    packets = [(s60 - k * minute, float(k % 4)) for k in range(1, 40)]
    nat_dims = {"NatGatewayId": NAT}
    alb_dims = {"LoadBalancer": ALB_DIM}
    fw_dims = {"FirewallName": "app-fw"}
    vif_dims = {
        "ConnectionId": "dxcon-fg0aaa1111",
        "VirtualInterfaceId": "dxvif-fg0aaa1111",
    }
    ec2_dims = {"InstanceId": "i-0aaa1111bbbb2222"}
    nan, inf = float("nan"), float("inf")
    return {
        _key(
            "AWS/TransitGateway",
            "BytesIn",
            "Sum",
            {**tgw, "AvailabilityZone": "use1-az1"},
        ): att_in_1,
        _key(
            "AWS/TransitGateway",
            "BytesOut",
            "Sum",
            {**tgw, "AvailabilityZone": "use1-az1"},
        ): att_out_1,
        _key(
            "AWS/TransitGateway",
            "BytesIn",
            "Sum",
            {**tgw, "AvailabilityZone": "use1-az2"},
        ): att_in_2,
        _key(
            "AWS/TransitGateway",
            "BytesOut",
            "Sum",
            {**tgw, "AvailabilityZone": "use1-az2"},
        ): att_out_2,
        _key(
            "AWS/TransitGateway",
            "PacketsIn",
            "Sum",
            {**tgw, "AvailabilityZone": "use1-az1"},
        ): packets,
        _key(
            "AWS/TransitGateway",
            "PacketsOut",
            "Sum",
            {**tgw, "AvailabilityZone": "use1-az2"},
        ): packets[::-1],
        # NAT — 같은 계열을 쓰는 노드 둘(E10b)
        _key("AWS/NATGateway", "BytesInFromDestination", "Sum", nat_dims): att_out_1,
        _key("AWS/NATGateway", "BytesOutToDestination", "Sum", nat_dims): att_in_1,
        _key("AWS/NATGateway", "ErrorPortAllocation", "Sum", nat_dims): [
            (s60 - minute, 3.0),
            (s60 - timedelta(hours=5), 4.0),
            (s60, 100.0),
        ],
        # ALB — 「값이 있을 때만」 · NaN 이 섞인 창(가장 바빴던 단위를 고르는 길이 NaN 에서도 같아야 한다)
        _key("AWS/ApplicationELB", "ProcessedBytes", "Sum", alb_dims): [
            (s60 - minute, 10.0),
            (s60 - 2 * minute, nan),
            (s60 - 3 * minute, 10.0),
            (s60 - timedelta(hours=2), 3.0),
        ],
        # 개수 어긋남 — 이 계열은 못 읽음(그 측정만)
        _key("AWS/ApplicationELB", "RejectedConnectionCount", "Sum", alb_dims): [
            (s60 - minute, 1.0)
        ],
        # 방화벽 — 칸 하나에 엔진 둘(시각마다 큰 쪽 · 한쪽에만 있는 시각 · 같은 값)
        _key(
            "AWS/NetworkFirewall",
            "ReceivedBytes",
            "Sum",
            {**fw_dims, "AvailabilityZone": "us-east-1a", "Engine": "Stateless"},
        ): [
            (s60 - minute, 100.0),
            (s60 - 2 * minute, 5.0),
            (s60 - 3 * minute, 7.0),
        ],
        _key(
            "AWS/NetworkFirewall",
            "ReceivedBytes",
            "Sum",
            {**fw_dims, "AvailabilityZone": "us-east-1a", "Engine": "Stateful"},
        ): [
            (s60 - minute, 60.0),
            (s60 - 2 * minute, 9.0),
            (s60 - 4 * minute, 7.0),
            (s60 - 3 * minute, 7.0),
        ],
        _key(
            "AWS/NetworkFirewall",
            "ReceivedBytes",
            "Sum",
            {**fw_dims, "AvailabilityZone": "us-east-1b", "Engine": "Stateless"},
        ): [(s60 - timedelta(hours=26), 1.0)],
        # DX — 이미 속도(level) · 평균 = 점의 평균
        _key("AWS/DX", "VirtualInterfaceBpsEgress", "Average", vif_dims): [
            (s60 - k * minute, 40e3 if k % 30 == 0 else 10e3) for k in range(1, 200)
        ],
        _key("AWS/DX", "VirtualInterfaceBpsIngress", "Average", vif_dims): [
            (s60 - timedelta(days=3), inf),
            (s60 - minute, 1.0),
        ],
        # EC2 — 5분 단위(창 끝 = 5분 내림)
        _key("AWS/EC2", "NetworkIn", "Sum", ec2_dims): [
            (s300, 9.0),
            (s300 - timedelta(minutes=5), 3000.0),
            (s300 - timedelta(minutes=10), 3000.0),
            (s300 - timedelta(days=6), 1.0),
        ],
        _key("AWS/Lambda", "Invocations", "Sum", {"FunctionName": "orders-fn"}): [
            (s60 - 3 * minute, 4.0),
            (s60 - 2 * minute, 5.0),
            (s60 - 2 * minute, 6.0),
        ],
        _key(
            "AWS/RDS",
            "DatabaseConnections",
            "Maximum",
            {"DBInstanceIdentifier": "orders-db"},
        ): [(s60 - k * minute, float(k % 3)) for k in range(1, 20)],
    }


# ─────────────────────────────────────────────── 시나리오


def _defaults() -> dict[str, float]:
    from nettopo import utilization as module

    return {
        v[1]: float(v[2])
        for k, v in vars(module).items()
        if k.startswith("QUOTA_") and isinstance(v, tuple)
    }


def _run(
    topology: dict[str, Any],
    make: Callable[[str, str, str], Any],
    *,
    at: str = AT,
    snapshot: Snapshot | None = None,
    previous: dict[str, Any] | None = None,
    budget: Budget = FULL,
) -> list[dict[str, Any]]:
    result = compute_utilization(
        topology,
        snapshot,
        metric_factory=make,
        quota_factory=make,
        at=at,
        previous=previous,
        budget=budget,
    )
    # 전제 — 옛 코드와 같은 일: 평소 단계(1주 1분 · 굵힘 0) · 규모 초과 0 · 한도는 차례인 키를 전부 읽었다
    plan = result.stats.plan
    assert (plan.level, plan.excluded) == ("normal", ()), (plan.level, plan.excluded)
    assert len(plan.quota_read) == plan.quota_due, (plan.quota_read, plan.quota_due)
    return result.items


def normalize(doc: Any) -> Any:
    """대조의 정규형 — PR-3 이 일부러 바꾼 두 가지만 덜어 낸다(나머지 바이트는 황금 파일 그대로여야 한다).

    ① 한도를 읽은 시각(`limit_read_at` · 관측 1.19.0 — 하루 한 번 차례로 읽는 재료 · D11)은 PR-1 전에 없던 키다.
    ② 호출 기록(`calls`)의 **순서** — 실행 순서가 곳마다 [짧은 · 긴] 에서 [모든 곳의 짧은 묶음 → 한도 → 긴 칸 조각] 으로 바뀌었다(계획 §6.1
       🔴 실행 순서 — 끊긴 자리 k 의 뜻). 호출 하나하나(곳 · 창 · 단위 · 질의 수)와 그 수는 그대로다 → 정렬해 견준다.
    """
    if isinstance(doc, dict):
        return {
            k: (sorted(v) if k == "calls" else normalize(v))
            for k, v in doc.items()
            if k != "limit_read_at"
        }
    if isinstance(doc, list):
        return [normalize(v) for v in doc]
    return doc


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((ROOT / "fixtures" / name).read_text(encoding="utf-8"))


def _collector_world() -> tuple[dict[str, Any], Snapshot]:
    def snap(types: tuple[str, ...], at: str, state: bool) -> Snapshot:
        scope = Scope(account_ids=(ACCOUNT,), regions=(REGION,), resource_types=types)
        return collect(scope, factory(FakeAws()), clock=lambda: at, with_state=state)

    topology = snap(SUPPORTED_RESOURCE_TYPES, STRUCTURE_AT, False).to_document()
    return topology, snap(OBSERVED_RESOURCE_TYPES, AT, True)


FIXTURES = (
    "elb-followup-denied.json",
    "forwarding.json",
    "lb-targets.json",
    "minimal.json",
    "multi-account.json",
    "partial-failure.json",
    "peering.json",
    "relations.json",
)


def scenario_fixtures() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in FIXTURES:
        log = CallLog()
        items = _run(
            _fixture(name),
            synthetic_factory(log, FakeServiceQuotas(defaults=_defaults())),
        )
        out[name] = {**log.doc(), "items": items}
    return out


def scenario_collector() -> dict[str, Any]:
    topology, state = _collector_world()
    log = CallLog()
    quotas = FakeServiceQuotas(applied={"L-93826ACB": 1000.0}, defaults=_defaults())
    items = _run(topology, synthetic_factory(log, quotas), snapshot=state)
    return {**log.doc(), "items": items}


def scenario_collector_skewed() -> dict[str, Any]:
    """창 끝이 단위마다 다른 시각(60 · 300 · 3600 이 각각 다르게 내린다)."""
    topology, state = _collector_world()
    log = CallLog()
    items = _run(
        topology,
        synthetic_factory(log, FakeServiceQuotas(defaults=_defaults())),
        snapshot=state,
        at=AT_SKEW,
    )
    return {**log.doc(), "items": items}


def scenario_carry() -> dict[str, Any]:
    """직전 문서가 1시간 안 — 긴 묶음 이월 · 직전에 없던 측정은 긴 묶음도 읽는다(이월 자리는 PR-1 이 바꾸지 않는다).

    🔁 PR-3 — 이월 판단이 문서 하나의 「1시간 지났나」(D6)에서 칸마다의 조각(D9)으로 바뀌었다. 옛 둘째 실행(「직전에 없던 측정 = Lambda 의 긴
    칸 셋만 읽고 나머지는 전부 이월」)은 조각이 **정확히 그 셋**일 때와 같은 일이다 — 값 없는 칸이 조각 맨 앞이므로 한 바퀴를
    ⌈긴 칸 84 ÷ 28⌉ = 3 으로 두면 그렇다(아래 전제가 잰다). 이월 줄은 직전 줄 그대로여야 한다(바이트 대조).
    """
    topology = _fixture("relations.json")
    first_topology = {
        **topology,
        "nodes": [n for n in topology["nodes"] if n["type"] != "lambda_function"],
    }
    quotas = FakeServiceQuotas(defaults=_defaults())
    first_log, second_log = CallLog(), CallLog()
    first = _run(
        first_topology,
        synthetic_factory(first_log, quotas),
        at="2026-10-04T11:40:30Z",
    )
    new_cells = {
        (n["id"], "invocations")
        for n in topology["nodes"]
        if n["type"] == "lambda_function"
    }
    make = synthetic_factory(second_log, quotas)
    result = compute_utilization(
        topology,
        None,
        metric_factory=make,
        quota_factory=make,
        at=AT,
        previous={"utilization": first},
        budget=replace(BUDGET, round_cycles=28),
    )
    plan = result.stats.plan
    assert plan.level == "normal" and plan.long_total == 84, plan
    assert {(c.target_id, c.measure) for c in plan.long_slice} == new_cells, (
        "전제: 조각 = 직전에 없던 측정의 긴 칸 셋(값 없는 칸이 맨 앞)"
    )
    assert len(plan.long_slice) == 3 * len(new_cells)
    second = result.items
    return {
        "first": {**first_log.doc(), "items": first},
        "second": {**second_log.doc(), "items": second},
    }


def scenario_client_failure() -> dict[str, Any]:
    """곳 하나의 지표 클라이언트를 못 만든다(assume 거부) — 그 곳 측정 전부 못 읽음 · 다른 곳은 그대로."""
    topology = _fixture("multi-account.json")
    accounts = sorted({n["account_id"] for n in topology["nodes"]})
    regions = sorted({n["region"] for n in topology["nodes"] if n.get("region")})
    denied = client_error("AccessDenied", "AssumeRole")
    log = CallLog()
    make = synthetic_factory(
        log,
        FakeServiceQuotas(defaults=_defaults()),
        fail={(accounts[-1], regions[0]): denied},
    )
    items = _run(topology, make)
    assert log.calls, "전제: 실패하지 않은 곳은 읽었다"
    return {**log.doc(), "items": items}


def _raw_factory(
    log: CallLog,
    raw: dict[str, list[tuple[Any, Any]]],
    *,
    page_size: int | None,
    mismatch: frozenset[str] = frozenset(),
) -> Callable[[str, str, str], Any]:
    quotas = FakeServiceQuotas(applied={"L-93826ACB": 1000.0}, defaults=_defaults())

    def make(account_id: str, region: str, service: str) -> Any:
        if service == "service-quotas":
            return quotas
        return RawCloudWatch(
            account_id, region, log, raw, page_size=page_size, mismatch=mismatch
        )

    return make


def scenario_edges(at: str, page_size: int | None) -> dict[str, Any]:
    log = CallLog()
    mismatch = frozenset(
        {
            _key(
                "AWS/ApplicationELB",
                "RejectedConnectionCount",
                "Sum",
                {"LoadBalancer": ALB_DIM},
            )
        }
    )
    items = _run(
        edge_topology(),
        _raw_factory(log, _edge_raw(at), page_size=page_size, mismatch=mismatch),
        at=at,
    )
    return {**log.doc(), "items": items}


def wide_topology() -> dict[str, Any]:
    """측정 하나의 계열이 한 호출보다 많다 — AZ 6개 TGW 어태치먼트(측정당 12계열 · 계획 §1.3 🔴) · 캐시 노드 15개(30계열).

    1주 읽기는 한 호출에 10계열이다 → 측정이 둘·셋·넷 묶음에 걸친다. 사이에 NAT 를 끼워 묶음 경계가 측정 가운데에 떨어지게 한다.
    """
    vpc = _node("vpc", VPC, cidr_blocks=["10.0.0.0/16"])
    subnets = [
        _node(
            "subnet",
            f"subnet-0aaa1111bbbb010{i}",
            parent=vpc["id"],
            availability_zone_id=f"use1-az{i + 1}",
            availability_zone=f"us-east-1{'abcdef'[i]}",
            cidr_block=f"10.0.{i}.0/24",
        )
        for i in range(6)
    ]
    att = _node(
        "transit_gateway_attachment",
        ATT,
        state="available",
        resource_type="vpc",
        resource_id=VPC,
        transit_gateway_id=TGW,
    )
    cache = _node("elasticache_cluster", "orders-cache", num_cache_nodes=15)
    nats = [
        _node("nat_gateway", f"nat-0aaa1111bbbb000{i}", state="available")
        for i in range(3)
    ]
    return {
        "nodes": [vpc, *subnets, att, cache, *nats],
        "edges": [_edge("attachment", att["id"], vpc["id"], state="available")],
    }


def scenario_wide() -> dict[str, Any]:
    log = CallLog()
    items = _run(
        wide_topology(),
        synthetic_factory(log, FakeServiceQuotas(defaults=_defaults())),
        at=AT_SKEW,
    )
    return {**log.doc(), "items": items}


SCENARIOS: dict[str, Callable[[], Any]] = {
    "fixtures": scenario_fixtures,
    "collector": scenario_collector,
    "collector-skewed": scenario_collector_skewed,
    "carry": scenario_carry,
    "client-failure": scenario_client_failure,
    "edges": lambda: scenario_edges(AT, None),
    "edges-skewed-paged": lambda: scenario_edges(AT_SKEW, 3),
    "wide": scenario_wide,
}


def render(name: str) -> str:
    """시나리오 산출의 바이트 — 관측 문서와 같은 직렬화(`serialize.dumps` 규칙: 들여쓰기 2 · 키 정렬 · NaN 그대로)."""
    return (
        json.dumps(SCENARIOS[name](), indent=2, sort_keys=True, ensure_ascii=False)
        + "\n"
    )


def golden_path(name: str) -> Path:
    return GOLDEN_DIR / f"utilization-{name}.json"


def main(argv: list[str]) -> int:
    if argv != ["--write"]:
        print(__doc__)
        return 2
    GOLDEN_DIR.mkdir(exist_ok=True)
    for name in SCENARIOS:
        golden_path(name).write_text(render(name), encoding="utf-8")
        print(golden_path(name).relative_to(ROOT), golden_path(name).stat().st_size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
