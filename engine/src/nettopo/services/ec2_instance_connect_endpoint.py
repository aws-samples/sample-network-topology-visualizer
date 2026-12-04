"""Collect EC2 Instance Connect endpoints in their configured subnets.

An EIC endpoint lives as one ENI in one subnet. Its location is
expressed only by the parent chain (subnet, VPC, region), same as EC2
instances. SSH and RDP through this endpoint take a private path, so no
line is drawn toward the internet.

`state` (create-complete and so on) is kept like the `state` of subnets
and NAT gateways. It is a slowly changing lifecycle state, and drawing
an endpoint that is being deleted as if it were normal would mislead
people into thinking they can connect through it now.
"""

from __future__ import annotations

from typing import Any

from ..model import Node, node_id
from .base import Ctx, NodeDraft, Service, Spec, draft, gone, tags_of
from .base import sorted_strs as _sorted

SPEC = Spec(
    "ec2",
    "describe_instance_connect_endpoints",
    "InstanceConnectEndpoints",
    "ec2:DescribeInstanceConnectEndpoints",
)


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft | None:
    if gone("ec2_instance_connect_endpoint", item.get("State")):
        # AWS says this resource no longer exists, so do not make a node
        # (see `base.GONE_STATES`).
        return None
    tags = tags_of(item)
    owner, extra = ctx.attribute(item)
    native = item["InstanceConnectEndpointId"]
    # Add parent candidates only when present (same reason as ec2_instance):
    # a missing ID in the chain would stop the fallback to the region.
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
        id=node_id("ec2_instance_connect_endpoint", owner, ctx.region, native),
        type="ec2_instance_connect_endpoint",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        arn=item.get("InstanceConnectEndpointArn"),
        name=tags.get("Name"),
        attributes={
            "state": item.get("State"),
            "availability_zone": item.get("AvailabilityZone"),
            "preserve_client_ip": item.get("PreserveClientIp"),
            "security_group_ids": _sorted(item.get("SecurityGroupIds") or []),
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


SERVICE = Service(spec=SPEC, build=build)
