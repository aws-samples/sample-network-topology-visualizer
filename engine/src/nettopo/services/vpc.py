"""Collect VPC configuration, associated CIDRs, DHCP options, and DNS
settings.

On DNS query failure, omit the attribute and record its reason in
partial_reasons. Do not treat failure as disabled DNS.

The parent is the region (a VPC is a regional resource). A shared VPC (RAM) is
attributed to its owner by `ctx.attribute`, so one resource does not split
into two lanes (ADR 0002 section 2).

The values follow the VPC "Details" view of the console (schema 2.13.0, user
decision 2026-10-24: what the console shows, we show):
- Straight from the listing response: `ipv6_cidr_blocks`, `instance_tenancy`,
  `dhcp_options_id`. `cidr_blocks` carries only associated CIDRs. A detached
  secondary CIDR (`disassociated`) stays in the response for a while, and the
  console "IPv4 CIDR" shows only associated ones.
- Two follow-up calls, only when the pair has VPCs:
  - `DescribeDhcpOptions` once gives `dhcp_options` = "<key> <value,...>" for
    the option set of the VPC, sorted by key. Denied = a reason on every VPC
    (no key).
  - `DescribeVpcAttribute` twice per VPC (`enableDnsSupport` and
    `enableDnsHostnames` are not in the listing response, and there is no
    paginator) gives the booleans `enable_dns_support` and
    `enable_dns_hostnames`. Denied or throttled = a reason on that VPC only
    (no key). Writing false would read as a VPC with DNS turned off (console
    "DNS resolution" and "DNS hostnames" fields, invariant 4).
"""

from __future__ import annotations

from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from ..model import Node, node_id
from .base import (
    Ctx,
    Fetched,
    NodeDraft,
    Service,
    Spec,
    classify,
    draft,
    pages,
    tags_of,
)
from .base import sorted_strs as _sorted

SPEC = Spec("ec2", "describe_vpcs", "Vpcs", "ec2:DescribeVpcs")
DHCP_API = "ec2:DescribeDhcpOptions"
ATTRIBUTE_API = "ec2:DescribeVpcAttribute"
_DHCP = "_DhcpOptions"
_DNS = "_Dns"
# (request `Attribute` value, response key, attribute name)
_DNS_ATTRIBUTES = (
    ("enableDnsSupport", "EnableDnsSupport", "enable_dns_support"),
    ("enableDnsHostnames", "EnableDnsHostnames", "enable_dns_hostnames"),
)
# Detached CIDR states. Do not draw them as associated CIDRs
# (`CidrBlockState.State`).
_CIDR_GONE = frozenset({"disassociated", "disassociating", "failed", "failing"})


def _dhcp_lines(options: dict[str, Any]) -> list[str]:
    lines = []
    for cfg in options.get("DhcpConfigurations") or []:
        key = cfg.get("Key")
        if not key:
            continue
        values = [
            str(v.get("Value")) for v in cfg.get("Values") or [] if v.get("Value")
        ]
        lines.append(f"{key} {','.join(values) or '-'}")
    return sorted(lines)


def enrich(client: Any, items: list[Fetched]) -> list[Fetched]:
    """Query additional VPC DHCP options and DNS attributes.

    client: boto3 client for this service
    items: Fetched items from the listing API
    """
    if not items:
        return items
    dhcp: dict[str, list[str]] | None = None
    dhcp_reason = None
    try:
        got = pages(client, "describe_dhcp_options", "DhcpOptions")
        dhcp = {
            str(o["DhcpOptionsId"]): _dhcp_lines(o)
            for o in got
            if o.get("DhcpOptionsId")
        }
    except (ClientError, BotoCoreError) as exc:
        dhcp_reason = classify(exc, DHCP_API)[1]
    out: list[Fetched] = []
    for it in items:
        payload = dict(it.payload)
        reasons = list(it.reasons)
        if dhcp_reason is not None:
            reasons.append(dhcp_reason)
        elif dhcp is not None and payload.get("DhcpOptionsId") in dhcp:
            payload[_DHCP] = dhcp[str(payload["DhcpOptionsId"])]
        dns: dict[str, bool] = {}
        for attribute, key, attr in _DNS_ATTRIBUTES:
            try:
                answer = client.describe_vpc_attribute(
                    VpcId=payload["VpcId"], Attribute=attribute
                )
            except (ClientError, BotoCoreError) as exc:
                reason = classify(exc, ATTRIBUTE_API)[1]
                # When both attributes are denied for the same cause, there is one reason (so the "!" line of the info panel does not say the same thing twice)
                if not any(
                    (r.code, r.api) == (reason.code, reason.api) for r in reasons
                ):
                    reasons.append(reason)
                continue
            value = (answer.get(key) or {}).get("Value")
            if value is not None:
                dns[attr] = bool(value)
        payload[_DNS] = dns
        out.append(Fetched(payload, tuple(reasons)))
    return out


def _cidrs(item: dict[str, Any]) -> list[str]:
    associations = item.get("CidrBlockAssociationSet") or [
        {"CidrBlock": item.get("CidrBlock")}
    ]
    kept = _sorted(
        a.get("CidrBlock")
        for a in associations
        if str((a.get("CidrBlockState") or {}).get("State") or "").lower()
        not in _CIDR_GONE
    )
    # The contract forbids an empty list (schema allOf, the renderer draws the
    # VPC from it), so fall back to the primary CIDR.
    return kept or _sorted([item.get("CidrBlock")])


def _ipv6(item: dict[str, Any]) -> list[str]:
    return _sorted(
        a.get("Ipv6CidrBlock")
        for a in item.get("Ipv6CidrBlockAssociationSet") or []
        if str((a.get("Ipv6CidrBlockState") or {}).get("State") or "").lower()
        not in _CIDR_GONE
    )


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft:
    tags = tags_of(item)
    owner, extra = ctx.attribute(item)
    v6 = _ipv6(item)
    node = Node(
        id=node_id("vpc", owner, ctx.region, item["VpcId"]),
        type="vpc",
        account_id=owner,
        region=ctx.region,
        native_id=item["VpcId"],
        name=tags.get("Name"),
        # The renderer needs cidr_blocks to draw a VPC (schema allOf).
        attributes={
            "cidr_blocks": _cidrs(item),
            "state": item.get("State"),
            "is_default": bool(item.get("IsDefault", False)),
            # 2.13.0, console "Details" (see the module docstring). Values
            # missing from the response get no key.
            **({"ipv6_cidr_blocks": v6} if v6 else {}),
            **(
                {"instance_tenancy": str(item["InstanceTenancy"])}
                if item.get("InstanceTenancy")
                else {}
            ),
            **(
                {"dhcp_options_id": str(item["DhcpOptionsId"])}
                if item.get("DhcpOptionsId")
                else {}
            ),
            **({"dhcp_options": item[_DHCP]} if item.get(_DHCP) is not None else {}),
            **(item.get(_DNS) or {}),
            **extra,
        },
        tags=tags,
    )
    return draft(
        node=node,
        ctx=ctx,
        parents=(ctx.region_node(owner),),
        parent_types=("region",),
    )


SERVICE = Service(spec=SPEC, build=build, enrich=enrich)
