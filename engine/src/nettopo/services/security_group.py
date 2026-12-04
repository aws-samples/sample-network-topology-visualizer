"""Collect security group rules and references to other groups.

Use ingress or egress as the link's disc to distinguish rule direction.
Record self-references in self_referencing rather than as relationships.

Rules (CIDRs, prefix lists) are not nodes. They are carried as attributes in
the row form of the console table (`ingress_rules`, `egress_rules`). Only rules
that point at another SG become edges (`security_group_reference`). The
direction stays in the discriminator (`disc`) so that ingress and egress do not
merge into one line.

A self-reference is not an edge (it would be a self-loop) and is kept as
`attributes.self_referencing` (ADR 0002 section 6). The renderer has no path
that draws a self-loop, so on screen it would collapse into a dot and vanish.
"""

from __future__ import annotations

from typing import Any

from ..model import Node, node_id
from .base import Ctx, EdgeDraft, NodeDraft, Service, Spec, draft, tags_of

SPEC = Spec(
    "ec2",
    "describe_security_groups",
    "SecurityGroups",
    "ec2:DescribeSecurityGroups",
)


def _rule_label(permission: dict[str, Any]) -> str:
    protocol = str(permission.get("IpProtocol") or "-1")
    if protocol == "-1":
        return "all"
    low = permission.get("FromPort")
    high = permission.get("ToPort")
    if low is None:
        return protocol
    return f"{protocol}/{low}-{high}"


def _clean(text: Any) -> str:
    # A tab (the column separator of a row) or a newline inside a description
    # would shift the columns, so replace them with spaces.
    return " ".join(str(text or "").split())


def _rule_rows(permissions: list[dict[str, Any]], owner: str) -> list[str]:
    """One row of the console "Inbound/Outbound rules" table = one source
    (destination), the console way of counting (user decision 2026-10-24).

    A row is "IP version \\t protocol \\t port range \\t source (destination)
    \\t description" (a tab separated scalar, because attributes must not be
    nested objects). Values are raw AWS text (protocol `-1` or `tcp`, ports
    `443-443`, empty when the protocol is `-1` or there is no port). Type names
    such as "HTTPS" are derived by the console from protocol and port, so the
    UI derives them. The IP version is set only for CIDRs (prefix lists and
    referenced SGs leave it empty, the console also shows a dash). A referenced
    SG of another account is "<account>/<sg-...>". Measured 2026-10-24 in the
    dev account: console inbound 4 and outbound 2 equal these row counts, while
    the group (IpPermission) counts were 3 and 1.
    """
    rows: list[tuple[Any, ...]] = []
    for permission in permissions:
        protocol = str(permission.get("IpProtocol") or "-1")
        low, high = permission.get("FromPort"), permission.get("ToPort")
        ports = "" if protocol == "-1" or low is None else f"{low}-{high}"
        sources: list[tuple[str, str, Any]] = []
        sources += [
            ("IPv4", str(r.get("CidrIp")), r.get("Description"))
            for r in permission.get("IpRanges") or []
        ]
        sources += [
            ("IPv6", str(r.get("CidrIpv6")), r.get("Description"))
            for r in permission.get("Ipv6Ranges") or []
        ]
        sources += [
            ("", str(r.get("PrefixListId")), r.get("Description"))
            for r in permission.get("PrefixListIds") or []
        ]
        for pair in permission.get("UserIdGroupPairs") or []:
            group = str(pair.get("GroupId") or "")
            user = str(pair.get("UserId") or "")
            sources.append(
                (
                    "",
                    f"{user}/{group}" if user and user != owner else group,
                    pair.get("Description"),
                )
            )
        for version, peer, description in sources:
            rows.append(
                (
                    protocol,
                    low if isinstance(low, int) else -1,
                    ports,
                    version,
                    peer,
                    _clean(description),
                )
            )
    rows.sort(key=lambda r: (r[0], r[1], r[2], r[3], r[4], r[5]))
    return ["\t".join((r[3], r[0], r[2], r[4], r[5])) for r in rows]


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft:
    tags = tags_of(item)
    owner, extra = ctx.attribute(item)
    native = item["GroupId"]
    nid = node_id("security_group", owner, ctx.region, native)
    references: dict[tuple[str, str], set[str]] = {}
    self_referencing = False
    counts = {}
    # Rule counts in quota units (ADR 0011 D3, utilization). `counts` is the
    # number of groups (IpPermission), a different unit from the quota. AWS
    # counts 1 per CIDR, referenced SG, and prefix list, and applies the quota
    # separately per direction x address family (4 cells). A referenced SG does
    # not state a family, so it counts 1 in both families (never undercount).
    # Measured 2026-10-04: AWS/Usage `RulesPerSecurityGroup` matched the max of
    # these 4 cells in 20 of 20 SGs. No SG with more IPv6 rules than IPv4 rules
    # existed to tell the two counting methods (IPv4 only vs both) apart, so
    # that branch is unmeasured. A prefix list rule counts as the max entries of
    # that list (per the docs). That number is not collected, so only the count
    # is kept and the utilization side degrades to "limit ?".
    quota_rules: dict[str, int] = {}
    for direction, key in (
        ("ingress", "IpPermissions"),
        ("egress", "IpPermissionsEgress"),
    ):
        permissions = item.get(key) or []
        counts[direction] = len(permissions)
        refs = sum(len(p.get("UserIdGroupPairs") or []) for p in permissions)
        quota_rules[f"{direction}_ipv4_rule_count"] = refs + sum(
            len(p.get("IpRanges") or []) for p in permissions
        )
        quota_rules[f"{direction}_ipv6_rule_count"] = refs + sum(
            len(p.get("Ipv6Ranges") or []) for p in permissions
        )
        quota_rules[f"{direction}_prefix_list_rule_count"] = sum(
            len(p.get("PrefixListIds") or []) for p in permissions
        )
        for permission in permissions:
            for pair in permission.get("UserIdGroupPairs") or []:
                group = pair.get("GroupId")
                if not group:
                    continue
                if str(group) == native:
                    # A self-reference is not made an edge (a self-loop); it stays an attribute (ADR 0002 §6).
                    self_referencing = True
                    continue
                references.setdefault((direction, str(group)), set()).add(
                    _rule_label(permission)
                )
    edges = [
        EdgeDraft(
            "security_group_reference",
            nid,
            group,
            "security_group",
            True,
            {"direction": direction, "rules": sorted(rules)},
            disc=direction,
        )
        for (direction, group), rules in references.items()
    ]
    ingress_rows = _rule_rows(item.get("IpPermissions") or [], owner)
    egress_rows = _rule_rows(item.get("IpPermissionsEgress") or [], owner)
    node = Node(
        id=nid,
        type="security_group",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        name=tags.get("Name") or item.get("GroupName"),
        attributes={
            "group_name": item.get("GroupName"),
            "description": item.get("Description"),
            "ingress_rule_count": counts["ingress"],
            "egress_rule_count": counts["egress"],
            # Rule rows as in the console table (one source = one row,
            # `_rule_rows`). The two counts above are group counts and differ
            # from the console counts.
            "ingress_rules": ingress_rows,
            "egress_rules": egress_rows,
            "ingress_rule_entry_count": len(ingress_rows),
            "egress_rule_entry_count": len(egress_rows),
            **dict(sorted(quota_rules.items())),
            "self_referencing": self_referencing,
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
