"""게시 전 가리개(ADR 0006 O15 · 사용자 승인 2026-12-02) — 관측 문서 파일 자체에 남의 계정 번호·사람 세션 이름이 없는가.

사람이 겪는 일: 페이지 링크를 받은 사람은 서명 URL 로 `state-latest.json` 을 **파일 그대로** 받을 수 있다. 화면이 가려도 파일에
수집하지 않은 계정 번호(피어링 상대 · TGW 소유자)나 로컬 실행자의 사용자 이름(오류 문장의 `assumed-role/<역할>/<세션>`)이 있으면
그대로 샌다. 여기서 재는 것:

- CLI `observe` 의 산출물(상태 함수도 같은 명령을 부른다)에 scope 밖 12자리가 0개 — 오류 문장 · 없어진 TGW 어태치먼트·피어링의 `was` ·
  이월한 한도 사유 · 세션 이름이 든 ARN
- 수집한 계정 · UUID 꼬리(하이픈 뒤 12자리)는 그대로 · 세션 이름은 가리고 역할 이름은 남긴다
- 두 번 돌리면 같은 바이트 · 이어받은 줄은 주기를 건너도 같은 바이트 · 가리기 전 옛 문서에서 이어받은 줄도 씻긴다

AWS 를 타지 않는다(`test_cli.py` 와 같은 가짜).
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from fakes import (
    ACCOUNT,
    OUTSIDER,
    PARTNER,
    PEERINGS,
    REGION,
    TRANSIT_GATEWAY_ATTACHMENTS,
    FakeEc2,
    FakeServiceQuotas,
    client_error,
)
from test_cli import _fixed_clock, _observe_args, _patch_clients, _run
from test_utilization_budget import (
    SG_CODE,
    T0,
    _slot,
    as_previous,
    measures,
    run,
    sgs,
    stamp,
    world,
)

from nettopo import cli
from nettopo.redact import (
    ACCOUNT_IN_TEXT,
    mask_account,
    mask_foreign,
    mask_sessions,
    mask_text,
)

SCHEMA = json.loads(
    (
        Path(__file__).resolve().parents[2] / "schema" / "observation.schema.json"
    ).read_text(encoding="utf-8")
)
GONE_ATTACH = "tgw-attach-0aaa1111bbbb8888"  # TGW 소유자 = PARTNER(scope 밖)
GONE_PEERING = "pcx-0ccc3333dddd3333"  # 수락자 = OUTSIDER(scope 밖)
UUID_TAIL = "0f0e0d0c-0aaa-1111-bbbb-888899990000"  # 마지막 마디가 숫자 12자리 — 계정 번호가 아니다
PERSON = "jane.doe@example.com"
ROLE = "AWSReservedSSO_NetworkRead_abc123"
DENIED = (
    f"User: arn:aws:sts::{ACCOUNT}:assumed-role/{ROLE}/{PERSON} is not authorized to perform: "
    f"ec2:DescribeNatGateways on resource arn:aws:ec2:{REGION}:{OUTSIDER}:natgateway/* "
    f"(gateway {UUID_TAIL})."
)


def _foreign(text: str, keep: set[str]) -> list[str]:
    return sorted({m for m in ACCOUNT_IN_TEXT.findall(text) if m not in keep})


# ── 글 하나 ───────────────────────────────────────────────────────────────────


def test_a_text_keeps_collected_accounts_and_uuid_tails_and_masks_the_rest():
    out = mask_text(DENIED, {ACCOUNT})
    assert _foreign(out, {ACCOUNT}) == []
    assert f"arn:aws:sts::{ACCOUNT}:" in out, "수집한 계정까지 가렸다"
    assert f":{mask_account(OUTSIDER)}:natgateway/" in out
    assert UUID_TAIL in out, "UUID 꼬리를 계정 번호로 봤다(하이픈 예외)"
    assert PERSON not in out and "jane" not in out
    assert f"assumed-role/{ROLE}/… is not authorized" in out, "역할 이름은 남겨야 한다"
    assert out.endswith(f"(gateway {UUID_TAIL}).")
    assert mask_text(out, {ACCOUNT}) == out, "다시 가리면 달라진다(멱등 아님)"


def test_the_fixed_form_does_not_avoid_collisions():
    """같은 앞4·뒤4 를 가진 두 번호도 같은 글자 — 충돌을 피하려고 자릿수를 늘리면 다른 번호가 섞인 문서마다 글자가 바뀐다."""
    a, b = (
        "4444" + "1111" + "6666",
        "4444" + "2222" + "6666",
    )  # 리터럴 12자리를 두지 않는다(계정ID 검사)
    assert mask_text(f"{a} {b}") == f"{mask_account(a)} {mask_account(a)}"
    assert mask_account(a) == a[:4] + "…" + a[-4:]


def test_a_number_reads_the_same_whatever_else_the_document_holds():
    """렌더러식 번호표(문서마다 정렬해 충돌을 피한다)를 들이면 이웃 번호가 하나 늘 때 같은 번호의 글자가 바뀐다 — 이어받은 줄이 흔들린다."""
    a, b = (
        "4444" + "2222" + "6666",
        "4444" + "1111" + "6666",
    )  # b 가 정렬상 앞 · 앞4·뒤4 가 같다
    alone = mask_foreign({"scope": {"account_ids": []}, "row": a})
    crowded = mask_foreign({"scope": {"account_ids": []}, "row": a, "other": b})
    assert alone["row"] == crowded["row"] == mask_account(a)


def test_other_human_names_in_arns_are_masked():
    text = (
        f"arn:aws:iam::{ACCOUNT}:user/ops/alice is not authorized · "
        f"arn:aws:sts::{ACCOUNT}:federated-user/bob, AROAEXAMPLEEXAMPLE1234:carol."
    )
    out = mask_text(text, {ACCOUNT})
    for name in ("alice", "ops/", "bob", "carol"):
        assert name not in out, (name, out)
    assert ":user/… is" in out and ":federated-user/…," in out
    assert "AROAEXAMPLEEXAMPLE1234:…." in out


def test_keys_are_masked_and_numbers_are_not_touched():
    doc = {
        "scope": {"account_ids": [ACCOUNT]},
        "x": {OUTSIDER: 1, ACCOUNT: 2, "n": 999900001111},
    }
    out = mask_foreign(doc)
    assert out["x"] == {mask_account(OUTSIDER): 1, ACCOUNT: 2, "n": 999900001111}
    assert doc["x"][OUTSIDER] == 1, "입력을 바꿨다"


def test_a_document_without_scope_masks_every_account():
    assert mask_foreign({"m": ACCOUNT}) == {"m": mask_account(ACCOUNT)}


# ── CLI observe 끝 — 오류 문장 · 없어진 것의 모습 · 이어받은 줄 ─────────────────


def _removed_world() -> FakeEc2:
    return FakeEc2(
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


def _cycle(monkeypatch, tmp_path) -> dict[str, Any]:
    """구조 S1 → 관측(직전) → S2(어태치먼트·피어링 삭제 + NAT 읽기 거부) → 관측 2번 · 이어받는 관측 1번 — 바이트를 돌려준다."""
    _patch_clients(monkeypatch)
    _fixed_clock(
        monkeypatch,
        [
            "2026-09-01T00:00:00Z",
            "2026-09-01T00:05:00Z",
            "2026-09-01T00:10:00Z",
            "2026-09-01T00:15:00Z",
            "2026-09-01T00:15:00Z",
            "2026-09-01T00:20:00Z",
            "2026-09-01T00:20:00Z",
        ],
    )
    rc, s1 = _run(tmp_path, region=REGION)
    assert rc == 0
    first = tmp_path / "obs1.json"
    assert cli.main(_observe_args(s1, first)) == 0
    assert PARTNER in s1.read_text() and OUTSIDER in s1.read_text(), (
        "구조에 남의 번호가 없어 미측정"
    )

    _patch_clients(monkeypatch, ec2=_removed_world())
    s2 = tmp_path / "s2.json"
    assert (
        cli.main(
            ["collect", "--region", REGION, "--accounts", ACCOUNT, "--out", str(s2)]
        )
        == 0
    )
    out: dict[str, bytes] = {}
    for name in ("a", "b"):
        path = tmp_path / f"obs2{name}.json"
        args = _observe_args(
            s2, path, "--previous", str(first), "--previous-topology", str(s1)
        )
        assert cli.main(args) == 0
        out[name] = path.read_bytes()
    second = tmp_path / "obs2a.json"
    third = tmp_path / "obs3.json"
    assert (
        cli.main(
            _observe_args(
                s2, third, "--previous", str(second), "--previous-topology", str(s1)
            )
        )
        == 0
    )
    out["third"] = third.read_bytes()
    # 가리기 전에 게시된 옛 문서 — 이어받을 줄에 남의 번호·세션 이름을 도로 넣는다
    legacy = json.loads(out["a"])
    for row in legacy["changes"]:
        row_text = json.dumps(row, ensure_ascii=False)
        for raw in (PARTNER, OUTSIDER):
            row_text = row_text.replace(mask_account(raw), raw)
        row.clear()
        row.update(json.loads(row_text))
    old = tmp_path / "legacy.json"
    old.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
    washed = tmp_path / "obs3-legacy.json"
    assert (
        cli.main(
            _observe_args(
                s2, washed, "--previous", str(old), "--previous-topology", str(s1)
            )
        )
        == 0
    )
    out["legacy_in"] = old.read_bytes()
    out["washed"] = washed.read_bytes()
    return out


def _rows(raw: bytes, target: str) -> list[dict[str, Any]]:
    doc = json.loads(raw)
    return [
        c
        for c in doc["changes"]
        if c["kind"] == "resource_removed"
        and c["target_kind"] == "node"
        and c["target_id"].endswith("/" + target)
    ]


def test_the_published_observation_carries_no_foreign_account(monkeypatch, tmp_path):
    out = _cycle(monkeypatch, tmp_path)
    text = out["a"].decode()
    doc = json.loads(text)
    keep = set(doc["scope"]["account_ids"])
    assert keep == {ACCOUNT}
    assert _foreign(text, keep) == [], "scope 밖 계정 번호가 파일에 남았다"
    # 각 경로가 실제로 지나갔는가(없어서 0 이면 미측정)
    attach, peering = _rows(out["a"], GONE_ATTACH), _rows(out["a"], GONE_PEERING)
    assert len(attach) == 1 and "was" in attach[0], attach
    assert len(peering) == 1 and "was" in peering[0], peering
    assert mask_account(PARTNER) in json.dumps(attach[0]["was"], ensure_ascii=False)
    assert mask_account(OUTSIDER) in json.dumps(peering[0]["was"], ensure_ascii=False)
    messages = [
        (c.get("reason") or {}).get("message") or ""
        for c in doc["coverage"]
        if c["resource_type"] == "nat_gateway" and c["layer"] == "describe"
    ]
    assert messages and all(f"assumed-role/{ROLE}/… " in m for m in messages), messages
    assert PERSON not in text and "jane" not in text, "세션 이름이 파일에 남았다"
    assert UUID_TAIL in text, "UUID 꼬리를 계정 번호로 가렸다"
    assert ACCOUNT in text and f"/{ACCOUNT}/" in doc["observations"][0]["target_id"]
    jsonschema.Draft202012Validator(SCHEMA).validate(doc)  # 모양은 그대로다


def test_masking_is_deterministic_and_carried_rows_stay_byte_identical(
    monkeypatch, tmp_path
):
    out = _cycle(monkeypatch, tmp_path)
    assert hashlib.sha256(out["a"]).hexdigest() == hashlib.sha256(out["b"]).hexdigest()
    for target in (GONE_ATTACH, GONE_PEERING):
        before, carried = _rows(out["a"], target), _rows(out["third"], target)
        assert len(carried) == 1, carried
        assert json.dumps(carried, sort_keys=True) == json.dumps(before, sort_keys=True)


def test_rows_carried_from_an_unmasked_old_document_are_washed(monkeypatch, tmp_path):
    out = _cycle(monkeypatch, tmp_path)
    legacy = out["legacy_in"].decode()
    assert PARTNER in legacy and OUTSIDER in legacy, "옛 문서에 남의 번호가 없어 미측정"
    washed = out["washed"].decode()
    assert _foreign(washed, {ACCOUNT}) == []
    for target in (GONE_ATTACH, GONE_PEERING):
        assert json.dumps(_rows(out["washed"], target), sort_keys=True) == json.dumps(
            _rows(out["third"], target), sort_keys=True
        )


# ── 이월한 한도 사유 ─────────────────────────────────────────────────────────


def test_a_carried_limit_reason_is_masked_and_byte_stable_across_cycles():
    """한도를 못 읽은 사유(`limit_reason`)는 1시간 동안 이월된다(`utilization.py` 의 직전 문서 읽기) — 이월한 글도 같은 글자여야 한다."""
    topology = world(sgs(2))
    start = T0.replace(hour=0, minute=0, second=0) + timedelta(
        seconds=_slot(ACCOUNT, REGION, SG_CODE) + 1
    )
    denied = client_error("AccessDeniedException", "GetServiceQuota", DENIED)
    failing = FakeServiceQuotas(applied_error=denied, default_error=denied)
    first_at = stamp(start)

    def doc(result, at: str) -> dict[str, Any]:
        return mask_foreign(
            {"scope": {"account_ids": [ACCOUNT]}, **as_previous(result, at)}
        )

    first = run(topology, at=first_at, quotas=failing)
    raw_previous = {"scope": {"account_ids": [ACCOUNT]}, **as_previous(first, first_at)}
    assert OUTSIDER in json.dumps(raw_previous), "사유에 남의 번호가 없어 미측정"
    previous = doc(first, first_at)
    rows = []
    for minutes, prev in ((30, previous), (45, None)):
        at = stamp(start + timedelta(minutes=minutes))
        result = run(topology, at=at, quotas=failing, previous=prev or rows[-1][1])
        m = next(iter(measures(result).values()))
        assert m["limit_read_at"] == first_at, "이월이 아니라 다시 읽었다 — 미측정"
        masked = doc(result, at)
        rows.append((m, masked))
    texts = [
        json.dumps(
            next(iter(measures_of(d).values()))["limit_reason"],
            sort_keys=True,
            ensure_ascii=False,
        )
        for _m, d in rows
    ]
    assert texts[0] == texts[1], "이월한 사유의 바이트가 주기마다 다르다"
    assert _foreign(texts[0], {ACCOUNT}) == [] and PERSON not in texts[0]
    # 가리기 전 옛 문서에서 이월해도 같은 글자가 된다
    legacy = run(
        topology,
        at=stamp(start + timedelta(minutes=30)),
        quotas=failing,
        previous=copy.deepcopy(raw_previous),
    )
    washed = doc(legacy, stamp(start + timedelta(minutes=30)))
    assert (
        json.dumps(
            next(iter(measures_of(washed).values()))["limit_reason"],
            sort_keys=True,
            ensure_ascii=False,
        )
        == texts[0]
    )


def measures_of(document: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (i["target_id"], m["measure"]): m
        for i in document["utilization"]
        for m in i["measures"]
    }


def test_no_masked_literal_is_needed_in_this_file():
    """이 파일은 가린 꼴을 손으로 적지 않는다(고객 묶음 검사 「가린 계정번호」 · `scripts/check_bundle_traces.py`)."""
    source = open(__file__, encoding="utf-8").read()
    assert not re.search(r"\d{3}…\d{3}", source)


# ── 원천(`classify`) — 구조 문서와 거기서 구운 HTML 에도 세션 이름이 없다 ─────────────────

RENDERER = Path(__file__).resolve().parents[2] / "renderer"


def test_mask_sessions_keeps_account_numbers():
    """구조 문서는 남의 계정 번호도 담는 입력이다(O15 5) — 원천 가리개는 이름만 가린다."""
    out = mask_sessions(DENIED)
    assert OUTSIDER in out and PERSON not in out and f"assumed-role/{ROLE}/… " in out


@pytest.mark.skipif(
    shutil.which("node") is None, reason="node 가 없다 — 어댑터를 돌릴 수 없다(미측정)"
)
def test_a_session_name_in_a_structure_reason_never_reaches_the_html(
    monkeypatch, tmp_path
):
    """사람이 겪는 일: 로컬에서 수집한 화면의 「확인하지 못함」 title 팁에 실행자의 사용자 이름이 보였다 — 구조 사유가 HTML 에 구워진다
    (`renderer/adapt-core.js` 의 coverage 사유 · `NT_STRUCT` 는 문서 그대로). 원천(`classify`)에서 가리면 둘 다 없다."""
    ec2 = FakeEc2(
        errors={
            "describe_nat_gateways": client_error(
                "UnauthorizedOperation", "DescribeNatGateways", DENIED
            )
        }
    )
    _patch_clients(monkeypatch, ec2=ec2)
    rc, snapshot = _run(tmp_path, region=REGION)
    assert rc == 0
    text = snapshot.read_text(encoding="utf-8")
    reasons = [
        (c.get("reason") or {}).get("message") or ""
        for c in json.loads(text)["coverage"]
        if c["resource_type"] == "nat_gateway"
    ]
    assert reasons and all(f"assumed-role/{ROLE}/… " in r for r in reasons), reasons
    assert PERSON not in text, "구조 문서에 세션 이름"
    baked = tmp_path / "baked.js"
    env = {**os.environ, "STRUCT": "1", "IN": str(snapshot), "OUT": str(baked)}
    done = subprocess.run(
        ["node", "adapt-engine-snapshot.mjs"],
        cwd=RENDERER,
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    html_data = baked.read_text(encoding="utf-8")
    assert "window.NT_STRUCT=" in html_data
    # 사유가 실제로 구워졌는가(없어서 0 이면 미측정) — 역할 이름이 남은 문장이 TOPO 와 NT_STRUCT 양쪽에 있다
    topo = html_data.split("window.NT_STRUCT=", 1)[0]
    assert (
        f"assumed-role/{ROLE}/… " in topo
        and f"assumed-role/{ROLE}/… " in html_data.split("window.NT_STRUCT=", 1)[1]
    )
    assert PERSON not in html_data and "jane" not in html_data, (
        "HTML 에 구울 데이터에 세션 이름"
    )
