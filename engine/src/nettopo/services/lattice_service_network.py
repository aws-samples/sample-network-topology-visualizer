"""Collect VPC Lattice service networks and VPC and service
associations (contract seam 2, schema 2.11.0, ADR 0002 section 13-3).

A service network is a regional resource. It does not live in a VPC, so
the parent is the region. The VPCs and services attached to it are read
with two follow-up calls:

- `ListServiceNetworkVpcAssociations(serviceNetworkIdentifier=...)`
  gives edge `lattice_vpc_association` (service network to VPC,
  undirected, found by VPC ID because VPC IDs do not collide across
  accounts). Clients inside that VPC call the services of this network
  by name.
- `ListServiceNetworkServiceAssociations(serviceNetworkIdentifier=...)`
  gives edge `lattice_service_association` (service network to service).
  The screen shows it in the two details panels, not as a line
  (`docs/canvas-principles.md` section 17.40).

Unresolved links are not invented. `unresolved_vpc_associations` holds
"<vpc id> not_collected" (pass 3, a VPC not in this snapshot), and the
same goes for services (`unresolved_service_associations`). Dead
associations (`DELETE_IN_PROGRESS`, `CREATE_FAILED`) make no line. A
denied follow-up call becomes a reason on that network: omit the
affected attribute, draw no line, and record the reason in
partial_reasons (invariant 4). "No VPC attached"
(`vpc_association_count` = 0) and "not read" (key absent plus partial)
must not look the same.

If the owner account (the account in the ARN) is in scope, attribute
the node to it (RAM sharing, ADR 0002 section 2, `Ctx.attribute`). The
view from an account the network is shared with sees only its own
associations (same reason as in the `core_network.py` header), so only
the owner account view becomes a node.

The `status` of associations and of the network is stored only as the
`state` of the association line (same as TGW attachment lines). The dev
account has no Lattice, so this was measured only against synthetic
fixtures.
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
    classify,
    draft,
    pages,
)

SPEC = Spec(
    "vpc-lattice",
    "list_service_networks",
    "items",
    "vpc-lattice:ListServiceNetworks",
)
VPC_ASSOC_API = "vpc-lattice:ListServiceNetworkVpcAssociations"
SVC_ASSOC_API = "vpc-lattice:ListServiceNetworkServiceAssociations"
_VPCS = "_VpcAssociations"
_SVCS = "_ServiceAssociations"
VPC_WHY = "unresolved_vpc_associations"
SVC_WHY = "unresolved_service_associations"
# The association does not exist yet (or any more), so draw no line
# (ADR 0002 section 3; Lattice states are upper case with underscores).
DEAD = frozenset({"DELETE_IN_PROGRESS", "CREATE_FAILED"})


def arn_account(arn: str) -> str | None:
    parts = str(arn).split(":", 5)
    return parts[4] if len(parts) == 6 and parts[4] else None


def enrich(client: Any, items: list[Fetched]) -> list[Fetched]:
    """Query VPCs and services associated with a service network.

    client: boto3 client for this service
    items: Fetched items from the listing API
    """
    out: list[Fetched] = []
    for it in items:
        sid = str(it.payload["id"])
        payload = dict(it.payload)
        reasons = list(it.reasons)
        for method, api, key in (
            ("list_service_network_vpc_associations", VPC_ASSOC_API, _VPCS),
            ("list_service_network_service_associations", SVC_ASSOC_API, _SVCS),
        ):
            try:
                payload[key] = pages(
                    client, method, "items", serviceNetworkIdentifier=sid
                )
            except (ClientError, BotoCoreError) as exc:
                reasons.append(classify(exc, api)[1])
        out.append(Fetched(payload, tuple(reasons)))
    return out


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft | None:
    raw_owner = arn_account(str(item.get("arn") or ""))
    if raw_owner and raw_owner != ctx.account_id and raw_owner in ctx.scope_accounts:
        # The owner account view sees every association (see module docstring).
        return None
    owner, extra = ctx.attribute({"OwnerId": raw_owner})
    native = str(item["id"])
    nid = node_id("lattice_service_network", owner, ctx.region, native)
    attributes: dict[str, Any] = {**extra}
    edges: list[EdgeDraft] = []
    vpcs = item.get(_VPCS)
    if vpcs is not None:
        live = [
            a for a in vpcs if str(a.get("status") or "") not in DEAD and a.get("vpcId")
        ]
        attributes["vpc_association_count"] = len({str(a["vpcId"]) for a in live})
        for a in sorted(live, key=lambda x: str(x["vpcId"])):
            edges.append(
                EdgeDraft(
                    "lattice_vpc_association",
                    nid,
                    str(a["vpcId"]),
                    "vpc",
                    False,
                    {"state": str(a.get("status") or "").lower()},
                    disc=None,
                    why_attr=VPC_WHY,
                )
            )
    svcs = item.get(_SVCS)
    if svcs is not None:
        live = [
            s
            for s in svcs
            if str(s.get("status") or "") not in DEAD and s.get("serviceId")
        ]
        attributes["service_association_count"] = len(
            {str(s["serviceId"]) for s in live}
        )
        for s in sorted(live, key=lambda x: str(x["serviceId"])):
            edges.append(
                EdgeDraft(
                    "lattice_service_association",
                    nid,
                    str(s["serviceId"]),
                    "lattice_service",
                    False,
                    {"state": str(s.get("status") or "").lower()},
                    ref=str(s.get("serviceName") or s["serviceId"]),
                    why_attr=SVC_WHY,
                )
            )
    node = Node(
        id=nid,
        type="lattice_service_network",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        arn=item.get("arn"),
        name=item.get("name") or native,
        attributes=attributes,
    )
    return draft(
        node=node,
        ctx=ctx,
        parents=(ctx.region_node(owner),),
        parent_types=("region",),
        edges=edges,
    )


SERVICE = Service(spec=SPEC, build=build, enrich=enrich)
