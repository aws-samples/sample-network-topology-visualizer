"""Collect Direct Connect VIF configuration and gateway links.

Use the region as parent if a hosted VIF's connection is outside scope.
Exclude authentication keys and router configuration. Store BGP state in
observations, separate from topology.

ADR 0010. A VIF is an 802.1Q VLAN plus a BGP session on a connection. Its
parent is the connection (deleting the connection removes the VIF too, ADR
0002 section 1); with no connection it falls back to the region. Hosted VIFs
are that case: in the VIF owner account the connection belongs to another
account (or a partner), so it is not in that account `DescribeConnections`
(section 5.5-2).

The only edge is VIF -> DXGW `attachment` (`directConnectGatewayId`).
`virtualGatewayId` (direct VGW link) has no target node type yet, so it
stays an attribute; an edge without an endpoint would be a dangling
reference (same call as load balancer targets in `load_balancer.py`). For a
public VIF both gateway fields being empty is normal (section 5.5-8) and is
not treated as a broken reference.

Secrets are never stored: `authKey` (VIF and `bgpPeers[]`) and
`customerRouterConfig`. `DescribeRouterConfiguration`, which returns the
whole router config, is not called (section 5.4). Peer addresses
(`amazonAddress`, `customerAddress`) used to be grouped with those but are
stored: the console shows them in VIF details (user decision 2026-10-24,
"if the console shows it, we may show it too", `bgp_peer_details`).

BGP status is not part of the structure. `bgpPeers[].bgpStatus` (up/down)
changes moment to moment and belongs to the observation contract (ADR 0006),
for the same reason as target health in `load_balancer.py`. Only peer
configuration (address family, ASN) is stored here; up/down comes out only
through the status probe (`state` below). `state`
(`virtualInterfaceState`) is stored because it is the same lifecycle field
as `state` on other kinds.

With a 4-byte ASN, `asn` is 0, so `asnLong` is read first (section 5.5-10).
"""

from __future__ import annotations

from typing import Any

from ..model import Node, node_id
from .base import Ctx, EdgeDraft, NodeDraft, Service, Spec, alive, draft, gone
from .base import sorted_strs as _sorted
from .direct_connect_connection import dx_tags

SPEC = Spec(
    "directconnect",
    "describe_virtual_interfaces",
    "virtualInterfaces",
    "directconnect:DescribeVirtualInterfaces",
)


def _asn(item: dict[str, Any]) -> int | None:
    # `asnLong` first: with a 4-byte ASN, `asn` comes back as 0.
    for key in ("asnLong", "asn"):
        value = item.get(key)
        if value:
            return int(value)
    return None


def _peer_labels(peers: list[dict[str, Any]]) -> list[str]:
    # ["ipv4:65000"]: peer configuration per address family. Status
    # (`bgpStatus`) is left out on purpose; sorted.
    labels: set[str] = set()
    for peer in peers:
        family = str(peer.get("addressFamily") or "").lower()
        if not family:
            continue
        asn = _asn(peer)
        labels.add(f"{family}:{asn}" if asn is not None else family)
    return sorted(labels)


def _peer_details(peers: list[dict[str, Any]]) -> list[str]:
    # One console "Peerings" table row = "address family TAB ASN TAB Amazon
    # address TAB customer address TAB peer ID" (tab separated scalars).
    # `authKey` and `bgpStatus` are left out on purpose (secret, status
    # layer). Sorted by row text (determinism).
    rows = []
    for peer in peers:
        asn = _asn(peer)
        rows.append(
            "\t".join(
                (
                    str(peer.get("addressFamily") or "").lower(),
                    "" if asn is None else str(asn),
                    str(peer.get("amazonAddress") or ""),
                    str(peer.get("customerAddress") or ""),
                    str(peer.get("bgpPeerId") or ""),
                )
            )
        )
    return sorted(rows)

    # Exclude authKey and customerRouterConfig from JSON attributes.


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft | None:
    if gone("direct_connect_virtual_interface", item.get("virtualInterfaceState")):
        # AWS says this resource no longer exists: no node (`base.GONE_STATES`).
        return None
    tags = dx_tags(item)
    owner, extra = ctx.attribute(item, "ownerAccount")
    native = item["virtualInterfaceId"]
    nid = node_id("direct_connect_virtual_interface", owner, ctx.region, native)
    state = str(item.get("virtualInterfaceState") or "")
    connection_id = item.get("connectionId")
    dxgw_id = item.get("directConnectGatewayId")
    edges: list[EdgeDraft] = []
    if dxgw_id:
        edges.append(
            EdgeDraft(
                "attachment",
                nid,
                str(dxgw_id),
                "direct_connect_gateway",
                False,
                {
                    "state": state,
                    "virtual_interface_type": item.get("virtualInterfaceType"),
                },
                live=alive(state),
            )
        )
    node = Node(
        id=nid,
        type="direct_connect_virtual_interface",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        name=tags.get("Name") or (item.get("virtualInterfaceName") or None),
        attributes={
            "state": state,
            "virtual_interface_type": item.get("virtualInterfaceType"),
            "connection_id": connection_id,
            "vlan": item.get("vlan"),
            "asn": _asn(item),
            "amazon_side_asn": item.get("amazonSideAsn"),
            "address_family": item.get("addressFamily"),
            "mtu": item.get("mtu"),
            "jumbo_frame_capable": item.get("jumboFrameCapable"),
            "direct_connect_gateway_id": dxgw_id or None,
            "virtual_gateway_id": item.get("virtualGatewayId") or None,
            "site_link_enabled": item.get("siteLinkEnabled"),
            # Prefixes a public VIF advertises. Empty is normal for private
            # and transit VIFs.
            "route_filter_prefixes": _sorted(
                p.get("cidr") for p in item.get("routeFilterPrefixes") or []
            ),
            "bgp_peers": _peer_labels(item.get("bgpPeers") or []),
            "bgp_peer_details": _peer_details(item.get("bgpPeers") or []),
            "amazon_address": item.get("amazonAddress") or None,
            "customer_address": item.get("customerAddress") or None,
            **extra,
        },
        tags=tags,
    )
    parents: list[str] = []
    parent_types: list[str] = []
    if connection_id:
        parents.append(
            node_id("direct_connect_connection", owner, ctx.region, str(connection_id))
        )
        parent_types.append("direct_connect_connection")
    parents.append(ctx.region_node(owner))
    parent_types.append("region")
    return draft(
        node=node,
        ctx=ctx,
        parents=tuple(parents),
        parent_types=tuple(parent_types),
        edges=edges,
    )


def state(item: dict[str, Any]) -> str | None:
    # Status probe: folds the VIF lifecycle and BGP peer up/down into one
    # value (ADR 0006 section O7, DX row). `available` means the VLAN is
    # provisioned, not that routes are being received: with every BGP
    # session down the VIF stays `available` but there is no path to on
    # premises (resource catalog section 5). Same policy as the VPN probe
    # (`vpn_connection.state`): all down -> a folded value judged `down`;
    # only some down -> the remaining peers still carry traffic, so a folded
    # `up` value (the reason text says "some down"). With no peer data at
    # all (empty `bgpPeers`) keep the VIF status as is; nothing is invented.
    # Structure collection (`with_state=False`) never calls this, so
    # `bgpStatus` never enters the structure bytes.
    status = str(item.get("virtualInterfaceState") or "").lower()
    if not status:
        return None
    if status != "available":
        return status
    peers = [str(p.get("bgpStatus") or "").lower() for p in item.get("bgpPeers") or []]
    if not peers:
        return "available"
    up = sum(1 for p in peers if p == "up")
    if up == 0:
        return "available-all-bgp-down"
    if up < len(peers):
        return "available-some-bgp-down"
    return "available"


def state_attributes(item: dict[str, Any]) -> dict[str, Any]:
    # Two BGP peer counts (integers) for the VIF line on screen, "BGP up 2/2"
    # or "BGP some down 1/2" (observation `bgp`, ADR 0006 section O7, DX
    # row). Called only in the status layer (`collect(with_state=True)`); the
    # structure bytes do not depend on BGP (same reason as `state` above,
    # invariant 2). The folded `state` value only says all / some / none and
    # drops "how many of how many", so the counts are stored here. `up`
    # counts only peers AWS reports as `up` (`down`, `unknown` and so on are
    # not counted). No `bgpPeers` key gives {}: a missing key means unknown
    # (writing 0 would mean "no peers", invariant 4).
    peers = item.get("bgpPeers")
    if not isinstance(peers, list):
        return {}
    statuses = [str(p.get("bgpStatus") or "").lower() for p in peers]
    return {
        "bgp_peer_count": len(statuses),
        "bgp_up_count": statuses.count("up"),
    }


SERVICE = Service(
    spec=SPEC, build=build, state=state, state_attributes=state_attributes
)
