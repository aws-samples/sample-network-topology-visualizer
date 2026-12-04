"""Collect EC2 instances from DescribeInstances Reservations (contract
seam 2).

The file is named after the collected type (`ec2_instance`), not
`ec2.py`, for the reason given in the `services/__init__.py` module
docstring: the EC2 service yields eleven types, so files cannot be one
per AWS service. The boto3 service name and the IAM prefix are both
`ec2`, but the type this file owns is one of those eleven (instances).
Other types (ENIs, volumes, and so on) each get their own file.

`describe_instances` wraps instances in Reservations. The result_key of
the listing call is `Reservations`, so left as is the builder would
mistake one reservation for one node (a reservation can hold several
instances). So `enrich` flattens reservations into instances. That is
not a follow-up AWS call, it only unfolds the shape of the response.
coverage.item_count counts Reservations, not instances, because
`collect.py` records `item_count` from the listing call. It can differ
from the node count, but coverage says whether the listing call
succeeded, not how many nodes there are.

Health and utilization are not configuration. Values that change from
moment to moment, such as CPU and network, and auto assigned public IPs
are not stored (invariant 2; observation contract
`schema/observation.schema.json`, ADR 0006). Only configuration such as
existence, type, state, placement, and private IP is stored. `state`
(running or stopped) changes slowly, so it is kept like the `state` of
other collectors (subnet, nat_gateway).

No edges to targets or peers are built. The location of an instance is
expressed only by the parent chain (subnet, VPC, region). A new edge
such as load balancer to instance would be a dangling reference with no
endpoint (same reason `load_balancer.py` keeps target groups only as
attributes).

Choose a collected parent in subnet, VPC, then region order.
"""

from __future__ import annotations

from typing import Any

from ..model import Node, node_id
from .base import Ctx, Fetched, NodeDraft, Service, Spec, draft, gone, tags_of
from .base import sorted_strs as _sorted

SPEC = Spec("ec2", "describe_instances", "Reservations", "ec2:DescribeInstances")


def enrich(client: Any, items: list[Fetched]) -> list[Fetched]:
    """Expand instances in Reservations into individual Fetched items.

    client: Client required by the common enrichment signature (unused
        here)
    items: Reservations and query failure reasons

    This does not call AWS again; it only unfolds the response shape.
    `OwnerId` exists only on the reservation, not in the instance payload,
    so copy the OwnerId of each reservation to its instances. That lets the
    builder attribute shared resources through `ctx.attribute` exactly like
    other collectors. Items are neither invented nor dropped: a reservation
    with zero instances simply makes no node.
    """
    out: list[Fetched] = []
    for reservation in items:
        owner = reservation.payload.get("OwnerId")
        for instance in reservation.payload.get("Instances") or []:
            payload = dict(instance)
            if owner is not None and "OwnerId" not in payload:
                payload["OwnerId"] = owner
            out.append(Fetched(payload=payload, reasons=reservation.reasons))
    return out


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft | None:
    if gone("ec2_instance", (item.get("State") or {}).get("Name")):
        # AWS says this resource no longer exists, so do not make a node
        # (see `base.GONE_STATES`).
        return None
    tags = tags_of(item)
    owner, extra = ctx.attribute(item)
    native = item["InstanceId"]
    # Add parent candidates only when present (same reason as nat_gateway).
    # For an instance without SubnetId (terminating, or an EC2-Classic
    # leftover), a missing ID in the chain would stop pass 3 from even
    # falling back to the region.
    parents: list[str] = []
    parent_types: list[str] = []
    if item.get("SubnetId"):
        parents.append(node_id("subnet", owner, ctx.region, str(item["SubnetId"])))
        parent_types.append("subnet")
    if item.get("VpcId"):
        parents.append(node_id("vpc", owner, ctx.region, str(item["VpcId"])))
        parent_types.append("vpc")
    parents.append(ctx.region_node(owner))
    parent_types.append("region")
    node = Node(
        id=node_id("ec2_instance", owner, ctx.region, native),
        type="ec2_instance",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        name=tags.get("Name"),
        attributes={
            "instance_type": item.get("InstanceType"),
            "state": (item.get("State") or {}).get("Name"),
            "availability_zone": (item.get("Placement") or {}).get("AvailabilityZone"),
            "private_ip_address": item.get("PrivateIpAddress"),
            "security_group_ids": _sorted(
                g.get("GroupId") for g in item.get("SecurityGroups") or []
            ),
            **extra,
        },
        tags=tags,
    )
    return draft(
        node=node,
        ctx=ctx,
        parents=tuple(parents),
        parent_types=tuple(parent_types),
    )


SERVICE = Service(spec=SPEC, build=build, enrich=enrich)
