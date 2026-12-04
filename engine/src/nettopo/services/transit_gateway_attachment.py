"""Collect TGW attachments, including peering and Connect transport
links.

Use ResourceOwnerId for resource attachments and the local TGW owner for
peering. During link resolution, merge both peering views into one node.

Ownership: the owner key is `ResourceOwnerId`, not `OwnerId`. The account
that created the attachment owns it, and the TGW owner
(`TransitGatewayOwnerId`) can be a different account (ADR 0002 section 2).
Mixing the two moves member account attachments into the hub account lane.

Peering is the exception (ADR 0002 section 2-2). There `ResourceId` is the
peer TGW, not an attached resource, so `ResourceOwnerId` is the peer account,
and that account cannot even see this attachment in this region. Measured
2026-09-26: the two nodes placed that way had `coverage.item_count` 0 in
their own (account, region), which violates the derived invariant of section
2-1. So only peering is attributed to the local TGW owner.

TGW Connect (schema 2.11.0, ADR 0002 section 13-1): a `connect` attachment is
a GRE overlay between an SD-WAN appliance and the TGW, and rides on another
attachment (VPC or DX). Before this, the kind had no target node, its
`ResourceId` stayed in `unresolved_refs`, and the screen buried it in the TGW
so the overlay path looked cut. Only when the pair has at least one Connect
attachment do we make two extra calls: `DescribeTransitGatewayConnects`
(transport attachment id and protocol; this is the source of truth for the
transport id, and if it cannot be read we fall back to `ResourceId` from the
listing) and `DescribeTransitGatewayConnectPeers` (GRE peers: TGW address,
peer address, BGP inside CIDRs, ASNs). Edge `connect_transport` goes from the
Connect attachment to its transport, directed. Attribute `connect_peers` is
"<peer id> <protocol> <TGW address> <peer address> <inside CIDR,...>
<TGW ASN> <peer ASN> [name]", sorted by peer id. BGP session status
(`BgpStatus`) and peer `State` are not stored: they change moment to moment,
belong to the status layer, and would break determinism (invariant 2). On
denial, the reason goes on that Connect attachment and the key is not
created (invariant 4): "no peers" (`connect_peers` = []) and "peers could
not be read" (no key plus `partial`) must not look the same. The dev account
has no Connect attachments, so this was measured only against the fake world.

Console attachment view (schema 2.13.0, info panel redesign, user decision
2026-10-24): store the associated route table (`association_route_table_id`,
`association_state`) and resource owner (`resource_owner_id`, always stored;
it is a fact unrelated to attribution), all already in the listing response.
For VPC attachments, the console detail fields (subnets, DNS support, IPv6
support, appliance mode, security group referencing) come from one
`DescribeTransitGatewayVpcAttachments` call, made only when the pair has at
least one VPC attachment (`subnet_ids`, `dns_support`, `ipv6_support`,
`appliance_mode_support`, `security_group_referencing_support`). On denial,
each VPC attachment of the pair gets the reason and no keys are created:
"no subnets" and "could not read" must not look the same. This is the spot
where the info panel used to say "attached subnets: not collected" while
the console showed two subnets.
"""

from __future__ import annotations

from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from ..model import Node, node_id
from .base import (
    Ctx,
    EdgeDraft,
    Fetched,
    NodeDraft,
    Service,
    Spec,
    alive,
    classify,
    draft,
    gone,
    pages,
    tags_of,
)

SPEC = Spec(
    "ec2",
    "describe_transit_gateway_attachments",
    "TransitGatewayAttachments",
    "ec2:DescribeTransitGatewayAttachments",
)

CONNECTS_API = "ec2:DescribeTransitGatewayConnects"
PEERS_API = "ec2:DescribeTransitGatewayConnectPeers"
VPC_ATTACHMENTS_API = "ec2:DescribeTransitGatewayVpcAttachments"
_CONNECT = "_Connect"
_PEERS = "_ConnectPeers"
_VPC = "_VpcAttachment"
# VPC attachment `Options` -> attribute name (2.13.0, in console detail order)
_VPC_OPTIONS = (
    ("DnsSupport", "dns_support"),
    ("Ipv6Support", "ipv6_support"),
    ("ApplianceModeSupport", "appliance_mode_support"),
    ("SecurityGroupReferencingSupport", "security_group_referencing_support"),
)
# Deleted peers are skipped. They linger in the listing for a while, for the
# same reason as `base.GONE_STATES`.
_PEER_GONE = frozenset({"deleted"})

# Attachment `ResourceType` -> node type of its target. Kinds not listed here
# (peering, vpn-concentrator) have no target node and stay in
# `unresolved_refs`. `connect` is linked separately by the `connect_transport`
# edge below.
_RESOURCE_NODE_TYPES = {
    "vpc": "vpc",
    "direct-connect-gateway": "direct_connect_gateway",
    # 2.6.0: the TGW to VPN link is drawn only by this edge. The VPN
    # connection side keeps `TransitGatewayId` as an attribute.
    "vpn": "vpn_connection",
}


def _is_connect(item: dict[str, Any]) -> bool:
    return str(item.get("ResourceType") or "") == "connect"


def _is_vpc(item: dict[str, Any]) -> bool:
    return str(item.get("ResourceType") or "") == "vpc"


def enrich(client: Any, items: list[Fetched]) -> list[Fetched]:
    """Describe TGW VPC attachments and Connect peers.

    client: boto3 client for this service
    items: Fetched items from the listing API
    """
    return _enrich_connect(client, _enrich_vpc(client, items))


def _enrich_vpc(client: Any, items: list[Fetched]) -> list[Fetched]:
    # Call DescribeTransitGatewayVpcAttachments once, only for pairs that have
    # a VPC attachment (2.13.0). Otherwise zero calls.
    if not any(_is_vpc(it.payload) for it in items):
        return items
    try:
        got = pages(
            client,
            "describe_transit_gateway_vpc_attachments",
            "TransitGatewayVpcAttachments",
        )
    except (ClientError, BotoCoreError) as exc:
        reason = classify(exc, VPC_ATTACHMENTS_API)[1]
        return [
            Fetched(it.payload, it.reasons + (reason,)) if _is_vpc(it.payload) else it
            for it in items
        ]
    by_id = {
        str(v["TransitGatewayAttachmentId"]): v
        for v in got
        if v.get("TransitGatewayAttachmentId")
    }
    out: list[Fetched] = []
    for it in items:
        aid = str(it.payload.get("TransitGatewayAttachmentId") or "")
        if not _is_vpc(it.payload) or aid not in by_id:
            # In the listing but not in the detail means it was deleted in
            # between (listing/detail lag). Do not invent values: no keys.
            out.append(it)
            continue
        out.append(Fetched({**it.payload, _VPC: by_id[aid]}, it.reasons))
    return out


def _vpc_parts(item: dict[str, Any]) -> dict[str, Any]:
    vpc = item.get(_VPC)
    if vpc is None:
        return {}
    options = vpc.get("Options") or {}
    return {
        "subnet_ids": sorted({str(s) for s in vpc.get("SubnetIds") or [] if s}),
        **{
            attr: str(options[key]).lower()
            for key, attr in _VPC_OPTIONS
            if options.get(key) is not None
        },
    }


def _association_parts(item: dict[str, Any]) -> dict[str, Any]:
    # Associated route table (2.13.0). No association means no key (the
    # console shows "-").
    assoc = item.get("Association") or {}
    if not assoc.get("TransitGatewayRouteTableId"):
        return {}
    out = {"association_route_table_id": str(assoc["TransitGatewayRouteTableId"])}
    if assoc.get("State"):
        out["association_state"] = str(assoc["State"]).lower()
    return out


def _enrich_connect(client: Any, items: list[Fetched]) -> list[Fetched]:
    # Ask for Connects and peers once each, only for pairs that have a Connect
    # attachment. Otherwise zero calls (minimal calls).
    if not any(_is_connect(it.payload) for it in items):
        return items
    connects: dict[str, dict[str, Any]] | None = None
    peers: dict[str, list[dict[str, Any]]] | None = None
    failed: list[Any] = []
    try:
        got = pages(
            client, "describe_transit_gateway_connects", "TransitGatewayConnects"
        )
        connects = {
            str(c["TransitGatewayAttachmentId"]): c
            for c in got
            if c.get("TransitGatewayAttachmentId")
        }
    except (ClientError, BotoCoreError) as exc:
        failed.append(classify(exc, CONNECTS_API)[1])
    try:
        got = pages(
            client,
            "describe_transit_gateway_connect_peers",
            "TransitGatewayConnectPeers",
        )
        peers = {}
        for p in got:
            if str(p.get("State") or "").lower() in _PEER_GONE:
                continue
            peers.setdefault(str(p.get("TransitGatewayAttachmentId") or ""), []).append(
                p
            )
    except (ClientError, BotoCoreError) as exc:
        failed.append(classify(exc, PEERS_API)[1])
    out: list[Fetched] = []
    for it in items:
        if not _is_connect(it.payload):
            out.append(it)
            continue
        aid = str(it.payload.get("TransitGatewayAttachmentId") or "")
        payload = dict(it.payload)
        if connects is not None:
            payload[_CONNECT] = connects.get(aid) or {}
        if peers is not None:
            payload[_PEERS] = peers.get(aid, [])
        out.append(Fetched(payload, it.reasons + tuple(failed)))
    return out


def _peer_line(p: dict[str, Any]) -> str:
    # One peer -> material for one info panel line (scalars only, no nested
    # objects). BGP session status is left out.
    cfg = p.get("ConnectPeerConfiguration") or {}
    bgp = (cfg.get("BgpConfigurations") or [{}])[0] or {}
    name = tags_of(p).get("Name") or ""
    parts = [
        str(p.get("TransitGatewayConnectPeerId") or "?"),
        str(cfg.get("Protocol") or "gre"),
        str(cfg.get("TransitGatewayAddress") or "?"),
        str(cfg.get("PeerAddress") or "?"),
        ",".join(sorted(str(c) for c in cfg.get("InsideCidrBlocks") or [])) or "?",
        str(bgp.get("TransitGatewayAsn") or "?"),
        str(bgp.get("PeerAsn") or "?"),
    ]
    return " ".join(parts + ([name] if name else []))


def _connect_parts(
    item: dict[str, Any], nid: str, state: str, live: bool
) -> tuple[dict[str, Any], list[EdgeDraft]]:
    # Connect attachment attributes and edges. Transport id = the Connect
    # response (source of truth), or `ResourceId` from the listing if that
    # could not be read.
    conn = item.get(_CONNECT)
    transport = str(
        (conn or {}).get("TransportTransitGatewayAttachmentId")
        or item.get("ResourceId")
        or ""
    )
    attrs: dict[str, Any] = {}
    if transport:
        attrs["transport_attachment_id"] = transport
    if conn:
        proto = (conn.get("Options") or {}).get("Protocol")
        if proto:
            attrs["connect_protocol"] = str(proto)
    if item.get(_PEERS) is not None:
        attrs["connect_peers"] = sorted(_peer_line(p) for p in item[_PEERS])
    edges = (
        [
            EdgeDraft(
                "connect_transport",
                nid,
                transport,
                "transit_gateway_attachment",
                True,  # this Connect rides on that attachment
                {"state": state},
                live=live,
            )
        ]
        if transport
        else []
    )
    return attrs, edges


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft | None:
    if gone("transit_gateway_attachment", item.get("State")):
        # AWS says this resource no longer exists: no node (`base.GONE_STATES`).
        return None
    tags = tags_of(item)
    kind = str(item.get("ResourceType") or "")
    # `tgw-peering` is deprecated but still in the enum, and it is the same
    # peering. Matching only one string would attribute that value to the
    # peer account and turn merging off, so the card would appear twice.
    peering = kind in ("peering", "tgw-peering")
    # Peering targets a TGW in another region, so place it on the local TGW
    # side instead of the attached side (see module docstring).
    owner, extra = ctx.attribute(
        item, "TransitGatewayOwnerId" if peering else "ResourceOwnerId"
    )
    native = item["TransitGatewayAttachmentId"]
    nid = node_id("transit_gateway_attachment", owner, ctx.region, native)
    state = str(item.get("State") or "")
    live = alive(state)
    edges: list[EdgeDraft] = []
    if item.get("TransitGatewayId"):
        edges.append(
            EdgeDraft(
                "attachment",
                nid,
                str(item["TransitGatewayId"]),
                "transit_gateway",
                False,
                {"state": state},
                live=live,
            )
        )
    # Link only resources that have a node type. Peering has no node yet, so
    # a missing target stays in unresolved_refs (ADR 0002 section 5).
    # direct-connect-gateway got a node in 2.1.0: the DXGW to TGW relation is
    # drawn only by this edge; the DXGW side association is an attribute
    # (ADR 0010).
    target_type = _RESOURCE_NODE_TYPES.get(str(item.get("ResourceType") or ""))
    connect_attrs: dict[str, Any] = {}
    if _is_connect(item):
        connect_attrs, connect_edges = _connect_parts(item, nid, state, live)
        edges.extend(connect_edges)
    if target_type and item.get("ResourceId"):
        edges.append(
            EdgeDraft(
                "attachment",
                nid,
                str(item["ResourceId"]),
                target_type,
                False,
                {"state": state},
                live=live,
            )
        )
    node = Node(
        id=nid,
        type="transit_gateway_attachment",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        name=tags.get("Name"),
        attributes={
            "state": state,
            "resource_type": item.get("ResourceType"),
            "resource_id": item.get("ResourceId"),
            "transit_gateway_id": item.get("TransitGatewayId"),
            "transit_gateway_owner_id": item.get("TransitGatewayOwnerId"),
            # 2.13.0: console "Resource owner ID", "Associated route table ID",
            # "Association state" (as in the listing response)
            "resource_owner_id": item.get("ResourceOwnerId"),
            **_association_parts(item),
            **_vpc_parts(item),
            # Peering only: keep the value not used for attribution as a fact
            # (the account that owns the peer TGW).
            **(
                {"peer_account_id": str(item["ResourceOwnerId"])}
                if peering and item.get("ResourceOwnerId")
                else {}
            ),
            **connect_attrs,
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
        # A peering attachment is one resource that appears in the responses
        # of both regions (same id). The response lacks the peer region, so
        # the canonical region (section 2-1) cannot be computed; merge by
        # native id instead (section 2-2). Other kinds live in one region
        # only, so this switch stays off for them.
        shared_native=peering,
    )


SERVICE = Service(spec=SPEC, build=build, enrich=enrich)
