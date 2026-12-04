"""Collect regional Direct Connect connection configuration (dedicated
and hosted; contract seam 2, first secondary resource type, ADR 0010).

This is a regional resource. `DescribeConnections` returns only the
connections of that regional endpoint (`docs/resource-catalog.md`
section 5.3). Use the region as the parent: a connection sits outside
any VPC (at the on premises to AWS boundary) and survives VPC deletion
(same rule as IGW and TGW in ADR 0002 section 1).

Hosted connections come from the same API in the same shape
(`DescribeHostedConnections` is for partners only). No explicit field
says a connection is hosted, so `partner_name` is stored as is and no
judgment is made.

Secrets, capacity counters, and state are not stored: `macSecKeys[]`
(CKN, secretARN), `loaIssueTime`, `rateLimiterStatus`, `prefixPool*`
(section 5.4 "exclude"). MACsec is expressed only through the
configuration field `encryption_mode`. Exclude MACsec keys and transient
port encryption state: `portEncryptionStatus` (Encryption Up or Down)
changes from moment to moment and belongs to the observation contract
(ADR 0006), same reason as target health in `load_balancer.py`.
`connectionState` is a lifecycle field like the `state` of other types,
so it is stored.

Virtual interfaces are not in this file; their links are resolved
separately. Connection to VIF is a parent relation and the VIF response
carries `connectionId`, so `direct_connect_virtual_interface.py` points
at this node as a parent candidate.
"""

from __future__ import annotations

from typing import Any

from ..model import Node, node_id
from .base import Ctx, NodeDraft, Service, Spec, draft, gone, tags_of

# The IAM prefix is `directconnect:`. Response keys are lower camelCase
# (`connections`, `ownerAccount`). There is no boto3 paginator, so
# `base.pages` loops over `nextToken` by hand.
SPEC = Spec(
    "directconnect",
    "describe_connections",
    "connections",
    "directconnect:DescribeConnections",
)


def dx_tags(item: dict[str, Any]) -> dict[str, str]:
    """Tags of a Direct Connect response as `tags[].key/value` (spelled
    differently from EC2)."""
    return tags_of(item, "tags", "key", "value")


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft | None:
    if gone("direct_connect_connection", item.get("connectionState")):
        # AWS says this resource no longer exists, so do not make a node
        # (see `base.GONE_STATES`).
        return None
    tags = dx_tags(item)
    owner, extra = ctx.attribute(item, "ownerAccount")
    native = item["connectionId"]
    node = Node(
        id=node_id("direct_connect_connection", owner, ctx.region, native),
        type="direct_connect_connection",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        name=tags.get("Name") or (item.get("connectionName") or None),
        attributes={
            "state": item.get("connectionState"),
            "location": item.get("location"),
            "bandwidth": item.get("bandwidth"),
            "vlan": item.get("vlan"),
            "lag_id": item.get("lagId"),
            "partner_name": item.get("partnerName"),
            "provider_name": item.get("providerName"),
            # Two connections on the same `aws_device` share a single device,
            # which is the basis for judging resilience (section 5.4-3).
            "aws_device": item.get("awsDeviceV2"),
            "aws_logical_device_id": item.get("awsLogicalDeviceId"),
            "has_logical_redundancy": item.get("hasLogicalRedundancy"),
            "jumbo_frame_capable": item.get("jumboFrameCapable"),
            "macsec_capable": item.get("macSecCapable"),
            "encryption_mode": item.get("encryptionMode"),
            **extra,
        },
        tags=tags,
    )
    return draft(
        node=node,
        ctx=ctx,
        parents=(ctx.region_node(owner),),
        parent_types=("region",),
    )


SERVICE = Service(spec=SPEC, build=build)
