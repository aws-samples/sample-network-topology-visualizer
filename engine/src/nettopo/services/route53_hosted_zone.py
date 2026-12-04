"""Collect global Route 53 zones, aliases, and private VPC associations.

Link aliases to collected load balancers and CloudFront distributions.
Exclude non-alias record values from topology.

Draws the entry points "domain name -> which LB, which CloudFront" and "the
VPCs attached to a private zone" (schema 2.8.0, user decision 2026-10-20).
It follows the global conventions set by CloudFront (`cloudfront.py` module
docstring): the region slot of the id is `GLOBAL`, `region` is null, the
parent is the account node. There is a single endpoint
(`route53.amazonaws.com`, signing region us-east-1), so the stack reads it
through the statement outside the `aws:RequestedRegion` condition
(`ReadGlobalServices`).

Two edges, linked by the third pass:
- `dns_alias`: zone -> the collected LB or CloudFront distribution that an
  alias (`AliasTarget`) record points to (DNS name index, `EdgeDraft.by_dns`,
  one per target; attribute `record_names` = the record names pointing at that
  target). Only LB and CloudFront shapes (`...elb.amazonaws.com`,
  `....cloudfront.net`). S3 websites, API Gateway, and aliases to other records
  are not kinds we draw (same rule as CloudFront origins); piling them up as
  unresolved would make that field say nothing.
- `zone_association`: private zone -> associated VPC (`VPCs` of
  `GetHostedZone`; VPCs of other accounts are found by native id, otherwise
  `unresolved_refs`).

Configuration only. Record values (IPs, CNAMEs) are not stored, so the full
list of customer domains is not baked into the output (sensitive; only alias
names are kept). `ChangeInfo` and `CallerReference` are dropped. Record
pagination is fully walked by `pages()` (large zones to the end; a partial
result is never reported as success).
"""

from __future__ import annotations

import re
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from ..model import GLOBAL, Node, node_id
from .base import (
    Ctx,
    EdgeDraft,
    Fetched,
    NodeDraft,
    Service,
    Spec,
    classify,
    dns_key,
    draft,
    pages,
)
from .base import sorted_strs as _sorted

SPEC = Spec("route53", "list_hosted_zones", "HostedZones", "route53:ListHostedZones")
RECORDS_API = "route53:ListResourceRecordSets"
ZONE_API = "route53:GetHostedZone"
_ALIASES = "_Aliases"
_VPCS = "_Vpcs"
# Alias target shapes we draw: ELBv2 (ALB, NLB) DNS names and CloudFront
# distribution domains (matched after folding with `dns_key()`).
_TARGET_DNS = re.compile(
    r"(\.elb\.(?:[a-z0-9-]+\.)?amazonaws\.com(?:\.cn)?|\.cloudfront\.net)$"
)


def _zone_id(raw: str) -> str:
    """`/hostedzone/Z123` -> `Z123` (no `/` inside a node id segment)."""
    return str(raw).rsplit("/", 1)[-1]


def enrich(client: Any, items: list[Fetched]) -> list[Fetched]:
    """Query zone VPC associations and records to enrich alias details.

    Per zone, read alias records (LB and CloudFront shapes only) and, for a
    private zone, its VPCs. A failure becomes a reason on that zone
    (invariant 4) and the key is not created.

    client: boto3 client for this service
    items: Fetched items from the listing API
    """
    out: list[Fetched] = []
    for it in items:
        zid = str(it.payload.get("Id") or "")
        payload = dict(it.payload)
        reasons = list(it.reasons)
        try:
            records = pages(
                client,
                "list_resource_record_sets",
                "ResourceRecordSets",
                HostedZoneId=zid,
            )
        except (ClientError, BotoCoreError) as exc:
            reasons.append(classify(exc, RECORDS_API)[1])
        else:
            aliases: dict[str, set[str]] = {}
            for r in records:
                target = (r.get("AliasTarget") or {}).get("DNSName")
                if not target or r.get("Type") not in ("A", "AAAA"):
                    continue
                key = dns_key(str(target))
                if _TARGET_DNS.search(key):
                    aliases.setdefault(key, set()).add(
                        dns_key(str(r.get("Name") or ""))
                    )
            payload[_ALIASES] = {k: sorted(v) for k, v in sorted(aliases.items())}
        if (it.payload.get("Config") or {}).get("PrivateZone"):
            try:
                got = client.get_hosted_zone(Id=zid)
            except (ClientError, BotoCoreError) as exc:
                reasons.append(classify(exc, ZONE_API)[1])
            else:
                payload[_VPCS] = sorted(
                    (str(v.get("VPCId")), str(v.get("VPCRegion") or ""))
                    for v in got.get("VPCs") or []
                    if v.get("VPCId")
                )
        out.append(Fetched(payload, tuple(reasons)))
    return out


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft:
    owner = ctx.account_id
    native = _zone_id(item["Id"])
    nid = node_id("route53_hosted_zone", owner, GLOBAL, native)
    private = bool((item.get("Config") or {}).get("PrivateZone"))
    attributes: dict[str, Any] = {
        "zone_name": str(item.get("Name") or "").rstrip("."),
        "private": private,
        "record_count": item.get("ResourceRecordSetCount"),
    }
    edges: list[EdgeDraft] = []
    aliases = item.get(_ALIASES)
    if aliases is not None:
        # Alias record names (only those pointing at an LB or CloudFront,
        # sorted). A missing key means the records could not be read.
        attributes["alias_record_names"] = _sorted(
            n for names in aliases.values() for n in names
        )
        for key, names in aliases.items():
            edges.append(
                EdgeDraft(
                    "dns_alias",
                    nid,
                    key,
                    None,
                    True,  # the name leads to that resource
                    {"record_names": list(names)},
                    by_dns=True,
                )
            )
    vpcs = item.get(_VPCS)
    if vpcs is not None:
        attributes["vpc_ids"] = _sorted(v for v, _ in vpcs)
        for vpc_id, vpc_region in vpcs:
            edges.append(
                EdgeDraft(
                    "zone_association",
                    nid,
                    vpc_id,
                    "vpc",
                    False,
                    {"vpc_region": vpc_region},
                )
            )
    node = Node(
        id=nid,
        type="route53_hosted_zone",
        account_id=owner,
        region=None,
        native_id=native,
        name=attributes["zone_name"] or native,
        attributes=attributes,
    )
    return draft(
        node=node,
        ctx=ctx,
        parents=(node_id("account", owner),),
        parent_types=("account",),
        edges=edges,
    )


SERVICE = Service(spec=SPEC, build=build, enrich=enrich)
