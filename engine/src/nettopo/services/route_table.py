"""Collect route table subnet associations and links to route targets.

Group destinations sharing a target into one link. Resolve targets after
full collection. Read customer-managed prefix list entries; retain only
metadata for AWS-managed lists. On additional query failure, omit the
affected attribute and record its reason in partial_reasons.

The two edge kinds made here differ:
- `association`: the target is known to be a subnet (`target_type="subnet"`).
- `route`: the target kind is unknown (`target_type=None`). It can be
  `igw-`, `nat-`, `tgw-`, `vpce-`, `eni-`, or a secondary resource (VPN,
  Core Network). Pass 3 looks it up by native id and, if not found, leaves
  it in `unresolved_refs` (ADR 0002 section 5). Missing nodes are never
  invented.

No line per destination: routes are grouped per target (ADR 0002 section 4).
If 50 routes all go to the TGW, that is one line, not 50, and the
destination list is an attribute of that line.

Prefix list expansion (schema 2.10.0, ADR 0002 section 12-1, canvas
principles section 17.33): for routes whose destination is `pl-...`, read
names and owners with `DescribeManagedPrefixLists` in that pair (AWS
managed = `OwnerId` "AWS", for example S3 and DynamoDB), and read CIDR
entries with `GetManagedPrefixListEntries` only for customer managed lists
(the AWS managed S3 list has hundreds of lines and is not customer
configuration). These are table attributes, not edges: `prefix_lists`
("<pl-id> <aws|customer> <name>"), `prefix_list_entries`
("<pl-id> <CIDR>", customer managed only), and `prefix_list_entries_unread`
(ids of customer managed lists whose entries could not be read). A denial
is a reason on the tables that use the list (invariant 4, no key created):
"list without a name" and "list whose name could not be read" must not
look the same. Lists this account cannot see (sharing was cut) get no
invented name (absent from the key).

Route table matching the console "Routes" tab (schema 2.13.0, info panel
redesign, user decision 2026-10-24: "values the console shows, we show
too"): `routes` = one string per route, "<destination> <target> <state>
<origin>" (console columns destination, target, status, route origin;
"propagated" means origin `EnableVgwRoutePropagation`). The VPC local route
(`local`) is included too. It gets no edge since there is no target node
(same `route` edge rule as above), but the console always shows it on the
first line. Leaving it out made `route_count` (3) and the screen line count
(2) disagree, which reads as "a route is missing" (measured 2026-10-24).
The target is the id AWS returns (for Cloud WAN, the last ARN segment: an
ARN that carries an account id is not stored as screen material). Since
per-route state lives here, the edge `blackhole` (OR over the target group)
only feeds the line verdict, and the edge `blackhole_destinations` holds
only the destinations actually dead on that line, so healthy routes to the
same target are not painted as blackholes.
`edge_association_gateway_ids` (console "Edge associations", gateway
associations) and `propagating_vgw_ids` ("Route propagation", VGWs with
propagation on) come from the same response.
"""

from __future__ import annotations

from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from ..model import Node, Reason, node_id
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
    pages,
    tags_of,
)

SPEC = Spec("ec2", "describe_route_tables", "RouteTables", "ec2:DescribeRouteTables")
PREFIX_LIST_API = "ec2:DescribeManagedPrefixLists"
PREFIX_ENTRIES_API = "ec2:GetManagedPrefixListEntries"
_PL = "_PrefixLists"
# Owner (`OwnerId`) of AWS managed prefix lists. Measured: all AWS managed
# lists such as `com.amazonaws.<region>.s3` have owner "AWS".
_AWS_OWNER = "AWS"


def _pl_refs(item: dict[str, Any]) -> set[str]:
    return {
        str(r["DestinationPrefixListId"])
        for r in item.get("Routes") or []
        if r.get("DestinationPrefixListId")
    }


def enrich(client: Any, items: list[Fetched]) -> list[Fetched]:
    """Query route prefix lists and enrich customer-managed list
    entries.

    client: boto3 client for this service
    items: Fetched items from the listing API

    Read the prefix lists the routes point to once per pair. Pairs that use
    no list make no call.

    Do not narrow with `PrefixListIds`: if even one unknown id is mixed in,
    AWS rejects the whole call with `InvalidPrefixListID.NotFound`, so one
    list whose sharing was cut would erase every name in that pair. Read all
    lists this account can see and pick the ones in use (about 20 AWS
    managed lists per region).
    """
    wanted = sorted({pl for it in items for pl in _pl_refs(it.payload)})
    if not wanted:
        return items
    try:
        lists = pages(client, "describe_managed_prefix_lists", "PrefixLists")
    except (ClientError, BotoCoreError) as exc:
        reason = classify(exc, PREFIX_LIST_API)[1]
        return [
            Fetched(it.payload, it.reasons + (reason,)) if _pl_refs(it.payload) else it
            for it in items
        ]
    seen = {str(p.get("PrefixListId")): p for p in lists if p.get("PrefixListId")}
    info: dict[str, dict[str, Any]] = {}
    failed: dict[str, Reason] = {}
    for pl in wanted:
        raw = seen.get(pl)
        if raw is None:
            # A list this account cannot see. Do not invent a name; the
            # screen shows the id as is.
            continue
        managed = str(raw.get("OwnerId") or "") == _AWS_OWNER
        entries: list[str] | None = None
        if not managed:
            try:
                got = pages(
                    client,
                    "get_managed_prefix_list_entries",
                    "Entries",
                    PrefixListId=pl,
                )
            except (ClientError, BotoCoreError) as exc:
                failed[pl] = classify(exc, PREFIX_ENTRIES_API)[1]
            else:
                entries = sorted({str(e["Cidr"]) for e in got if e.get("Cidr")})
        info[pl] = {
            "name": str(raw.get("PrefixListName") or ""),
            "managed": managed,
            "entries": entries,
        }
    out: list[Fetched] = []
    for it in items:
        refs = sorted(_pl_refs(it.payload))
        if not refs:
            out.append(it)
            continue
        reasons = list(it.reasons)
        for pl in refs:
            r = failed.get(pl)
            if r is not None and r not in reasons:
                reasons.append(r)
        payload = {**it.payload, _PL: {pl: info[pl] for pl in refs if pl in info}}
        out.append(Fetched(payload, tuple(reasons)))
    return out


def _prefix_attributes(pls: dict[str, dict[str, Any]]) -> dict[str, Any]:
    # The prefix list attribute set (sorted scalar arrays, contract
    # `$defs/attributes`). No customer managed list means no entry keys.
    out: dict[str, Any] = {
        "prefix_lists": sorted(
            f"{pl} {'aws' if v['managed'] else 'customer'} {v['name']}".rstrip()
            for pl, v in pls.items()
        )
    }
    customer = {pl: v for pl, v in pls.items() if not v["managed"]}
    if customer:
        out["prefix_list_entries"] = sorted(
            f"{pl} {c}" for pl, v in customer.items() for c in v["entries"] or []
        )
    unread = sorted(pl for pl, v in customer.items() if v["entries"] is None)
    if unread:
        out["prefix_list_entries_unread"] = unread
    return out


# Route target keys. The first one with a value wins. `GatewayId` holds
# `local` (the VPC own CIDR) or `igw-` / `vpce-`, so it goes after the
# specific keys.
_ROUTE_TARGET_KEYS = (
    "TransitGatewayId",
    "NatGatewayId",
    "VpcPeeringConnectionId",
    "EgressOnlyInternetGatewayId",
    "CarrierGatewayId",
    "LocalGatewayId",
    "NetworkInterfaceId",
    "InstanceId",
    "CoreNetworkArn",
    "GatewayId",
)


def _route_target(route: dict[str, Any]) -> str | None:
    for key in _ROUTE_TARGET_KEYS:
        value = route.get(key)
        if value and str(value) != "local":
            if key == "CoreNetworkArn":
                # 2.11.0, ADR 0002 section 13-2: a Cloud WAN core network
                # only comes as an ARN
                # (`arn:aws:networkmanager::<account>:core-network/<id>`).
                # The node native id is the last segment (`core-network-...`),
                # so pass 3 must look up that segment to link the core
                # network node. Left as the ARN it always ended up in
                # `unresolved_refs`. If not found, the id stays there.
                return str(value).rsplit("/", 1)[-1]
            return str(value)
    return None


_PROPAGATED = "EnableVgwRoutePropagation"


def _destination(route: dict[str, Any]) -> str | None:
    value = (
        route.get("DestinationCidrBlock")
        or route.get("DestinationIpv6CidrBlock")
        or route.get("DestinationPrefixListId")
    )
    return str(value) if value else None


def _route_line(route: dict[str, Any]) -> str:
    # One route -> material for one console "Routes" table line (scalar).
    # Empty cells are "-" so the space separated slots do not shift.
    target = _route_target(route) or (
        "local" if str(route.get("GatewayId") or "") == "local" else "-"
    )
    return " ".join(
        [
            _destination(route) or "-",
            target,
            str(route.get("State") or "-").lower(),
            str(route.get("Origin") or "-"),
        ]
    )


def _quota_routes(routes: list[dict[str, Any]]) -> dict[str, int]:
    static = [r for r in routes if r.get("Origin") != _PROPAGATED]
    return {
        "ipv4_route_count": sum(
            1
            for r in static
            if r.get("DestinationCidrBlock") or r.get("DestinationPrefixListId")
        ),
        "ipv6_route_count": sum(1 for r in static if r.get("DestinationIpv6CidrBlock")),
        "propagated_route_count": len(routes) - len(static),
    }


# Group destinations sharing a route target into one relationship.
def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft:
    tags = tags_of(item)
    owner, extra = ctx.attribute(item)
    native = item["RouteTableId"]
    nid = node_id("route_table", owner, ctx.region, native)
    associations = item.get("Associations") or []
    routes = item.get("Routes") or []
    edges: list[EdgeDraft] = []

    edge_gateways: set[str] = set()
    for association in associations:
        subnet = association.get("SubnetId")
        if not subnet:
            # The main association has no subnet; it is kept as
            # attributes.main. Gateway associations (edge associations) are
            # kept as an attribute (2.13.0).
            if association.get("GatewayId") and alive(
                (association.get("AssociationState") or {}).get("State")
            ):
                edge_gateways.add(str(association["GatewayId"]))
            continue
        state = str(
            (association.get("AssociationState") or {}).get("State") or "associated"
        )
        edges.append(
            EdgeDraft(
                "association",
                nid,
                str(subnet),
                "subnet",
                False,
                {"state": state},
                live=alive(state),
            )
        )

    # No line per destination: group by target (ADR 0002 section 4).
    grouped: dict[str, dict[str, Any]] = {}
    for route in routes:
        target = _route_target(route)
        if target is None:
            continue
        bucket = grouped.setdefault(
            target, {"destinations": set(), "dead": set(), "blackhole": False}
        )
        destination = _destination(route)
        if destination:
            bucket["destinations"].add(destination)
        if str(route.get("State") or "").lower() == "blackhole":
            bucket["blackhole"] = True
            if destination:
                bucket["dead"].add(destination)
    for target, bucket in grouped.items():
        edges.append(
            EdgeDraft(
                "route",
                nid,
                target,
                None,
                True,
                {
                    "destinations": sorted(bucket["destinations"]),
                    "blackhole": bucket["blackhole"],
                    # 2.13.0: only destinations that are actually dead on this line (healthy routes to the same target are not included)
                    "blackhole_destinations": sorted(bucket["dead"]),
                },
            )
        )

    node = Node(
        id=nid,
        type="route_table",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        name=tags.get("Name"),
        attributes={
            "main": any(a.get("Main") for a in associations),
            "association_count": len(associations),
            "route_count": len(routes),
            # Quota units (ADR 0011 D3). `route_count` mixes families; the
            # quotas are separate for IPv4 and IPv6 (500 each) and for
            # propagated routes (100). Measured 2026-10-04: AWS/Usage
            # `RoutesPerRouteTable` = non-propagated IPv4 + prefix lists
            # (1 each, local included), 18/18 match. Whether propagated
            # routes are excluded is unmeasured: the dev account has none.
            **_quota_routes(routes),
            # Console "Routes" table (2.13.0, see module docstring). Local
            # included, so the line count equals `route_count`.
            "routes": sorted(_route_line(r) for r in routes),
            "edge_association_gateway_ids": sorted(edge_gateways),
            "propagating_vgw_ids": sorted(
                {
                    str(v["GatewayId"])
                    for v in item.get("PropagatingVgws") or []
                    if v.get("GatewayId")
                }
            ),
            # Prefix lists (2.10.0). No key means no list in use, or it
            # could not be read (then this node is `partial`).
            **(_prefix_attributes(item[_PL]) if item.get(_PL) is not None else {}),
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


SERVICE = Service(spec=SPEC, build=build, enrich=enrich)
