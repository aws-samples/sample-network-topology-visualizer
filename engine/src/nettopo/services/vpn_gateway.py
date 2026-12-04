"""Collect VPN gateway configuration and VPC attachments.

Use the region as parent. Keep gateways without VPC attachments.

A VGW is the Amazon side VPN concentrator and attaches to at most one VPC
(`docs/resource-catalog.md` section 4.1). For the same reason as the IGW, the
parent is the region: a VGW survives being detached from its VPC, and some
VGWs exist only as the endpoint of a DX private VIF or DX gateway (measured in
us-east-1: 3 VGWs, 0 VPN connections). With the VPC as parent, a detached VGW
would vanish from the diagram. The VPC relation is an `attachment` edge
(ADR 0002 section 1).

Routes with `GatewayId=vgw-...` in VPC route tables (static and propagated)
are already emitted as `route` edges by `services/route_table.py`. The third
pass connects those edges to this node (before 2.6.0 they stayed in
`unresolved_refs`). Do not create them again here.

`DescribeVpnGateways` has no paginator and returns no token (default limit 5
per region), so `pages` finishes in one page.
"""

from __future__ import annotations

from typing import Any

from ..model import Node, node_id
from .base import Ctx, EdgeDraft, NodeDraft, Service, Spec, alive, draft, gone, tags_of
from .base import sorted_strs as _sorted

SPEC = Spec(
    "ec2",
    "describe_vpn_gateways",
    "VpnGateways",
    "ec2:DescribeVpnGateways",
)


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft | None:
    if gone("vpn_gateway", item.get("State")):
        # AWS says the resource no longer exists, so no node (`base.GONE_STATES`).
        return None
    tags = tags_of(item)
    owner, extra = ctx.attribute(item)
    native = item["VpnGatewayId"]
    nid = node_id("vpn_gateway", owner, ctx.region, native)
    attachments = item.get("VpcAttachments") or []
    edges = [
        EdgeDraft(
            "attachment",
            nid,
            str(a["VpcId"]),
            "vpc",
            False,
            {"state": str(a.get("State") or "")},
            live=alive(a.get("State")),
        )
        for a in attachments
        if a.get("VpcId")
    ]
    asn = item.get("AmazonSideAsn")
    node = Node(
        id=nid,
        type="vpn_gateway",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        name=tags.get("Name"),
        attributes={
            "state": item.get("State"),
            "type": item.get("Type"),
            "amazon_side_asn": asn if asn is None else int(asn),
            # Only attached (live) VPCs. A detached VPC is not a relation
            # (ADR 0002 section 3).
            "attached_vpc_ids": _sorted(
                a.get("VpcId") for a in attachments if alive(a.get("State"))
            ),
            **extra,
        },
        tags=tags,
    )
    return draft(
        node=node,
        ctx=ctx,
        parents=(ctx.region_node(owner),),
        parent_types=("region",),
        edges=edges,
    )


SERVICE = Service(spec=SPEC, build=build)
