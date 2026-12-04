"""Collect EKS network configuration through listing and description
APIs (two step call: list, then describe).

EKS differs from the first twelve types, EC2, and ASG in two ways:

1. The listing returns name strings. `list_clusters` returns a list of
   cluster names, not dicts (`{"clusters": ["app-eks", ...]}`). So
   `Fetched.payload` before enrich is a string, unlike the dict payload
   of other collectors. `describe_cluster` fills in the details.
2. The detail is a single object. `describe_cluster` returns one
   `{"cluster": {...}}`, not a list, so `pages()` (which assumes a list
   under the response key) cannot read it. enrich calls it directly.

Exclude cluster state. `status`, `health.issues`, and node group health
change from moment to moment, so putting them in `topology.json` would
break invariant 2 (same reason as load balancer target health, ADR 0006
observation contract). Only configuration that decides the access path
is stored: endpointPublicAccess, endpointPrivateAccess,
publicAccessCidrs (required by Topology_2.md section 5), plus version,
subnet_ids, and security_group_ids.

Exclude node groups. Topology_2.md section 5 decided to merge node
groups into the ASG group of section 4 (that merge is the job of the
renderer adapter), and the node group scope itself is still undecided.
So only cluster nodes are built, and the follow-up calls
`ListNodegroups` and `DescribeNodegroup` are not made.

No edges are built. The location of the cluster is expressed only by
the parent (VPC, then region) and the `subnet_ids` attribute, same as
ASG. Use subnet_ids for multi-subnet placement: the cluster spans
several subnets, so a single subnet parent is not invented.
"""

from __future__ import annotations

from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from ..model import Node, node_id
from .base import Ctx, Fetched, NodeDraft, Service, Spec, classify, draft
from .base import sorted_strs as _sorted

SPEC = Spec("eks", "list_clusters", "clusters", "eks:ListClusters")

_DESCRIBE_API = "eks:DescribeCluster"


def enrich(client: Any, items: list[Fetched]) -> list[Fetched]:
    """Describe each cluster to enrich its network configuration.

    A denial is recorded only as a reason on that cluster. The listing
    (`list_clusters`) succeeded, so the cluster certainly exists. Keep a
    partial node with the known cluster name if description fails:
    dropping the item would claim there is no cluster, which is false
    (invariant 4). With a payload that holds only the name, `build`
    places a partial node under the region and `collect` attaches the
    reason.

    client: boto3 client for this service
    items: Fetched items from the listing API
    """
    out: list[Fetched] = []
    for item in items:
        # This payload is a string (the cluster name), because list_clusters
        # returns names, not dicts.
        name = item.payload
        try:
            cluster = client.describe_cluster(name=name)["cluster"]
        except (ClientError, BotoCoreError) as exc:
            out.append(
                Fetched(
                    payload={"name": name},
                    reasons=item.reasons + (classify(exc, _DESCRIBE_API)[1],),
                )
            )
            continue
        out.append(Fetched(payload=cluster, reasons=item.reasons))
    return out


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft:
    owner = ctx.account_id
    native = item["name"]
    nid = node_id("eks_cluster", owner, ctx.region, native)

    # resourcesVpcConfig exists only when describe succeeded. If it failed
    # (payload with only the name), do not create configuration keys.
    # Filling in `[]` or None would make "none" look the same as "not read"
    # (same rule as load balancer listeners).
    vpc_config = item.get("resourcesVpcConfig")
    attributes: dict[str, Any] = {}
    parents: list[str] = []
    parent_types: list[str] = []
    if vpc_config is not None:
        attributes = {
            "version": item.get("version"),
            "endpoint_public_access": vpc_config.get("endpointPublicAccess"),
            "endpoint_private_access": vpc_config.get("endpointPrivateAccess"),
            "public_access_cidrs": _sorted(vpc_config.get("publicAccessCidrs") or []),
            "subnet_ids": _sorted(vpc_config.get("subnetIds") or []),
            "security_group_ids": _sorted(vpc_config.get("securityGroupIds") or []),
            "cluster_security_group_id": vpc_config.get("clusterSecurityGroupId"),
        }
        vpc_id = vpc_config.get("vpcId")
        if vpc_id:
            parents.append(node_id("vpc", owner, ctx.region, str(vpc_id)))
            parent_types.append("vpc")
    parents.append(ctx.region_node(owner))
    parent_types.append("region")

    node = Node(
        id=nid,
        type="eks_cluster",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        arn=item.get("arn"),
        name=native,
        attributes=attributes,
    )
    return draft(
        node=node,
        ctx=ctx,
        parents=tuple(parents),
        parent_types=tuple(parent_types),
    )


def state(item: dict[str, Any]) -> str | None:
    """State probe, used only by the state layer (`Service.state`). Returns
    `None` when `DescribeCluster` was denied (name only)."""
    value = item.get("status")
    return str(value) if value else None


SERVICE = Service(spec=SPEC, build=build, enrich=enrich, state=state)
