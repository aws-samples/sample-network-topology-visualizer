"""Collect network ACL rules and subnet associations.

Store rules in node attributes. Record known associations without adding
state, since the association response does not contain it.

Entries (rules) are not nodes. They are carried as attributes: counts plus the
rule rows of the console table (`ingress_entries`, `egress_entries`).
Associated subnets are `association` edges. Association items of
`DescribeNetworkAcls` have no state field, so `state` is not invented and is
fixed to `"associated"` (a guessed value that is not in the response would
later be read as if it were a state).
"""

from __future__ import annotations

from typing import Any

from ..model import Node, node_id
from .base import Ctx, EdgeDraft, NodeDraft, Service, Spec, draft, tags_of

SPEC = Spec("ec2", "describe_network_acls", "NetworkAcls", "ec2:DescribeNetworkAcls")


# Default rule number. Both the IPv4 and the IPv6 default deny use it. The
# customer cannot delete or change them.
_DEFAULT_RULE_NUMBER = 32767


def _entries(item: dict[str, Any], *, egress: bool) -> int:
    return sum(
        1
        for e in item.get("Entries") or []
        if bool(e.get("Egress")) is egress
        and e.get("RuleNumber") != _DEFAULT_RULE_NUMBER
    )


def _entry_rows(item: dict[str, Any], *, egress: bool) -> list[str]:
    """The console "Inbound/Outbound rules" table as is, including the default
    `*` deny (32767), all of it (the console way of counting, user decision
    2026-10-24).

    A row is "rule number \\t protocol \\t port range \\t source (destination)
    CIDR \\t allow/deny" (a tab separated scalar in raw AWS text: protocol `-1`
    or `6`, ports `443-443`, ICMP as "icmp <type>/<code>", empty when there is
    no port, action `allow` or `deny`). Writing 32767 as "*" is the job of the
    UI. Order = rule number (the order AWS evaluates), then IPv4 first for the
    same number. Measured 2026-10-24 in the dev account: console inbound 6 =
    this row count, while `ingress_entry_count` (quota unit, default rule
    excluded) is 5.
    """
    rows: list[tuple[int, int, str]] = []
    for e in item.get("Entries") or []:
        if bool(e.get("Egress")) is not egress:
            continue
        port = e.get("PortRange") or {}
        icmp = e.get("IcmpTypeCode") or {}
        if port:
            ports = f"{port.get('From')}-{port.get('To')}"
        elif icmp:
            ports = f"icmp {icmp.get('Type')}/{icmp.get('Code')}"
        else:
            ports = ""
        ipv6 = bool(e.get("Ipv6CidrBlock"))
        cidr = str(e.get("Ipv6CidrBlock") or e.get("CidrBlock") or "")
        number = int(e.get("RuleNumber") or 0)
        line = "\t".join(
            (
                str(number),
                str(e.get("Protocol") or "-1"),
                ports,
                cidr,
                str(e.get("RuleAction") or ""),
            )
        )
        rows.append((number, 1 if ipv6 else 0, line))
    return [r[2] for r in sorted(rows)]


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft:
    tags = tags_of(item)
    owner, extra = ctx.attribute(item)
    native = item["NetworkAclId"]
    nid = node_id("network_acl", owner, ctx.region, native)
    associations = item.get("Associations") or []
    edges = [
        EdgeDraft(
            "association",
            nid,
            str(a["SubnetId"]),
            "subnet",
            False,
            {"state": "associated"},
        )
        for a in associations
        if a.get("SubnetId")
    ]
    node = Node(
        id=nid,
        type="network_acl",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        name=tags.get("Name"),
        attributes={
            "is_default": bool(item.get("IsDefault", False)),
            "entry_count": len(item.get("Entries") or []),
            # Quota unit (ADR 0011 D3). `entry_count` sums both directions plus
            # the default rules (32767), a different unit from the quota (20 per
            # direction). Excluding the default rule is not documented by AWS;
            # it is excluded and recorded in the ADR.
            "ingress_entry_count": _entries(item, egress=False),
            "egress_entry_count": _entries(item, egress=True),
            # Rule rows as in the console table (default `*` deny included,
            # `_entry_rows`). Row count = the console "Inbound rules (N)".
            "ingress_entries": _entry_rows(item, egress=False),
            "egress_entries": _entry_rows(item, egress=True),
            "association_count": len(associations),
            **extra,
        },
        tags=tags,
    )
    return draft(
        node=node,
        ctx=ctx,
        parents=(
            node_id("vpc", owner, ctx.region, str(item.get("VpcId"))),
            ctx.region_node(owner),
        ),
        parent_types=("vpc", "region"),
        edges=edges,
    )


SERVICE = Service(spec=SPEC, build=build)
