"""Link VPC endpoints to the load balancers or firewalls providing them.

Resolve Network Firewall endpoint IDs first, then service names.
If the provider is not uniquely identified, omit the relationship and
record its service name in Joined.unresolved.

endpoint_provider edges (schema 2.8.0, ADR 0002 section 9, user decision
2026-10-20). This is the middle hop of the inspection path "subnet ->
(route) -> GWLB endpoint -> GWLB -> appliance". The first hop (route ->
endpoint) is already the route edge (a vpce- target = vpc_endpoint node,
route_table.py) and the last hop (GWLB -> appliance) is
load_balancer_target. This file links the part in between: where the
endpoint hands off traffic.

The endpoint (consumer side) knows only its ServiceName. The account that
provides the service answers "which GWLB is behind it" through
DescribeVpcEndpointServiceConfigurations (the LB draft carries those names
as endpoint_service_names; services/load_balancer.py
join_endpoint_services). Pass 3 links by name, so a provider in another
account is linked too when that account was collected (service names embed
the region and do not collide across accounts).

Network Firewall endpoints use the same edge. A firewall endpoint is an
AWS-managed (RequesterManaged) GWLB endpoint whose service belongs to an AWS
account, so the name key above cannot link it. Instead the
firewall_endpoint_ids of the firewall
(FirewallStatus.SyncStates[az].Attachment.EndpointId,
services/network_firewall.py) names that endpoint id -> resolved_by =
firewall_endpoint. The firewall key wins first because the id is exact.
"Traffic from this subnet passes the firewall" then shows as the route
line (subnet -> firewall endpoint) plus this line (endpoint -> firewall).

Interface endpoint -> NLB (third-party PrivateLink, 2.8.0, user decision
2026-10-20) uses the same key. Only interface endpoints for customer or
partner services (...vpce-svc-...) are considered; AWS services have no LB
that we draw behind them. If the provider account was not collected there
is no line, and the service_owner of the endpoint (consumer side
DescribeVpcEndpointServices, services/vpc_endpoint.py) says which account
owns the service.

If not found, do not invent it: leave the service name in the
unresolved_refs of the endpoint (ADR 0002 section 5). Either the provider
was not collected (another account, out of scope) or the endpoint services
of that LB could not be read (that LB is partial with a reason, invariant
4). Deterministic (invariant 2): visit endpoints in id order; edges are in
id order.
"""

from __future__ import annotations

from dataclasses import dataclass

from .model import Edge
from .services.base import NodeDraft, alive

EDGE_TYPE = "endpoint_provider"
# Endpoint types (AWS VpcEndpointType) that produce this edge: GWLB endpoints
# and interface endpoints (customer or partner services only).
_GWLB_ENDPOINT = "GatewayLoadBalancer"
_INTERFACE = "Interface"
_CUSTOMER_SERVICE = ".vpce-svc-"


@dataclass(slots=True)
class Joined:
    """Store links between VPC endpoints and collected service
    providers.

    edges: Relationships between endpoints and service providers
    unresolved: Unresolved service names by endpoint Node.id
    """

    edges: list[Edge]
    unresolved: dict[str, set[str]]


def _edge(src: str, dst: str, service: str, how: str) -> Edge:
    return Edge(
        id="|".join((EDGE_TYPE, src, dst)),
        type=EDGE_TYPE,
        source=src,
        target=dst,
        directed=True,
        attributes={"service_name": service, "resolved_by": how},
    )


def join(kept: list[NodeDraft], ids: set[str]) -> Joined:
    """Return relationships between VPC endpoints and collected
    providers.

    kept: Collected endpoints, load balancers, and Network Firewalls
    ids: Node.id values included in the collection result

    Record ambiguous or missing providers in Joined.unresolved by
    service
    name. Do not make additional API calls. A load balancer is linked only
    when exactly one LB matches the service name.
    """
    providers: dict[str, set[str]] = {}
    # (account, region, endpoint id) -> firewall node ids. A firewall endpoint
    # lives in the same account and region as its firewall.
    firewalls: dict[tuple[str, str, str], set[str]] = {}
    for d in kept:
        n = d.node
        if n.type == "network_firewall":
            for eid in n.attributes.get("firewall_endpoint_ids") or []:
                firewalls.setdefault(
                    (n.account_id, n.region or "", str(eid)), set()
                ).add(n.id)
            continue
        if n.type != "load_balancer" or not alive(n.attributes.get("state")):
            continue
        for name in n.attributes.get("endpoint_service_names") or []:
            providers.setdefault(str(name), set()).add(n.id)
    edges: list[Edge] = []
    unresolved: dict[str, set[str]] = {}
    for d in sorted(kept, key=lambda x: x.node.id):
        n = d.node
        a = n.attributes
        if n.type != "vpc_endpoint" or a.get("endpoint_type") not in (
            _GWLB_ENDPOINT,
            _INTERFACE,
        ):
            continue
        if a.get("endpoint_type") == _INTERFACE and _CUSTOMER_SERVICE not in str(
            a.get("service_name") or ""
        ):
            # Interface endpoint for an AWS service (S3, SSM, ...): there is
            # no LB that we draw behind it.
            continue
        if not alive(a.get("state")):
            continue  # dead endpoints hand off nothing (ADR 0002 section 3)
        service = str(a.get("service_name") or "")
        # 1. Firewall endpoint: the endpoint id is in firewall_endpoint_ids.
        fws = sorted(
            x
            for x in firewalls.get(
                (n.account_id, n.region or "", n.native_id or ""), set()
            )
            if x in ids
        )
        if len(fws) == 1:
            edges.append(_edge(n.id, fws[0], service, "firewall_endpoint"))
            continue
        if not service:
            continue
        # 2. The GWLB (or NLB) that provides the endpoint service.
        lbs = sorted(x for x in providers.get(service, set()) if x in ids)
        if len(lbs) == 1:
            edges.append(_edge(n.id, lbs[0], service, "endpoint_service"))
        else:
            unresolved.setdefault(n.id, set()).add(service)
    return Joined(edges=edges, unresolved=unresolved)
