"""Generate topology and observation JSON with collect and observe.

collect --out specifies the topology JSON path; observe --out specifies
the observation JSON path. observe reads the topology through --topology
and uses its collection scope to query current state.

The first deliverable is local files; the web shell comes after.

--region has no default. Output that depends on the shell default region
(AWS_REGION) is not reproducible, and a workstation default often differs
from the region where the real resources live.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import traceback
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from . import __version__, lb_targets
from .awsguard import (
    ReadOnlyViolation,
    assume_role_session,
    read_only_client,
    read_only_session,
    state_function_config,
)
from .collect import SUPPORTED_RESOURCE_TYPES, collect
from .deadline import Deadline, DeadlineReached, PhaseTimer
from .discover import (
    DISCOVERY_API,
    REGION_DISCOVERY_API,
    bootstrap_region,
    discover_accounts,
    discover_regions,
)
from .flowlogs import read_flow_logs
from .history import apply_history
from .metrics import METRIC_API, PERIOD_SECONDS, read_metrics
from .model import SCHEMA_VERSION as TOPOLOGY_SCHEMA_VERSION
from .model import Scope
from .observe import OBSERVED_RESOURCE_TYPES, build_observation, check_utilization
from .redact import mask_account, mask_foreign, mask_text
from .serialize import digest_excluding_collected_at, dumps, to_json
from .sources import SourceScan, detect_sources
from .utilization import (
    Install,
    UtilizationResult,
    carry_source,
    compute_utilization,
    failed_utilization,
    monitor_estimate,
    usage_part,
)

_ACCOUNT_ID = re.compile(r"^[0-9]{12}$")
DEFAULT_ROLE_NAME = "NetworkReadOnlyRole"

# Global STS endpoint (sts.amazonaws.com). It must be independent of the
# collection region; see _caller_account.
STS_IDENTITY_REGION = "aws-global"


def _mask(account_id: str) -> str:
    """Do not print account IDs as-is on screen or in logs (account identifier rule).

    Use the same "first 4...last 4" form as the observation document and the
    screen (`redact.mask_account`, ADR 0006 O15).
    """
    return mask_account(account_id)


def _mask_log(text: str) -> str:
    """Mask one log line: mask every account, collected ones included, plus
    session and user names.

    This is the same function as the document mask; no number is left unmasked.
    """
    return mask_text(text)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nettopo",
        description="AWS 네트워크 토폴로지를 읽기 전용으로 수집한다",
    )
    parser.add_argument("--version", action="version", version=f"nettopo {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    collect_parser = sub.add_parser("collect", help="스냅샷 JSON 을 만든다")
    collect_parser.add_argument(
        "--profile", help="AWS 프로필(읽기 전용 권한 · 예: my-hub)"
    )
    collect_parser.add_argument(
        "--region",
        action="append",
        metavar="REGION",
        help=(
            "수집할 리전. 여러 번 줄 수 있다. **생략하면** 계정이 켜 둔 리전을 "
            "ec2:DescribeRegions 로 자동 발견한다(ADR 0003 D1). 셸 기본 리전은 쓰지 않는다"
        ),
    )
    collect_parser.add_argument(
        "--accounts",
        help=(
            "쉼표로 구분한 12자리 계정ID 목록 = **더할** 계정(ADR 0005). 줘도 허브 TGW "
            "어태치먼트의 ResourceOwnerId 로 자동 발견을 돌리고 합집합(명시 ∪ 발견 ∪ 허브)을 "
            "수집한다(ADR 0003 D1 · 사용자 결정 2026-10-20). 발견이 모든 리전에서 실패하면 "
            "명시 목록 ∪ 허브로 진행한다(경고). 생략하면 발견만 쓰고, 실패 시 멈춘다"
        ),
    )
    collect_parser.add_argument(
        "--resource-types",
        default=",".join(SUPPORTED_RESOURCE_TYPES),
        help=f"쉼표로 구분. 지금 지원: {', '.join(SUPPORTED_RESOURCE_TYPES)}",
    )
    collect_parser.add_argument(
        "--role-name",
        default=DEFAULT_ROLE_NAME,
        help=f"다른 계정에 들어갈 때 assume 할 역할 이름(기본 {DEFAULT_ROLE_NAME})",
    )
    collect_parser.add_argument(
        "--external-id",
        default=None,
        help="멤버 역할 신뢰 정책의 sts:ExternalId(스택 B ExternalId 를 줬을 때만 · 비우면 넘기지 않는다)",
    )
    collect_parser.add_argument("--out", required=True, type=Path, help="산출물 경로")

    # observe has no --region, --accounts or --resource-types. The scope is read
    # from the topology document. If the two documents had different scopes,
    # state would attach to resources with no observation or the reverse, and it
    # would disagree with the structure that run.topology_collected_at (schema
    # required) points to.
    observe_parser = sub.add_parser(
        "observe", help="구조 스냅샷 기준으로 1층 상태 관측 JSON 을 만든다"
    )
    observe_parser.add_argument(
        "--profile", help="AWS 프로필(읽기 전용 권한 · 예: my-hub)"
    )
    observe_parser.add_argument(
        "--topology",
        required=True,
        type=Path,
        help="`collect` 가 만든 topology.json — scope·대상 id·기준 시각을 여기서 읽는다",
    )
    observe_parser.add_argument(
        "--role-name",
        default=DEFAULT_ROLE_NAME,
        help=f"다른 계정에 들어갈 때 assume 할 역할 이름(기본 {DEFAULT_ROLE_NAME})",
    )
    observe_parser.add_argument(
        "--external-id",
        default=None,
        help="멤버 역할 신뢰 정책의 sts:ExternalId(스택 B ExternalId 를 줬을 때만 · 비우면 넘기지 않는다)",
    )
    observe_parser.add_argument("--out", required=True, type=Path, help="산출물 경로")
    # Off by default (ADR 0006 D4). Tier 2 needs an extra permission
    # (cloudwatch:GetMetricData), and when it is off the "could not verify" is
    # recorded as "not enabled" rather than a failure (coverage skipped).
    observe_parser.add_argument(
        "--metrics",
        action="store_true",
        help="2층(CloudWatch 지표)도 읽어 흐름이 있는 대상을 live 로 올린다(기본 off)",
    )
    # This one is on by default, the opposite of tier 2. It is all Describe*/List*
    # calls, free, and reads no log line (ADR 0009 cost). Turning it off removes
    # the evidence the view needs to say "flow logs are off, so only metric-based
    # results are shown". Without evidence the pill is not shown, and then users
    # cannot tell "it is off" from "detection did not run".
    observe_parser.add_argument(
        "--no-sources",
        action="store_true",
        help=(
            "옵션형 근거 출처(흐름 로그·Container Insights 등) 탐지를 건너뛴다. "
            "그러면 산출물의 sources 가 빈 배열이 되고 상단 알약이 사라진다"
        ),
    )
    observe_parser.add_argument(
        "--metrics-profile",
        help=(
            "2층만 다른 프로필로 읽는다(생략하면 --profile 과 같다). **같은 계정의 다른 "
            "프로필**용이다 — 예: 구조 읽기와 지표 읽기를 서로 다른 권한 세트로 나눈 경우"
        ),
    )
    # Off by default and accepted only when tier 2 is on (ADR 0008, revised D4b).
    # The flow log round-trip records are evidence for the same 15-minute window
    # as tier 2, so without tier 2 there is no window; with source detection off
    # there is no list of logs to read. Both are rejected instead of silently
    # ignored. Permission is opened per customer account
    # (docs/required-permissions.md section 1-3, stack parameter FlowLogReading).
    observe_parser.add_argument(
        "--flow-logs",
        action="store_true",
        help=(
            "VPC 흐름 로그를 읽어 인터넷·피어링 선의 흐름을 왕복 기록으로 확인한다(기본 off · "
            "--metrics 필요 · 로그 그룹·버킷 읽기 권한 필요)"
        ),
    )
    observe_parser.add_argument(
        "--utilization",
        action="store_true",
        help=(
            "사용량을 계산한다 — 기간 6개(15분~3달)의 합 · 가장 바빴던 때 · 평균 · 개수 한도(기본 off · "
            "--metrics 와 독립 · 서비스 한도 읽기 권한이 없으면 문서 기본값으로 나눈다)"
        ),
    )
    observe_parser.add_argument(
        "--flow-logs-profile",
        help="흐름 로그만 다른 프로필로 읽는다(생략하면 --profile 과 같다 · --metrics-profile 과 같은 용도)",
    )
    # Note: two facts about the installation (ADR 0011 D8, plan §4 `Install`). They are inputs
    # to the utilization budget, not tuning factors, so the result stays deterministic. The
    # state function passes the stack A template values (StateTimeoutSeconds, StateMemoryMb);
    # the local CLI runs with the defaults (= the template defaults). The budget used is
    # recorded in the document (`utilization_plan.budget_seconds`), so the document explains
    # why the same engine and the same topology get a different level per installation.
    # Used only when utilization is on.
    observe_parser.add_argument(
        "--install-timeout-seconds",
        type=_positive_int,
        default=Install().timeout_s,
        help=(
            "상태 함수의 타임아웃(초) — 사용량 계산 예산을 정한다(기본 "
            f"{Install().timeout_s} = 스택 A 템플릿 기본값 · 사용량을 켰을 때만 쓰인다)"
        ),
    )
    observe_parser.add_argument(
        "--install-memory-mb",
        type=_positive_int,
        default=Install().memory_mb,
        help=(
            "상태 함수의 메모리(MB) — 계산에 쓰는 CPU 몫을 정한다(기본 "
            f"{Install().memory_mb} = 스택 A 템플릿 기본값 · 사용량을 켰을 때만 쓰인다)"
        ),
    )
    # Note: time safety net (ADR 0011 D12, ADR 0006 O14 2', plan §6.3). Only the state function
    # passes it (Lambda's remaining time minus the handler reserve). When given, the remaining
    # time is checked at each work-unit boundary; if there is no time to finish the next unit,
    # everything stops there and the document is built from what finished (rc 0, a reason for
    # every gap). Determinism exception: with the same input, the cut point depends on run
    # speed (same cut point gives the same bytes; the cut-point exception to invariant 2,
    # ADR 0006 O14). Do not pass it locally (R11).
    observe_parser.add_argument(
        "--deadline-seconds",
        type=_positive_float,
        default=None,
        help=(
            "이 실행의 마감(초) — 상태 함수 전용. 시간이 모자라면 끝낸 것까지 문서를 만든다(빠진 곳 = 「시간 부족」). "
            "🔴 결정론 예외: 같은 입력이어도 끊긴 자리가 실행 속도에 따라 달라진다 — 로컬 실행에는 주지 않는다"
        ),
    )
    # Statistics for logs (outside the document; no account or resource IDs). The state
    # function turns them into one log line (`NETTOPO_CYCLE`, plan §7.4).
    observe_parser.add_argument(
        "--stats-out",
        type=Path,
        default=None,
        help="이 실행의 통계 JSON(단계 · 계획/실제 시간 · 개수 · 끊긴 자리 — 문서에 싣지 않는다 · 상태 함수의 로그 줄 재료)",
    )
    # The history input is a single previous observation document (ADR 0004 D4).
    # If it is missing the baseline becomes this observation, and that is not an
    # error: the periodic batch always runs with the same arguments and the file
    # does not exist on the first run. So the same path as --out is allowed (the
    # read happens before the write; see _run_observe).
    observe_parser.add_argument(
        "--previous",
        type=Path,
        help=(
            "직전 관측 JSON — 두 문서를 비교해 changes[](구성·상태 변경 이력)를 채운다. "
            "없거나 읽을 수 없으면 경고를 내고 이력을 이번 관측부터 새로 시작한다"
        ),
    )
    # What a removed resource looked like (change.was) exists only in the structure
    # the previous observation was drawn on. Usually that equals --topology
    # (deletions are seen by the 5-minute observation before the hourly structure
    # collection), but if the structure was re-collected in between, the old one is
    # needed. Without it the observation is still valid; that row just has no
    # picture.
    # May be given several times (2026-10-17): if the structure changed more than
    # twice while live monitoring was off, the structure of the previous
    # observation is not even in structure-previous.json, so the state function
    # finds it among accumulated snapshots and passes one more. Candidates are
    # appended after --topology in the given order, and only the first that pairs
    # (history._paired_structure) is used (deterministic: same arguments, same
    # bytes).
    observe_parser.add_argument(
        "--previous-topology",
        type=Path,
        action="append",
        help=(
            "직전 구조 JSON(선택 · 여러 번 줄 수 있다) — 없어진 리소스의 이름·연결을 이력에 같이 적는 데 쓴다. "
            "없거나 읽을 수 없으면 경고를 내고 나머지 구조로 찾는다"
        ),
    )
    # Utilization carry-over (ADR 0011 D13, 2026-12-02). Documents from cycles with
    # utilization off carry no utilization, so with `--previous` alone the 1-week, 1-month,
    # and 3-month cells of the first cycle after turning it back on started over as
    # "calculating". The state function passes the "last document that carried utilization",
    # saved on the on -> off cycle.
    # Note: it is used only as carry-over input for the utilization stage. The history input
    # is still `--previous` alone (ADR 0004 D4).
    observe_parser.add_argument(
        "--utilization-previous",
        type=Path,
        default=None,
        help=(
            "사용량을 실은 마지막 관측 JSON(선택 · 상태 함수가 준다) — `--previous` 에 사용량이 없을 때 1주·1달·3달 이월과 한도 차례의 재료. "
            "둘 다 사용량이 있으면 관측이 더 늦은 쪽을 쓴다 · 이력에는 쓰지 않는다 · 없거나 읽을 수 없으면 경고를 내고 직전 문서만 쓴다"
        ),
    )
    return parser


def _parse_list(raw: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(x.strip() for x in raw.split(",") if x.strip()))


def _positive_int(raw: str) -> int:
    """Accept positive integers only (installation values).

    A timeout or memory of 0 or less is not an installation; do not silently use a
    wrongly passed value as the budget.
    """
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"정수가 아니다: {raw!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"양의 정수여야 한다: {value}")
    return value


def _positive_float(raw: str) -> float:
    """Accept positive numbers only (deadline).

    A deadline of 0 or less does not mean "do not run"; it is a wrongly passed value.
    The state function stops before that point (plan §7.1 `MIN_ENGINE_S`).
    """
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"수가 아니다: {raw!r}") from exc
    if not value > 0:
        raise argparse.ArgumentTypeError(f"양수여야 한다: {value}")
    return value


def _error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = response.get("Error", {}).get("Code")
        if code:
            return str(code)
    return type(exc).__name__


def _caller_identity(profile: str | None) -> tuple[str, str]:
    """Return the caller's account ID and ARN through STS
    GetCallerIdentity.

    Use the ARN to identify the AWS partition and discovery region.
    The ARN is used only to read the partition and is never printed on screen
    or in logs (it contains the account ID and role name).

    The identity is checked on the global STS endpoint, independent of
    --region. A regional STS endpoint rejects the token in an opt-in region the
    account has not enabled (measured 2026-09-14: --region ap-east-1 ->
    InvalidClientTokenId). Choosing a collection region must not break the
    identity check. GetCallerIdentity is a Get* call, so it passes the read
    allowlist as is.
    """
    client = read_only_client(
        "sts", profile_name=profile, region_name=STS_IDENTITY_REGION
    )
    identity = client.get_caller_identity()
    return str(identity["Account"]), str(identity.get("Arn") or "")


class _SessionCache:
    """Reuse per-account AWS sessions and lock session and client
    creation.

    Run AssumeRole under the same lock to avoid duplicate requests for
    an
    account. Use the requested region's STS endpoint for cross-account
    roles.

    This class is the only contention point of collection parallelism (the
    prerequisite named by ADR 0004 D2-5). collect._fetch_pairs runs
    (account, region) pairs on several threads, so client() is called
    concurrently. Without the lock two things break: (1) the read-modify-write
    of self._sessions overlaps and the same account is assumed twice (more STS
    requests, closer to throttling); (2) botocore client creation is not thread
    safe (calls on a created client are, which is what step 2 of _fetch relies
    on).

    The lock covering the assume_role_session call is intended. Assuming
    concurrently would be faster but brings (1) back. All list calls after it
    stay parallel.

    The key is the account, decided by measurement (ADR 0004 D2-6/D2-7,
    2026-09-24). The key used to be (account, region), so cross-account pairs
    assumed once per pair, inside this lock, and every pair queued in one line.
    That is why the state-stage cost per pair split 3.3x: 0.70 s for the own
    account versus 2.28 s for other accounts. 30 accounts x 3 regions meant 90
    serial assumes; keyed by account it is 30.

    Whatever region the session has, the collection region does not move,
    because client() passes region_name=region separately for every client.
    Dropping that would fold every region into one and draw resources of other
    regions as if they were in that region.

    The region the session was created in only decides the endpoint that
    sts:AssumeRole is called on. It is set by the first pair that asked for the
    account, so it depends on thread order; the output bytes do not change
    (invariant 2 is about results). The endpoint must be regional, though: v1
    tokens from the global endpoint (sts.amazonaws.com) are rejected in opt-in
    regions. The botocore 1.43 default is regional, so this holds today
    (measured 2026-09-24: sts.<region>.amazonaws.com). Setting
    AWS_STS_REGIONAL_ENDPOINTS=legacy breaks it; that was already broken when the
    key was a pair, so this change did not introduce it.
    """

    def __init__(
        self,
        *,
        profile: str | None,
        role_name: str,
        caller_account: str,
        external_id: str | None = None,
        config: Config | None = None,
    ) -> None:
        self._profile = profile
        self._role_name = role_name
        self._external_id = external_id
        self._caller_account = caller_account
        # Client config: only a run with a deadline (the state function) uses
        # `state_function_config` (connect and read timeouts, retries; plan §6.4, H11).
        # Everything else uses the default (no argument is passed: `awsguard.default_config`,
        # the same call as before).
        self._configured: dict[str, Any] = {} if config is None else {"config": config}
        self._sessions: dict[str, Any] = {}
        self._lock = threading.Lock()

    def client(self, account_id: str, region: str, service: str) -> Any:
        with self._lock:
            if account_id not in self._sessions:
                if account_id == self._caller_account:
                    self._sessions[account_id] = read_only_session(
                        profile_name=self._profile, region_name=region
                    )
                else:
                    # Cross-account path. Does not run until the role is deployed in
                    # the target account.
                    self._sessions[account_id] = assume_role_session(
                        role_arn=f"arn:aws:iam::{account_id}:role/{self._role_name}",
                        session_name="nettopo",
                        region_name=region,
                        profile_name=self._profile,
                        external_id=self._external_id,
                        **self._configured,
                    )
            # Note: only metrics (`cloudwatch`: layer 2 and utilization) use fast timestamp
            # parsing (`awsguard._utc_timestamp`, plan §6.2). Even in installations that share
            # one session with layer 1 (every customer that does not pass a separate metrics
            # profile), the layer-1, source, and flow-log clients keep the default parsing.
            return read_only_client(
                service,
                session=self._sessions[account_id],
                region_name=region,
                utc_timestamps=service == "cloudwatch",
                **self._configured,
            )


def _discover_regions(
    *, caller_account: str, caller_arn: str, client: Any
) -> tuple[str, ...] | None:
    """Discover regions and report them. Return None when undecided (the caller stops)."""
    bootstrap = bootstrap_region(caller_arn)
    if bootstrap is None:
        print(
            "오류: 호출자 파티션을 모른다 — --region 으로 리전을 명시하라",
            file=sys.stderr,
        )
        return None
    found = discover_regions(
        hub_account=caller_account, bootstrap=bootstrap, client=client
    )
    if found.failure is not None:
        print(
            f"⚠ 리전 자동 발견 실패 {found.asked} = {found.failure.status}"
            f" ({found.failure.reason.code}, {found.failure.reason.api})",
            file=sys.stderr,
        )
    if found.blind:
        print(
            "오류: 리전 자동 발견이 실패했다 — --region 으로 리전을 명시하라",
            file=sys.stderr,
        )
        return None
    # Collection calls grow as regions x accounts x types. Print the count first so
    # the scope never widens silently.
    print(
        f"리전 자동 발견({REGION_DISCOVERY_API}) — 활성 리전 {len(found.regions)}개"
        f"(부트스트랩 {found.asked}): {', '.join(found.regions)}"
    )
    return found.regions


def _discover(
    *,
    caller_account: str,
    regions: tuple[str, ...],
    client: Any,
    explicit: tuple[str, ...] = (),
) -> tuple[str, ...] | None:
    """Discover accounts and report them.

    Return the collection target (explicit + discovered + hub, sorted), or None
    when the run must stop. explicit is the additional list from --accounts
    (ADR 0005). The run stops only when nothing was seen and there is no list; a
    list means a person wrote down the scope, so the run proceeds with it.
    """
    found = discover_accounts(
        hub_account=caller_account, regions=regions, client=client
    )
    for failure in found.failures:
        print(
            f"⚠ 계정 자동 발견 실패 {failure.region} = {failure.status}"
            f" ({failure.reason.code}, {failure.reason.api})",
            file=sys.stderr,
        )
    named = sorted(set(explicit) - {caller_account})
    if found.blind:
        if explicit:
            # User decision 2026-10-20 (C-2): with an explicit list, do not stop. The
            # range a person wrote exists, so the "hub only" lie cannot happen. But the
            # fact that the accounts TGW knows were not checked this time is not hidden
            # (invariant 4), so a warning is left.
            print(
                "⚠ 계정 자동 발견이 모든 리전에서 실패했다 — 명시한 계정 목록"
                f"({len(named)}개 + 허브)으로만 수집한다",
                file=sys.stderr,
            )
            return tuple(sorted({*explicit, caller_account}))
        # This state cannot be told apart from "there are no members". Collecting
        # only the hub would make the snapshot claim "this is everything"
        # (invariant 4), so the run does not proceed.
        print(
            "오류: 모든 리전에서 계정 자동 발견이 실패했다 — "
            "--accounts 로 계정을 명시하라",
            file=sys.stderr,
        )
        return None
    head = f"계정 자동 발견({DISCOVERY_API}) — 조회한 리전 {len(found.looked)}개 · "
    if explicit:
        added = sorted(set(found.discovered) - set(explicit))
        print(
            head
            + f"허브 1 + 명시 {len(named)}개 + 발견으로 더한 계정 {len(added)}개"
            + (f": {', '.join(_mask(a) for a in added)}" if added else "")
        )
    else:
        print(
            head
            + f"허브 1 + 멤버 {len(found.discovered)}개"
            + (
                f": {', '.join(_mask(a) for a in found.discovered)}"
                if found.discovered
                else ""
            )
        )
    return tuple(sorted({*found.accounts, *explicit}))


def _run_collect(args: argparse.Namespace) -> int:
    accounts = _parse_list(args.accounts) if args.accounts else ()
    bad = [a for a in accounts if not _ACCOUNT_ID.match(a)]
    if bad:
        print(
            f"오류: 계정ID 형식이 아니다(12자리 숫자) — {len(bad)}개", file=sys.stderr
        )
        return 1

    resource_types = _parse_list(args.resource_types)
    unsupported = [t for t in resource_types if t not in SUPPORTED_RESOURCE_TYPES]
    if unsupported:
        print(
            f"오류: 아직 수집할 수 없는 종류 {', '.join(unsupported)} — "
            f"지금 지원: {', '.join(SUPPORTED_RESOURCE_TYPES)}",
            file=sys.stderr,
        )
        return 1

    regions = tuple(dict.fromkeys(args.region or ()))

    try:
        caller_account, caller_arn = _caller_identity(args.profile)
    except (ClientError, BotoCoreError) as exc:
        # A failed identity check is not a partial failure (we cannot collect without
        # knowing which account we run as).
        # The message body is not printed: an AccessDenied response contains the
        # caller ARN.
        print(
            f"오류: 호출자 신원 확인 실패({_error_code(exc)}) — "
            "프로필·SSO 세션을 확인하라",
            file=sys.stderr,
        )
        return 1
    cache = _SessionCache(
        profile=args.profile,
        role_name=args.role_name,
        caller_account=caller_account,
        external_id=args.external_id,
    )

    # Discovery comes after the identity check: without knowing which account the hub
    # is, "members" cannot be told apart, and reusing the session cache keeps the
    # read-only guard and assume path the same as for collection.
    # Regions come before accounts, because account discovery walks the regions.
    if not regions:
        found_regions = _discover_regions(
            caller_account=caller_account, caller_arn=caller_arn, client=cache.client
        )
        if found_regions is None:
            return 1
        regions = found_regions

    # The hub (caller) account is always included, even with an explicit list. Same
    # rule as discover_accounts. Without it, adding one source account would drop
    # every hub resource (measured 2026-10-14: stack A with TargetAccounts set to
    # just the source account collected 20 nodes instead of 201). The stack and the
    # runbook have always described this parameter as adding accounts (ADR 0005),
    # so it is an additional list, not a replacement.
    # User decision 2026-10-20 (C-2): so discovery runs even with a list (union =
    # explicit + discovered + hub). If a list turned discovery off, a person adding
    # one account would silently lose the other members TGW knows about; a
    # parameter documented as "add" would behave as "replace".
    found = _discover(
        caller_account=caller_account,
        regions=regions,
        client=cache.client,
        explicit=accounts,
    )
    if found is None:
        return 1
    accounts = found

    scope = Scope(account_ids=accounts, regions=regions, resource_types=resource_types)
    # Account names (user decision 2026-10-28) are read only by the structure
    # collection. The observation (_run_observe) does not enable them (test_cli.py
    # checks this).
    snapshot = collect(scope, cache.client, account_names=True)
    text = to_json(snapshot)
    out: Path = args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")

    document = snapshot.to_document()
    failed = [c for c in document["coverage"] if c["status"] != "ok"]
    print(f"스냅샷 → {out}")
    print(
        f"노드 {len(document['nodes'])} · 엣지 {len(document['edges'])} · "
        f"coverage {len(document['coverage'])}(실패 {len(failed)})"
    )
    print(f"해시(collected_at 제외) {digest_excluding_collected_at(text)}")
    for entry in failed:
        reason = entry["reason"] or {}
        print(
            f"⚠ {_mask(entry['account_id'])}/{entry['region']}/{entry['resource_type']}"
            f" = {entry['status']} ({reason.get('code')}, {reason.get('api')})",
            file=sys.stderr,
        )
    # The names themselves are not printed: some accounts use an email address as
    # the account name (measured 2026-10-28). Only the count and the accounts that
    # could not be read (masked ids) are printed.
    accounts_drawn = [n for n in document["nodes"] if n["type"] == "account"]
    print(
        f"계정 이름 {sum(1 for n in accounts_drawn if n['name'])}/{len(accounts_drawn)}개 읽음"
    )
    for node in accounts_drawn:
        if "name_unread" in node["attributes"]:
            print(
                f"⚠ 계정 이름 {_mask(node['account_id'])} = {node['attributes']['name_unread']}"
                f" ({node['attributes']['name_unread_api']}) — 화면은 계정 id 로 쓴다",
                file=sys.stderr,
            )
    return 0


def _read_json_object(
    path: Path, say: dict[str, str | None]
) -> tuple[dict[str, Any] | None, str | None]:
    """Read a JSON file and return (document, error description).

    Use say's messages for missing files, read errors, invalid JSON, and
    non-object input. Return no error description when its message is
    None.

    The say keys are missing (no file), unreadable (any other OS error),
    not_json and not_object. The {detail} slot receives the cause; a None value
    means (None, None), a quiet normal path. There is exactly one copy of this
    exception ladder: when three callers each kept their own, a branch got added
    to only one of them.
    """
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        kind = "missing" if isinstance(exc, FileNotFoundError) else "unreadable"
        detail = f"{exc.strerror}"
    except json.JSONDecodeError as exc:
        kind, detail = "not_json", exc.msg
    else:
        if isinstance(document, dict):
            return document, None
        kind, detail = "not_object", ""
    template = say[kind]
    return None, None if template is None else template.format(detail=detail)


_TOPOLOGY_READ: dict[str, str | None] = {
    "missing": "오류: 구조 스냅샷을 읽을 수 없다 — {detail}",
    "unreadable": "오류: 구조 스냅샷을 읽을 수 없다 — {detail}",
    "not_json": "오류: 구조 스냅샷이 JSON 이 아니다 — {detail}",
    "not_object": "오류: 구조 스냅샷의 최상위가 객체가 아니다",
}
_PREVIOUS_READ: dict[str, str | None] = {
    # The normal path of the first run. A warning is printed, but worded so it does
    # not read as "something needs fixing".
    "missing": "직전 관측 파일이 없다 — 이력을 이번 관측부터 새로 시작한다",
    "unreadable": "직전 관측을 읽을 수 없다({detail}) — 이력을 새로 시작한다",
    "not_json": "직전 관측이 JSON 이 아니다({detail}) — 이력을 새로 시작한다",
    "not_object": "직전 관측의 최상위가 객체가 아니다 — 이력을 새로 시작한다",
}
_UTILIZATION_PREVIOUS_READ: dict[str, str | None] = {
    # Carry-over is a bonus: if it cannot be read, the observation is still true and only the
    # long cells fill from scratch (the existing behavior). So this is a warning, not an error.
    "missing": "사용량 이어받기 문서가 없다 — 1주·1달·3달은 직전 문서에서만 이어받는다",
    "unreadable": "사용량 이어받기 문서를 읽을 수 없다({detail}) — 직전 문서에서만 이어받는다",
    "not_json": "사용량 이어받기 문서가 JSON 이 아니다({detail}) — 직전 문서에서만 이어받는다",
    "not_object": "사용량 이어받기 문서의 최상위가 객체가 아니다 — 직전 문서에서만 이어받는다",
}
_PREVIOUS_TOPOLOGY_READ: dict[str, str | None] = {
    # After the first structure collection of stack A this file does not exist yet;
    # that is the normal path.
    "missing": None,
    "unreadable": "직전 구조를 읽을 수 없다({detail}) — 이번 구조로만 모습을 찾는다",
    "not_json": "직전 구조가 JSON 이 아니다({detail}) — 이번 구조로만 모습을 찾는다",
    "not_object": "직전 구조의 최상위가 객체가 아니다 — 이번 구조로만 모습을 찾는다",
}


def _load_topology(path: Path) -> dict[str, Any] | None:
    """Read topology JSON and check required fields and the schema
    version.

    Print an error and return None if the schema major version differs
    or a
    required field is missing.

    A different major version stops the run. Observation verdicts depend on
    attribute key names (state, blackhole), which are part of the structure
    contract, and a version bump may have renamed them. Reading silently would
    produce either "nothing can be judged" or "everything is fine", and both
    mislead people (invariant 4).
    """
    document, problem = _read_json_object(path, _TOPOLOGY_READ)
    if document is None:
        print(problem, file=sys.stderr)
        return None

    version = str(document.get("schema_version", ""))
    expected_major = TOPOLOGY_SCHEMA_VERSION.split(".")[0]
    if version.split(".")[0] != expected_major:
        print(
            f"오류: 구조 스냅샷 schema_version={version or '없음'} — 이 엔진은 "
            f"{expected_major}.x 만 읽는다(attributes 키 이름이 계약이다)",
            file=sys.stderr,
        )
        return None

    missing = [
        key
        for key in ("run", "scope", "nodes", "edges", "coverage")
        if key not in document
    ]
    if missing:
        print(
            f"오류: 구조 스냅샷에 필수 키가 없다 — {', '.join(missing)}",
            file=sys.stderr,
        )
        return None
    if "collected_at" not in document["run"]:
        # This value becomes run.topology_collected_at; without it the observation
        # document cannot satisfy the schema.
        print("오류: 구조 스냅샷에 run.collected_at 이 없다", file=sys.stderr)
        return None
    return document


def _load_previous(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Return the previous observation JSON and any read error
    description.

    Return None for the document if unreadable. The caller then starts
    history
    with the new observation.

    Failure is a warning, not an error. Unlike _load_topology this does not stop
    with rc=1. Without a topology there is nothing to observe, but without a
    previous observation there is only nothing to compare, and this observation
    is still valid. The periodic batch always runs with the same arguments and
    the file does not exist on the first run, so stopping here would make every
    first run fail and leave the state screen empty forever (invariant 4).

    Content checks (version, required keys, time order) are done by
    history._refusal; this only looks at the file and JSON.
    """
    return _read_json_object(path, _PREVIOUS_READ)


def _load_previous_topology(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Return the previous topology JSON and any read error description.

    history.py checks whether it matches the previous observation.
    Failure is a warning for the same reason as _load_previous.
    history._paired_structure filters by pairing (content fingerprint and
    collection time); an unpaired structure is never used anyway, so this only
    checks the file, JSON and top-level shape.
    """
    return _read_json_object(path, _PREVIOUS_TOPOLOGY_READ)


def _load_utilization_previous(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read the last observation document that carried utilization
    (`--utilization-previous`, ADR 0011 D13) and return `(utilization part, warning)`.

    Failure is a warning, for the same reason as `_load_previous`.

    Note: keep only the utilization part right after reading (`usage_part`), so the cycle
    that turns utilization back on does not hold both the previous document (history) and
    the whole copy.
    """
    document, warning = _read_json_object(path, _UTILIZATION_PREVIOUS_READ)
    return (None if document is None else usage_part(document)), warning


def _run_observe(args: argparse.Namespace) -> int:
    # --metrics-profile given but --metrics forgotten must not be silently ignored.
    # Measured 2026-09-24: tier 2 was measured twice with this combination and only
    # tier 1 numbers came back, with no "not enabled" anywhere on screen or in logs.
    # In the periodic batch an operator who configured metric credentials would see
    # only "could not verify" every run and suspect permissions. This is the other
    # side of "not enabled is not a failure" (test_metrics_layer_is_off_unless_asked):
    # not saying that something was not enabled. The run is not killed: tier 1 is
    # fully valid and the state screen must stay up (invariant 4).
    # Utilization also reads metrics with this profile (metric_cache below), so
    # giving only --utilization is not a mistake.
    if args.metrics_profile is not None and not args.metrics and not args.utilization:
        print(
            "경고: --metrics-profile 을 줬지만 --metrics 가 없다 — 2층(지표)을 읽지 않는다. "
            "흐름 판정을 원하면 --metrics 를 같이 줘라",
            file=sys.stderr,
        )
    # Flow logs are rejected, not warned about, unlike the warning above. Without
    # tier 2 the document has no 15-minute window for the reader; with source
    # detection off there is no list of logs to read. Proceeding silently in either
    # case gives "enabled, but nothing is green", which people read as "no
    # records". Stop before calling AWS.
    if args.flow_logs and not args.metrics:
        print(
            "오류: --flow-logs 는 --metrics 와 같이 줘야 한다 — 흐름 로그 근거는 2층과 같은 창에서만 판정한다",
            file=sys.stderr,
        )
        return 1
    # Utilization runs without --metrics (schema 1.5.0, ADR 0011 D7 revised
    # 2026-10-06, for customers who only want utilization). compute_utilization
    # reads its own metrics separately from tier 2 and only shares metric_cache.
    if args.flow_logs and args.no_sources:
        print(
            "오류: --flow-logs 와 --no-sources 는 같이 줄 수 없다 — 읽을 흐름 로그 목록은 출처 탐지가 만든다",
            file=sys.stderr,
        )
        return 1
    if args.flow_logs_profile is not None and not args.flow_logs:
        print(
            "경고: --flow-logs-profile 을 줬지만 --flow-logs 가 없다 — 흐름 로그를 읽지 않는다",
            file=sys.stderr,
        )
    # Do not silently ignore an unused input (same rule as the two warnings above): a run
    # without utilization has no cells to carry over.
    if args.utilization_previous is not None and not args.utilization:
        print(
            "경고: --utilization-previous 를 줬지만 --utilization 이 없다 — 사용량을 계산하지 않으니 이어받지 않는다",
            file=sys.stderr,
        )
    # Note: time safety net. Start the deadline clock first (right after the state function
    # measured the remaining time; reading the topology document also uses that time).
    deadline = (
        Deadline(args.deadline_seconds) if args.deadline_seconds is not None else None
    )
    timer = PhaseTimer()
    topology = _load_topology(args.topology)
    if topology is None:
        return 1
    if deadline is not None:
        # Engine reserve = max(10 s, nodes x 0.5 ms): the share for document assembly,
        # serialization, and history after a cut (plan §3.5; node count taken from the
        # topology, a deterministic input).
        deadline.widen_reserve(
            deadline.needs.reserve_s(len(topology.get("nodes") or ()))
        )
    # Client config for the state function only (H11): runs with a deadline only. The
    # topology build (`collect`) and the local CLI keep the default.
    client_config: Config | None = (
        state_function_config() if deadline is not None else None
    )
    # Deadline passed to each stage. Without a deadline there is no argument (the same call
    # as before, the same bytes).
    cutting: dict[str, Any] = {} if deadline is None else {"deadline": deadline}

    # Read before calling AWS. The order is the contract: giving --previous and
    # --out the same path is the natural use in the periodic batch ("update the
    # same file"), and if the write came first, history would use itself as the
    # baseline and report zero changes on every run.
    previous, previous_warning = (
        _load_previous(args.previous) if args.previous is not None else (None, None)
    )
    loaded = [_load_previous_topology(path) for path in args.previous_topology or ()]
    previous_topologies = [doc for doc, _warning in loaded]
    previous_topology_warnings = [warning for _doc, warning in loaded]
    # Utilization carry-over (ADR 0011 D13): read before calling AWS, for the same reason.
    # Carry-over input = whichever document with utilization has the later observation
    # (`carry_source`). Note: it is not used for history (`apply_history` below still gets
    # `previous`).
    kept, kept_warning = (
        _load_utilization_previous(args.utilization_previous)
        if args.utilization and args.utilization_previous is not None
        else (None, None)
    )
    usage_previous = carry_source(previous, kept)

    accounts = tuple(topology["scope"]["account_ids"])
    regions = tuple(topology["scope"]["regions"])
    if not accounts or not regions:
        print(
            "오류: 구조 스냅샷의 scope 가 비어 있다 — 관측할 (계정,리전)이 없다",
            file=sys.stderr,
        )
        return 1

    try:
        caller_account, _ = _caller_identity(args.profile)
    except (ClientError, BotoCoreError) as exc:
        print(
            f"오류: 호출자 신원 확인 실패({_error_code(exc)}) — "
            "프로필·SSO 세션을 확인하라",
            file=sys.stderr,
        )
        return 1
    cache = _SessionCache(
        profile=args.profile,
        role_name=args.role_name,
        caller_account=caller_account,
        external_id=args.external_id,
        config=client_config,
    )

    # No discovery here: the scope is exactly what the topology document gave.
    # Discovering again would create targets for accounts and regions added since
    # then that are not in the structure, and all of them would be dropped.
    scope = Scope(
        account_ids=accounts,
        regions=regions,
        resource_types=OBSERVED_RESOURCE_TYPES,
    )
    # The LB -> VPC Lambda (shared ENI) edge is reconnected from the functions in
    # the topology document even though the state stage does not read functions
    # (#152, ADR 0006 decision 15, zero AWS calls).
    # Note: the stage order defines what a cut point means (ADR 0011 D12): layer 1 -> layer 2
    # -> sources -> flow logs -> utilization. Utilization runs last, so it cannot eat into
    # monitoring time.
    with timer.phase("collect"):
        snapshot = collect(
            scope,
            cache.client,
            with_state=True,
            structure_lambdas=lb_targets.structure_lambdas(topology),
            **cutting,
        )
    # In the dev account the tier 1 and tier 2 profiles are separated on purpose
    # (docs/required-permissions.md section 1-2: the structure profile cannot read
    # metrics and the metrics profile cannot read tier 1, verified with four
    # controls). So the session is split here to read both tiers in one run.
    # Customer accounts do not pass this: the single stack A execution role has
    # both (default = same profile as tier 1).
    metric_cache = (
        cache
        if args.metrics_profile is None
        else _SessionCache(
            profile=args.metrics_profile,
            role_name=args.role_name,
            caller_account=caller_account,
            external_id=args.external_id,
            config=client_config,
        )
    )
    # The end of the window is the snapshot time (metrics._window). Reading the
    # clock again here would create a second wall-clock exception to invariant 2.
    # Called after tier 1, so tier 2 only asks about targets already read.
    with timer.phase("metrics"):
        metrics = (
            read_metrics(
                snapshot, metric_cache.client, at=snapshot.collected_at, **cutting
            )
            if args.metrics
            else None
        )
    # Read with the same profile as layer 1: everything is `Describe*`/`List*` and
    # unrelated to the permission axis of layer 2 (the metrics profile). A failure stays
    # `unknown` per kind and does not kill the observation (invariant 4).
    with timer.phase("sources"):
        sources = (
            SourceScan.not_scanned()
            if args.no_sources
            else detect_sources(scope, cache.client, snapshot=snapshot, **cutting)
        )
    # Flow logs use the same profile as layer 1 by default: the read-only
    # permission set of the dev account includes flow log reads
    # (`docs/required-permissions.md` §1-3). Customer accounts get them through the
    # parameters of the Stack A and B roles.
    flow_cache = (
        cache
        if args.flow_logs_profile is None
        else _SessionCache(
            profile=args.flow_logs_profile,
            role_name=args.role_name,
            caller_account=caller_account,
            external_id=args.external_id,
            config=client_config,
        )
    )
    with timer.phase("flow_logs"):
        reading = (
            read_flow_logs(
                snapshot,
                sources.flow_logs,
                flow_cache.client,
                at=snapshot.collected_at,
                **cutting,
            )
            if args.flow_logs
            else None
        )
    # Metrics are read with the layer-2 session, service quotas with the layer-1
    # session (permissions on the Stack A state role and Stack B member role,
    # `docs/required-permissions.md` §1-5). The amount of work is decided before
    # reading (ADR 0011 D8-D11), only from the structure, the previous document
    # (`--previous`, the source of long-cell carry-over and the quota turn; without
    # utilization, `--utilization-previous`, D13), the observation time, the install
    # values (`--install-*`) and the monitoring estimate of the same cycle.
    usage = (
        _utilization_stage(
            args,
            topology,
            snapshot,
            metric_cache=metric_cache,
            quota_cache=cache,
            previous=usage_previous,
            deadline=deadline,
            timer=timer,
        )
        if args.utilization
        else None
    )
    with timer.phase("build"):
        document, dropped = build_observation(
            snapshot,
            topology=topology,
            metrics=metrics,
            sources=sources,
            flow_logs=reading,
            utilization=usage.items if usage is not None else None,
            utilization_plan=usage.plan_doc if usage is not None else None,
            # Note: the observation time reuses the collector's clock. `collect.utc_now()` is the
            # observation-time exception to invariant 2 (the other is the deadline cut point,
            # `deadline.py`); reading the time separately here would add one more exception.
            observed_at=snapshot.collected_at,
            tool_version=snapshot.tool_version,
        )
    # History does not call AWS again: its only inputs are the document just built
    # and the previous document. So any number of runs on the same two documents
    # give the same bytes (invariant 2).
    with timer.phase("history"):
        report = apply_history(
            document,
            previous,
            tuple(t for t in (topology, *previous_topologies) if t is not None),
        )
    # Pre-publish mask (ADR 0006 O15, approved 2026-12-02). This is the only place.
    # It sits after history so that carried-over lines (`changes[]`, the old
    # document `was`) and carried-over quota reasons are scrubbed here too
    # (idempotent, and a fixed form, so carried-over lines keep the same bytes every
    # cycle). The state function calls this command too, so `state-latest.json`
    # passes through the same place.
    document = mask_foreign(document)

    text = dumps(document)
    out: Path = args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    if args.stats_out is not None:
        _write_stats(args, document, usage, deadline, timer, len(text.encode("utf-8")))
    if deadline is not None and deadline.cut_at is not None:
        # Note: a cut still returns rc 0 (the document stays within the contract, with a reason
        # for every gap). The cut is recorded in the document (reasons) and the stats; tell the
        # human first in one line.
        phase, unit = deadline.cut_at
        print(
            f"⚠ 시간 안전망 — {phase} 의 {unit}번째 단위에서 끊었다(마감 {deadline.seconds:.1f}초 · 엔진 예비 "
            f"{deadline.reserve_s:.1f}초) · 그 뒤 = 「확인하지 못한 영역」/「시간 부족」",
            file=sys.stderr,
        )

    counts: dict[str, int] = {}
    for observation in document["observations"]:
        counts[observation["status"]] = counts.get(observation["status"], 0) + 1
    partial = sum(1 for o in document["observations"] if o["partial"])
    failed = [c for c in document["coverage"] if c["status"] not in ("ok", "skipped")]

    print(f"관측 → {out}")
    print(
        f"대상 {len(document['observations'])} · "
        + " · ".join(f"{k} {counts.get(k, 0)}" for k in ("up", "down", "live", "none"))
        + f" · partial {partial}"
    )
    print(
        f"기준 구조 {document['run']['topology_collected_at']} · 관측 {document['run']['observed_at']}"
    )
    history = document["history"]
    if report.diffed:
        # Report the list counts separately. Printing only "list N" makes people read
        # it as "everything that happened in this interval". In fact it mixes rows
        # newly seen this time, rows carried from the last list, rows dropped past the
        # retention window and rows folded by flapping; merged, "records were
        # discarded" looks like "nothing changed" (same reason as splitting the four
        # tier 2 counts).
        print(
            f"이력 새 변경 {report.new_rows} · 목록 {len(document['changes'])}"
            f"(승계 {report.carried} · 창 밖 {report.dropped} · 상한 {report.capped}"
            f" · 접힘 {report.collapsed}) · "
            f"기준 {history['baseline_at']} · 해상도 {history['resolution_seconds']}s"
            + (" · 오래된 기록 버림(보존 창 또는 상한)" if history["truncated"] else "")
        )
        if report.shaped or report.unshaped:
            # Report separately how many removals have no picture: on screen those rows
            # show as text only.
            print(
                f"이력 없어진 것 {report.shaped + report.unshaped} — 모습 적음 {report.shaped} · "
                f"모습 없음 {report.unshaped}"
            )
        # Print zero too. Without this line "a screen that went quiet because
        # permissions disappeared" and "a screen with really no changes" look the
        # same. Not recording unread cells as resource_removed is better, but if they
        # are not counted people read the silence as "all clear" (the same pattern as
        # a defect a real account caught earlier).
        print(
            f"이력 제외 {report.excluded} — 못 읽은 칸 {report.unread} · "
            f"2층 차이 {report.layer_changed} · 범위 밖 {report.out_of_scope} · "
            f"칸 미상 {report.unknown_cell} · 값 없는 연결 {report.unmeasured} · "
            f"삭제 중 {report.deleting}"
        )
    else:
        print(
            f"이력 기준선 = 이번 관측(비교할 직전 관측이 없다) · 목록 {len(document['changes'])} — "
            "다음 실행에 --previous 로 이 파일을 주면 변경이 쌓인다"
        )
    for warning in (previous_warning, *previous_topology_warnings, *report.warnings):
        if warning:
            print(f"⚠ 이력 {warning}", file=sys.stderr)
    if kept_warning:
        print(f"⚠ 사용량 {kept_warning}", file=sys.stderr)
    if metrics is not None:
        # Report the four counts separately. Merged, "metrics are quiet", "metrics
        # could not be read" and "this type has no metric" become one lump that people
        # read as "no flow" (O7-1 pitfall 1: a wrong dimension constant gives the same
        # screen).
        flowing = quiet = unknown = unread = 0
        for observation in document["observations"]:
            evidence = observation["evidence"] or {}
            if any(
                r.get("api") == METRIC_API
                for r in observation.get("partial_reasons") or ()
            ):
                # Measured 2026-09-23: running without --metrics-profile put all 21
                # targets here while the other three counts were all 0, so the screen
                # looked as if tier 2 had nothing to see. Unread targets are counted
                # separately (the coverage warnings below repeat the reason per type).
                # Not only permission problems land here: targets that could not even
                # be asked because tier 1 gave no dimension value (our own defect) land
                # in the same cell, which is why calling it "blocked" would be a lie.
                unread += 1
                continue
            if not evidence.get("metric"):
                continue  # Type or shape with no metric ("none" in O7): not tier 2 work
            if observation["status"] == "live":
                flowing += 1
            elif evidence.get("datapoints") is None:
                unknown += 1
            else:
                quiet += 1
        print(
            f"2층 지표 창 {metrics.window_seconds}s/{PERIOD_SECONDS}s — "
            f"흐름 {flowing} · 조용함 {quiet} · 확인 불가 {unknown} · 못 읽음 {unread}"
        )
        for warning in metrics.warnings:
            # Warnings contain target ids, which contain account IDs; never print
            # them as is.
            print(
                f"⚠ 2층 {_mask_log(warning)}",
                file=sys.stderr,
            )
    if usage is not None and usage.stats is None:
        # Utilization stage defect: already reported above (at the boundary) with the stack.
        # The summary line also avoids normal-path words such as "calculating".
        print(
            f"사용량 단계 failed — 사용량을 계산하지 못했다(도구 결함 {usage.failure}) · 대상 {len(usage.items)} · 모니터링은 그대로 게시한다"
        )
    elif usage is not None:
        # Report "quota read from the account", "divided by the default" and "could
        # not read" separately. Merged, an account without the permission looks like a
        # percentage of its own account quota (D5; human profiles in the dev account
        # lack this permission).
        measures = [m for item in usage.items for m in item["measures"]]
        sources_seen: dict[str, int] = {}
        for m in measures:
            if m.get("quota_code"):
                key = m["limit_source"] + ("(이유 있음)" if "limit_reason" in m else "")
                sources_seen[key] = sources_seen.get(key, 0) + 1
        stats, plan = usage.stats, usage.stats.plan
        print(
            f"사용량 대상 {len(usage.items)} · 측정 {len(measures)} — "
            f"못 읽음 {sum(1 for m in measures if 'unread' in m)} · "
            # 2026-10-26: traffic has no quota, so "quota ?" counts only count-quota
            # measures.
            f"한도 ? {sum(1 for m in measures if m['limit'] is None and m['kind'] == 'count')} · 서비스 한도 "
            + (
                " · ".join(f"{k} {n}" for k, n in sorted(sources_seen.items()))
                or "없음"
            )
        )
        # Note: report the level, the amount computed in parts, and the kinds of "no value"
        # cells separately (ADR 0011 D8-D11, observation 1.19.0). Merged, "calculating
        # (waiting for its turn)", "over budget (skipped on purpose)", and "previous value
        # (tried to recompute and failed)" become one lump, and people read all of them as
        # "could not read".
        print(
            f"사용량 단계 {plan.level}(한 바퀴 {plan.round_cycles}주기 · 예산 {plan.budget_s:.1f}초 · "
            f"계획 {plan.planned_s:.1f}초 · 모니터링 추정 {plan.monitor_s:.1f}초) · "
            f"이번 요청 점 {plan.points:,} · 호출 {plan.calls} · "
            f"긴 칸 새로 {stats.refreshed_long}/{plan.long_total} · 계산 중 {stats.pending} · "
            f"규모 초과 측정 {stats.over_budget} · 이전 값 {stats.refresh_unread} · 창 못 읽음 {stats.window_unread} · "
            f"한도 키 읽음 {stats.quota_read}(차례 {plan.quota_due} · 못 읽음 {stats.quota_failed}) · "
            f"한도 확인 중 {stats.quota_pending}"
            + (
                f" · 시간 부족 창 {stats.timed_out} · 끊긴 한도 키 {stats.quota_cut}"
                f"(단위 {stats.done_units}/{len(plan.units)})"
                if stats.done_units < len(plan.units)
                else ""
            )
        )
        # Report the carry-over input (ADR 0011 D13), so one line answers "why is it still
        # calculating after turning it back on" (previous document, copy, or none).
        source = (usage_previous or {}).get("run") or {}
        print(
            "사용량 이월 재료 — "
            + (
                "없음(처음 켬과 같다)"
                if usage_previous is None
                else "직전 문서"
                if usage_previous is previous
                else f"사용량을 실은 마지막 문서(사본 · 관측 {source.get('observed_at')})"
            )
        )
    if reading is not None:
        # Keep "could not read" apart from "covered by a duplicate". A covered log is
        # one whose VPC another log already read, so the customer has nothing to do.
        # Merged, a customer with two logs enabled would be told one could not be
        # read. Log ids and destinations are not printed.
        covered = sum(1 for r in reading.resources if r.why_code == "duplicate_covered")
        unread_codes: dict[str, int] = {}
        for result in reading.resources:
            if not result.used and result.why_code not in (None, "duplicate_covered"):
                unread_codes[result.why_code] = unread_codes.get(result.why_code, 0) + 1
        by_subnet = sum(len(o.get("by_subnet") or ()) for o in document["observations"])
        print(
            f"흐름 로그 {len(reading.resources)}개 — 사용 {sum(1 for r in reading.resources if r.used)} · "
            f"못 읽음 {sum(unread_codes.values())} · 중복으로 덮임 {covered} · "
            f"왕복 근거 {len(reading.proofs)}(서브넷 선 {by_subnet}) · 호출 {reading.calls}"
        )
        if unread_codes:
            print(
                "⚠ 흐름 로그 못 읽은 이유 — "
                + " · ".join(f"{code} {n}" for code, n in sorted(unread_codes.items())),
                file=sys.stderr,
            )
    # Optional evidence sources (ADR 0009 D2): print the four counts separately.
    # Merged, "the customer did not enable it", "we could not detect it" and "the
    # resource does not exist at all" become one lump that people read as "it is
    # off, so tell them to turn it on" (same rule as the pill and banner on screen).
    if args.no_sources:
        print(
            "출처 탐지 건너뜀(--no-sources) — 산출물의 sources 는 빈 배열이고 알약이 안 나온다"
        )
    else:
        rows = document["sources"]
        # A zero denominator means "no such resource". Counting it as off would tell
        # people to enable something that cannot be enabled.
        absent = [
            r
            for r in rows
            if r["state"] == "off"
            and (r.get("scope") or {"total_ids": 1})["total_ids"] == 0
        ]
        on = [r for r in rows if r["state"] == "on"]
        print(
            f"출처 {len(rows)}종 — 켜짐 {len(on)}(우리가 씀 {sum(1 for r in on if r['used'])}) · "
            f"꺼짐 {sum(1 for r in rows if r['state'] == 'off') - len(absent)} · "
            f"확인 못함 {sum(1 for r in rows if r['state'] == 'unknown')} · "
            f"해당 자원 없음 {len(absent)}"
        )
        if not rows:
            # Silence must not be read as "all off": detection may not have run at all.
            print(
                "⚠ 출처 0종 — 탐지가 아무것도 돌려주지 않았다(개발 결함일 수 있다)",
                file=sys.stderr,
            )
        for row in rows:
            if row["state"] == "unknown":
                print(
                    f"⚠ 출처 {row['kind']} = 확인 못함 ({_mask_log(str(row.get('why')))})",
                    file=sys.stderr,
                )
    if dropped:
        # Do not swallow this: new resources that are not in the structure are
        # information in themselves.
        print(
            f"⚠ 구조 스냅샷에 없어 버린 대상 {len(dropped)}개 — 구조를 다시 수집하라",
            file=sys.stderr,
        )
    # O10, the human part: say "only partly read" first, one line per place. Listing
    # only the per-type warnings below makes people read "this account could not be
    # read" and go back to recheck what was in fact read.
    tally: dict[tuple[str, str], list[int]] = {}
    for row in document["coverage"]:
        if row["layer"] != "describe":
            continue
        counted = tally.setdefault((row["account_id"], row["region"] or "-"), [0, 0])
        counted[1] += 1
        if row["status"] == "ok":
            counted[0] += 1
    for (account_id, region), (ok, total) in sorted(tally.items()):
        if ok != total:
            print(
                f"⚠ {_mask(account_id)}/{region} — {total}종 중 {ok}종만 읽었다",
                file=sys.stderr,
            )
    for entry in failed:
        reason = entry["reason"] or {}
        # Without the type it reads as "tier 1 of that place was blocked entirely",
        # exactly the misreading O10 set out to remove (measured 2026-09-23: six lines
        # for one account all read .../us-east-1/describe = denied, while four types
        # were in fact read in the same place).
        print(
            f"⚠ {_mask(entry['account_id'])}/{entry['region']}"
            f"/{entry['resource_type']}/{entry['layer']}"
            f" = {entry['status']} ({reason.get('code')}, {reason.get('api')})",
            file=sys.stderr,
        )
    return 0


def _utilization_stage(
    args: argparse.Namespace,
    topology: dict[str, Any],
    snapshot: Any,
    *,
    metric_cache: _SessionCache,
    quota_cache: _SessionCache,
    previous: dict[str, Any] | None,
    deadline: Deadline | None,
    timer: PhaseTimer,
) -> UtilizationResult:
    """Run the utilization stage. This is a boundary (plan §6.3, ADR 0011 D12, decision 3:
    "utilization never stops monitoring").

    Metrics are read with the layer-2 session and service quotas with the layer-1 session
    (permissions attached to the stack A state role and the stack B member role,
    `docs/required-permissions.md` §1-5). The amount of work is fixed before reading
    (ADR 0011 D8-D11), from only the topology, the carry-over input (`previous` = the
    document with utilization chosen by `carry_source`: the previous document, or
    `--utilization-previous` when that one has no utilization, D13), the observation time,
    the installation values (`--install-*`), and the monitoring estimate for the same cycle.

    Note: this wraps `compute_utilization` and the check run before its result goes into the
    document (`observe.check_utilization`). Any exception other than `ReadOnlyViolation`
    (invariant 1; a defect, not a partial failure) and `DeadlineReached` (already handled
    inside the stage; if it gets here, it is sent out of the engine) becomes "could not
    compute utilization" (`utilization_plan.level = failed`) and is published together with
    monitoring. This does not hide the defect: one log line plus the stack, and the screen's
    "!" shows "tool problem" (U11). It is a narrow exception to "defects are never
    swallowed" (utilization stage only).
    """
    install = Install(
        timeout_s=args.install_timeout_seconds, memory_mb=args.install_memory_mb
    )
    # Flow logs require layer 2 (above), so for now use the same factor as layer 2 on
    # (to be split in M1, plan §3.5).
    monitor_s = monitor_estimate(topology, metric=args.metrics)
    with timer.phase("utilization"):
        try:
            usage = compute_utilization(
                topology,
                snapshot,
                metric_factory=metric_cache.client,
                quota_factory=quota_cache.client,
                at=snapshot.collected_at,
                previous=previous,
                install=install,
                monitor_s=monitor_s,
                deadline=deadline,
                timer=timer,
            )
            check_utilization(usage.items, usage.plan_doc, topology)
            return usage
        except (ReadOnlyViolation, DeadlineReached):
            raise
        except Exception as exc:  # noqa: BLE001 — utilization stage boundary (see header); other stages re-raise
            stack = traceback.format_exc()
            print(
                f"사용량 단계 결함(개발) — {type(exc).__name__} · 사용량은 「계산하지 못함」으로 적고 모니터링은 그대로 게시한다",
                file=sys.stderr,
            )
            # The stack may contain target IDs (account IDs); do not print them as-is (§0).
            print(
                _mask_log(stack),
                file=sys.stderr,
            )
            return failed_utilization(
                topology,
                snapshot,
                at=snapshot.collected_at,
                error=exc,
                previous=previous,
                install=install,
                monitor_s=monitor_s,
            )


def _write_stats(
    args: argparse.Namespace,
    document: dict[str, Any],
    usage: UtilizationResult | None,
    deadline: Deadline | None,
    timer: PhaseTimer,
    size: int,
) -> None:
    """Write `--stats-out`: statistics for this run (input for `NETTOPO_CYCLE` in plan §7.4;
    outside the document).

    Note: no accounts, ARNs, or resource IDs; only counts, seconds, and stage names.
    """
    stats: dict[str, Any] = {
        "layers": {
            "metric": bool(args.metrics),
            "flow_log": bool(args.flow_logs),
            "utilization": bool(args.utilization),
        },
        "deadline_s": None if deadline is None else round(deadline.seconds, 1),
        "reserve_s": None if deadline is None else round(deadline.reserve_s, 1),
        "left_s": None if deadline is None else round(deadline.left(), 1),
        "cut": None
        if deadline is None or deadline.cut_at is None
        else {"phase": deadline.cut_at[0], "unit": deadline.cut_at[1]},
        "steps": None if deadline is None else deadline.steps,
        "phase_s": timer.rounded(),
        "util_cpu_s": round(timer.cpu.get("utilization", 0.0), 1),
        "observations": len(document["observations"]),
        "coverage_unread": sum(
            1 for c in document["coverage"] if c["status"] not in ("ok", "skipped")
        ),
        "bytes": size,
    }
    if usage is not None and usage.stats is None:
        stats.update(level="failed", failure=usage.failure)
    elif usage is not None:
        st, plan = usage.stats, usage.stats.plan
        stats.update(
            level=plan.level,
            round_cycles=plan.round_cycles,
            planned_s=round(plan.planned_s, 1),
            budget_s=round(plan.budget_s, 1),
            monitor_est_s=round(plan.monitor_s, 1),
            points=plan.points,
            calls=plan.calls,
            long_new=st.refreshed_long,
            long_total=plan.long_total,
            pending=st.pending,
            over_budget=st.over_budget,
            timed_out=st.timed_out,
            refresh_unread=st.refresh_unread,
            quota_read=st.quota_read,
            quota_failed=st.quota_failed,
            quota_pending=st.quota_pending,
            quota_cut=st.quota_cut,
            units=len(plan.units),
            units_done=st.done_units,
        )
    target: Path = args.stats_out
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(stats, ensure_ascii=False, sort_keys=True), "utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "collect":
            return _run_collect(args)
        if args.command == "observe":
            return _run_observe(args)
    except ReadOnlyViolation as exc:
        # The guard firing means a write call slipped into the collection code. This
        # is not a partial failure.
        print(f"읽기 전용 위반: {exc}", file=sys.stderr)
        return 2
    print(f"오류: 알 수 없는 명령 {args.command}", file=sys.stderr)
    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
