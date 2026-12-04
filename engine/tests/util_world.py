"""사용량을 켠 `nettopo observe` 를 가짜 AWS 로 끝까지 돌리는 세계(관측 1.19.0 · 계획 §12 결정론 · E18 · E24).

CLI 의 AWS 입구(`_caller_identity` · 세션 · 클라이언트 · 1층 `collect`)만 가짜로 바꾸고 나머지(계획 · 실행 · 조립 · 문서 · 이력 ·
직렬화)는 제품 코드 그대로 돈다. 지표 = `util_golden.SyntheticCloudWatch`(계열 이름의 sha256 으로 정한 결정론 값 · 어느 창에서 물어도
같은 단위는 같은 값) · 한도 = `FakeServiceQuotas`(계정 값 없음 · AWS 기본값만).

**하위 프로세스로도 돈다**(E18 — `PYTHONHASHSEED` 가 다른 두 프로세스의 바이트를 견준다 · 한 프로세스 안의 두 번은 문자열 해시 순서에
기대는 누수를 원리적으로 못 잡는다):

    python engine/tests/util_world.py <작업 폴더> <관측 시각> [<직전 문서>] [-- <observe 추가 인자>…]

계정 = 마스킹된 예시 계열(`111122223333` · 불변식 ⑤). 네트워크 0 — 모든 클라이언트가 가짜다.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from fakes import (  # noqa: E402 — 위 경로를 넣은 뒤에 임포트한다(스크립트로도 돈다)
    ACCOUNT,
    REGION,
    FakeAws,
    FakeServiceQuotas,
    factory,
)
from util_golden import CallLog, SyntheticCloudWatch, _defaults  # noqa: E402

from nettopo import cli  # noqa: E402
from nettopo.collect import SUPPORTED_RESOURCE_TYPES, collect  # noqa: E402
from nettopo.model import Scope  # noqa: E402

STRUCTURE_AT = "2026-10-04T11:00:00Z"
AT = "2026-10-04T12:00:30Z"


def structure() -> dict[str, Any]:
    """가짜 계정 전체의 구조 문서(수집기 출력 그대로 · 결정론)."""
    scope = Scope(
        account_ids=(ACCOUNT,),
        regions=(REGION,),
        resource_types=SUPPORTED_RESOURCE_TYPES,
    )
    return collect(
        scope, factory(FakeAws()), clock=lambda: STRUCTURE_AT, with_state=False
    ).to_document()


class _Session:
    def __init__(self, account_id: str) -> None:
        self.account_id = account_id


@contextlib.contextmanager
def fake_aws(at: str, *, quotas: FakeServiceQuotas | None = None) -> Iterator[CallLog]:
    """CLI 의 AWS 입구를 가짜로 — 1층 = `FakeAws`(관측 시각 고정) · 지표 = 합성 계열 · 한도 = 기본값만. 나올 때 되돌린다."""
    log = CallLog()
    limits = quotas or FakeServiceQuotas(defaults=_defaults())
    real_collect = collect

    def fake_collect(scope: Scope, _factory: Any, **kwargs: Any) -> Any:
        return real_collect(scope, factory(FakeAws()), clock=lambda: at, **kwargs)

    def fake_client(
        service: str, *, session: Any = None, region_name: str | None = None, **_: Any
    ) -> Any:
        if service == "service-quotas":
            return limits
        if service == "cloudwatch":
            return SyntheticCloudWatch(session.account_id, str(region_name), log)
        raise AssertionError(f"가짜 세계에 없는 서비스: {service}")

    saved = {
        name: getattr(cli, name)
        for name in (
            "_caller_identity",
            "collect",
            "read_only_session",
            "assume_role_session",
            "read_only_client",
        )
    }
    cli._caller_identity = lambda _profile: (ACCOUNT, "arn:aws:sts::example")  # type: ignore[assignment]
    cli.collect = fake_collect  # type: ignore[assignment]
    cli.read_only_session = lambda **_kw: _Session(ACCOUNT)  # type: ignore[assignment]
    cli.assume_role_session = lambda *, role_arn, **_kw: _Session(  # type: ignore[assignment]
        role_arn.split(":")[4]
    )
    cli.read_only_client = fake_client  # type: ignore[assignment]
    try:
        yield log
    finally:
        for name, value in saved.items():
            setattr(cli, name, value)


def observe(
    workdir: Path,
    at: str,
    *,
    previous: Path | None = None,
    extra: tuple[str, ...] = (),
    topology: dict[str, Any] | None = None,
    quotas: FakeServiceQuotas | None = None,
    utilization: bool = True,
    name: str | None = None,
) -> tuple[int, Path]:
    """사용량을 켠 관측 한 주기 — `(종료 코드, 산출물 경로)`. 구조 문서는 `workdir/topology.json` 에 쓴다(없을 때만).

    `utilization=False` = 같은 세계의 사용량 끈 주기(시간 안전망 시험의 「모니터링 바이트 == 사용량 끔」 대조) · `name` = 산출물 파일 이름."""
    workdir.mkdir(parents=True, exist_ok=True)
    topo_path = workdir / "topology.json"
    if topology is not None or not topo_path.exists():
        topo_path.write_text(
            json.dumps(topology or structure(), ensure_ascii=False), encoding="utf-8"
        )
    out = workdir / (name or f"observation-{at.replace(':', '')}.json")
    argv = [
        "observe",
        "--topology",
        str(topo_path),
        "--out",
        str(out),
        *(["--utilization"] if utilization else []),
        "--no-sources",
        *extra,
    ]
    if previous is not None:
        argv += ["--previous", str(previous)]
    with fake_aws(at, quotas=quotas):
        rc = cli.main(argv)
    return rc, out


def _main(argv: list[str]) -> int:
    """하위 프로세스 입구 — 결정론 시험만 쓴다. 산출물 경로를 한 줄 찍는다."""
    extra: tuple[str, ...] = ()
    if "--" in argv:
        cut = argv.index("--")
        argv, extra = argv[:cut], tuple(argv[cut + 1 :])
    workdir, at = Path(argv[0]), argv[1]
    previous = Path(argv[2]) if len(argv) > 2 else None
    # 실제 자격증명·프로필이 새어 들어오지 못하게(engine/tests/conftest.py 의 isolated_credentials 와 같은 전제)
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION"):
        os.environ.pop(name, None)
    os.environ.update(
        {
            "AWS_ACCESS_KEY_ID": "dummy",
            "AWS_SECRET_ACCESS_KEY": "dummy",  # pragma: allowlist secret
            "AWS_SESSION_TOKEN": "dummy",
            "AWS_DEFAULT_REGION": "us-east-1",
            "AWS_EC2_METADATA_DISABLED": "true",
        }
    )
    if os.environ.get("NETTOPO_TEST_TICK"):
        # 시간 안전망 시험(E9 · 프로세스 갈라 재기) — 가짜 시계가 단위마다 1 초 · 단위 필요 시간 1 초 · 엔진 예비 0 → 마감 D = 끊긴 자리 D − 1
        from nettopo import deadline as clock_mod

        clock_mod.CLOCK = Tick()
        clock_mod.NEEDS = UNIT_NEEDS
    rc, out = observe(workdir, at, previous=previous, extra=extra)
    print(out)
    return rc


class Tick:
    """가짜 단조 시계 — 읽을 때마다 1 초(마감은 단위마다 한 번 읽는다 → 「단위마다 정해진 만큼」 흐른다 · 계획 §12)."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        self.t += 1.0
        return self.t


def _unit_needs() -> Any:
    from nettopo.deadline import Needs

    return Needs(
        call_s=1.0,
        quota_s=1.0,
        pair_chunk_s=1.0,
        lookup_s=1.0,
        engine_reserve_s=0.0,
        build_per_node_s=0.0,
    )


UNIT_NEEDS = _unit_needs()


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
