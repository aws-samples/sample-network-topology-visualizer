"""Collect global Direct Connect gateway configuration and associations.

Use global in Node.id's region component to merge regional views.
Record coverage by query region and build TGW links from TGW
attachments.

The first global resource (ADR 0010). A DXGW is a global route reflector
that ties together VGWs and TGWs of many regions and accounts (its ARN has
no region). Yet there is no global endpoint, so every regional endpoint
returns the same list (section 5.3 "which region to call"). The collector
walks the (account, region) product, so it meets the same DXGW once per
region. Two things are therefore done differently:

1. The region slot of the id is `GLOBAL`, `region` is null, and the parent
   is the account node. The id is the same from any region, so the "keep
   the first seen" rule in `collect._resolve` doubles as deduplication.
   Putting the queried region into the id would multiply one DXGW by the
   number of regions.
2. Coverage is kept per region. The calls really happened per region, and
   each call success or failure is a separate fact. If one region is
   denied and another succeeds, the node exists and only that region
   coverage is denied, which is correct.

One follow-up call: `DescribeDirectConnectGatewayAssociations` (once per
DXGW, paginated). The id, region and owner account of each associated
gateway (VGW, TGW) are stored as attributes. The edge to a TGW is not made
here: the TGW attachment (`ResourceType=direct-connect-gateway`) is the same
fact and already points at the DXGW, so it is drawn once (section 5.2).
VGWs have no node type yet and stay attributes.
`DescribeDirectConnectGatewayAttachments` is not called: it is the same
fact as `directConnectGatewayId` in the VIF response (section 5.1).

The follow-up call cannot be made without arguments
(`DirectConnectClientException`), so each DXGW id is passed.
`stateChangeError` is not stored (error text is status).
`totalPrefixPoolAllocations` is a capacity counter.
"""

from __future__ import annotations

from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from ..model import GLOBAL, Node, Reason, node_id
from .base import (
    Ctx,
    Fetched,
    NodeDraft,
    Service,
    Spec,
    alive,
    classify,
    draft,
    gone,
    pages,
)
from .base import sorted_strs as _sorted
from .direct_connect_connection import dx_tags

SPEC = Spec(
    "directconnect",
    "describe_direct_connect_gateways",
    "directConnectGateways",
    "directconnect:DescribeDirectConnectGateways",
)

_ASSOCIATIONS = (
    "directConnectGatewayAssociations",
    "describe_direct_connect_gateway_associations",
    "directconnect:DescribeDirectConnectGatewayAssociations",
)


def enrich(client: Any, items: list[Fetched]) -> list[Fetched]:
    """Query additional Direct Connect gateway association details.

    client: boto3 client for this service
    items: Fetched items from the listing API

    A failure only lands in the `reasons` of that DXGW. Items are never
    dropped: removing a denied DXGW would say "there is no DXGW", which is
    false. Response keys are merged into the payload as AWS names them. If
    the read fails, the key is not created (`[]` is a different fact, "no
    associations", ADR 0007).
    """
    key, method, api = _ASSOCIATIONS
    out: list[Fetched] = []
    for item in items:
        dxgw_id = item.payload.get("directConnectGatewayId")
        payload = dict(item.payload)
        reasons: list[Reason] = list(item.reasons)
        if not dxgw_id:
            reasons.append(
                Reason(code="api_error", api=api, message="directConnectGatewayId 없음")
            )
        else:
            try:
                payload[key] = pages(
                    client, method, key, directConnectGatewayId=dxgw_id
                )
            except (ClientError, BotoCoreError) as exc:
                reasons.append(classify(exc, api)[1])
        out.append(Fetched(payload=payload, reasons=tuple(reasons)))
    return out


def _gateway_ids(associations: list[dict[str, Any]], gateway_type: str) -> list[str]:
    # Peer gateway ids of live associations. A dead (disassociated)
    # association is not a relation (ADR 0002 section 3).
    return _sorted(
        (a.get("associatedGateway") or {}).get("id")
        for a in associations
        if str((a.get("associatedGateway") or {}).get("type") or "") == gateway_type
        and alive(a.get("associationState"))
    )


def _association_rows(associations: list[dict[str, Any]]) -> list[str]:
    rows = []
    for a in associations:
        g = a.get("associatedGateway") or {}
        prefixes = sorted(
            str(p.get("cidr"))
            for p in a.get("allowedPrefixesToDirectConnectGateway") or []
            if p.get("cidr")
        )
        rows.append(
            "\t".join(
                (
                    str(a.get("associationId") or ""),
                    str(g.get("id") or ""),
                    str(g.get("type") or ""),
                    str(g.get("region") or ""),
                    str(g.get("ownerAccount") or ""),
                    str(a.get("associationState") or ""),
                    ",".join(prefixes),
                )
            )
        )
    return sorted(rows)


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft | None:
    if gone("direct_connect_gateway", item.get("directConnectGatewayState")):
        # AWS says this resource no longer exists: no node (`base.GONE_STATES`).
        return None
    tags = dx_tags(item)
    owner, extra = ctx.attribute(item, "ownerAccount")
    native = item["directConnectGatewayId"]
    attributes: dict[str, Any] = {
        "state": item.get("directConnectGatewayState"),
        "amazon_side_asn": item.get("amazonSideAsn"),
        **extra,
    }
    # If the follow-up call failed the key is absent (could not read). Read
    # with zero results gives `[]` (none).
    associations = item.get(_ASSOCIATIONS[0])
    if associations is not None:
        attributes["associated_transit_gateway_ids"] = _gateway_ids(
            associations, "transitGateway"
        )
        attributes["associated_virtual_private_gateway_ids"] = _gateway_ids(
            associations, "virtualPrivateGateway"
        )
        # Which regions and accounts the associated gateways are in: makes the
        # boundaries the DXGW connects visible at a glance.
        live = [
            a.get("associatedGateway") or {}
            for a in associations
            if alive(a.get("associationState"))
        ]
        attributes["associated_regions"] = _sorted(g.get("region") for g in live)
        attributes["associated_account_ids"] = _sorted(
            g.get("ownerAccount") for g in live
        )
        # One console "Gateway associations" table row (user decision
        # 2026-10-24) = "association id TAB gateway id TAB gateway type TAB
        # region TAB account TAB state TAB allowed prefixes (comma, sorted)",
        # sorted by association id. Disassociated rows are kept with their
        # state, as in the console; this differs from the id lists above,
        # which hold live associations only.
        attributes["gateway_associations"] = _association_rows(associations)
    node = Node(
        id=node_id("direct_connect_gateway", owner, GLOBAL, native),
        type="direct_connect_gateway",
        account_id=owner,
        region=None,
        native_id=native,
        name=tags.get("Name") or (item.get("directConnectGatewayName") or None),
        attributes=attributes,
        tags=tags,
    )
    return draft(
        node=node,
        ctx=ctx,
        parents=(node_id("account", owner),),
        parent_types=("account",),
    )


SERVICE = Service(spec=SPEC, build=build, enrich=enrich)
