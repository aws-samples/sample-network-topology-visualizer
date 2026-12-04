"""The `state-latest.json` the state function publishes carries no other account's
number (ADR 0006 O15, user approval 2026-12-02).

What a person runs into: whoever receives the page link downloads this file as is
through the signed URL. The masking lives in the engine (at the end of
`nettopo observe`) and this function only calls that command, so this test runs
the real engine (the other handler tests use an engine double,
`test_state_handler.py`).
No AWS is touched: S3 is the handler tests' double, layer 1 is the engine tests'
fake (`engine/tests/fakes.py`).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import handler as h
import test_state_handler as T

ENGINE_TESTS = Path(__file__).resolve().parents[2] / "engine" / "tests"
if str(ENGINE_TESTS) not in sys.path:
    sys.path.insert(0, str(ENGINE_TESTS))

from fakes import (  # noqa: E402 — imported after adding the path above
    ACCOUNT,
    OUTSIDER,
    PARTNER,
    PEERINGS,
    REGION,
    TRANSIT_GATEWAY_ATTACHMENTS,
    FakeEc2,
    client_error,
)

from nettopo import cli  # noqa: E402

ACCT = re.compile(r"(?<![0-9A-Za-z_-])[0-9]{12}(?![0-9A-Za-z_])")
GONE_ATTACH = "tgw-attach-0aaa1111bbbb8888"
GONE_PEERING = "pcx-0ccc3333dddd3333"
DENIED = (
    f"User: arn:aws:sts::{ACCOUNT}:assumed-role/Reader/jane.doe is not authorized to perform "
    f"ec2:DescribeNatGateways on arn:aws:ec2:{REGION}:{OUTSIDER}:natgateway/*"
)


class _Sts:
    def get_caller_identity(self):
        return {"Account": ACCOUNT, "Arn": "arn:aws:sts::secret:secret"}


def _engine_world(monkeypatch, ec2: FakeEc2, times: list[str]) -> None:
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_REGION"):
        monkeypatch.delenv(name, raising=False)
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "dummy")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setattr(
        cli,
        "read_only_client",
        lambda service, **_: _Sts() if service == "sts" else ec2,
    )
    real = cli.collect

    def collect(scope, client_factory, **kwargs):
        kwargs["clock"] = lambda: times.pop(0)
        return real(scope, client_factory, **kwargs)

    monkeypatch.setattr(cli, "collect", collect)


def test_the_published_state_carries_no_foreign_account(monkeypatch, tmp_path):
    """A cycle where a TGW attachment (owner outside the scope) and a peering
    (accepter outside the scope) present in the previous structure (S1) are gone
    from the current one (S2), and the NAT read is denied with a message containing
    another account's number and a session name. The published file has zero
    out-of-scope 12-digit numbers and zero session names."""
    times = [
        "2026-09-24T06:55:00Z",  # structure S1
        "2026-09-24T07:00:00Z",  # previous observation
        "2026-09-24T07:03:00Z",  # structure S2
        "2026-09-24T07:05:00Z",  # this cycle
    ]
    _engine_world(monkeypatch, FakeEc2(), times)
    s1, first = tmp_path / "s1.json", tmp_path / "first.json"
    assert (
        cli.main(
            ["collect", "--region", REGION, "--accounts", ACCOUNT, "--out", str(s1)]
        )
        == 0
    )
    assert cli.main(["observe", "--topology", str(s1), "--out", str(first)]) == 0
    gone = FakeEc2(
        errors={
            "describe_nat_gateways": client_error(
                "UnauthorizedOperation", "DescribeNatGateways", DENIED
            )
        },
        transit_gateway_attachments=[
            a
            for a in TRANSIT_GATEWAY_ATTACHMENTS
            if a["TransitGatewayAttachmentId"] != GONE_ATTACH
        ],
        peerings=[p for p in PEERINGS if p["VpcPeeringConnectionId"] != GONE_PEERING],
    )
    _engine_world(monkeypatch, gone, times)
    s2 = tmp_path / "s2.json"
    assert (
        cli.main(
            ["collect", "--region", REGION, "--accounts", ACCOUNT, "--out", str(s2)]
        )
        == 0
    )

    s3 = T._FakeS3(
        {
            h.CONTROL_KEY: T._control(),
            h.STRUCTURE_LATEST_KEY: s2.read_bytes(),
            h.STRUCTURE_PREVIOUS_KEY: s1.read_bytes(),
            h.STATE_LATEST_KEY: first.read_bytes(),
        }
    )
    T._install(monkeypatch, tmp_path / "work", s3)
    monkeypatch.setattr(h, "_observe", cli.main)  # real engine: undo the handler double
    h.handler({"time": T.EVENT_TIME})

    body = s3.objects[h.STATE_LATEST_KEY].decode("utf-8")
    assert body != first.read_text(encoding="utf-8"), "이 주기가 게시되지 않았다"
    assert PARTNER in s1.read_text() and OUTSIDER in s1.read_text(), (
        "구조에 남의 번호가 없어 미측정"
    )
    assert sorted(set(ACCT.findall(body)) - {ACCOUNT}) == [], (
        "게시 파일에 scope 밖 계정 번호"
    )
    assert "jane.doe" not in body, "게시 파일에 세션 이름"
    doc = json.loads(body)
    shaped = [
        c for c in doc["changes"] if c["kind"] == "resource_removed" and "was" in c
    ]
    assert {
        c["target_id"].rsplit("/", 1)[-1] for c in shaped if c["target_kind"] == "node"
    } >= {
        GONE_ATTACH,
        GONE_PEERING,
    }, "없어진 것의 모습이 없다 — `was` 경로가 미측정"
    assert any(
        "assumed-role/Reader/…" in ((c.get("reason") or {}).get("message") or "")
        for c in doc["coverage"]
    )
    # The archive key has the same bytes too (the same masked document)
    assert s3.objects[T.STATE_KEY].decode("utf-8") == body
