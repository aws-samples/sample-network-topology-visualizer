"""Collect Auto Scaling group configuration and subnet lists.

Use the region as the group parent and record placements in subnet_ids.
Store current instance IDs in NodeDraft.asg_members to resolve
membership.

The file is named after the collected kind (auto_scaling_group), not the
boto3 service, because services/__init__.py keys the registry by kind and
file name. The boto3 service name and IAM prefix are both autoscaling and
live in SPEC below.

An ASG does not live in one subnet. VPCZoneIdentifier spans several
subnets and AZs, and the DescribeAutoScalingGroups response carries no
VpcId (only subnet IDs). So the parent is the region and the spanned
subnets stay in subnet_ids. Picking one subnet as the parent would invent
a location that does not exist (the adapter rule: never fabricate a
placement). The renderer resolves VPC and group placement from subnet_ids,
since the subnet nodes are already in the snapshot.

Health and the current instance list are not configuration.
Instances[].HealthStatus, LifecycleState and the live instance count change
all the time, so they are not stored (invariant 2; they belong to the
observation contract). Only the scaling configuration (min/max/desired),
spanned subnets and AZs are stored. desired changes slowly and is kept as a
configured target, like the state field of other collectors.

No edges are emitted. An ASG to EC2 edge would duplicate the real placement
(the parent chain). LB to ASG is a line the canvas folds (schema 2.8.0,
canvas-principles section 17.27, ASG row). The engine line stays LB to
instance (load_balancer_target): structure and observation must emit the
same line id for line health to attach, and the observation side does not
call ASG (observe.OBSERVED_RESOURCE_TYPES). This file only supplies the two
folding inputs: (1) TargetGroupARNs from the same response as the sorted
configuration attribute target_group_arns, and (2) the current instance IDs
in the private draft field NodeDraft.asg_members. Pass 3 then sets
auto_scaling_group_id on those instance nodes (nettopo/lb_targets.py
memberships).

The ASG node does not carry the instance list: every scale event would mark
the ASG node as changed. The instance-side attribute appears and disappears
with the instance itself, so it creates no new change. Because no
TargetGroupARNs edge exists, the old concern that such an edge hides the
"attached to the ASG but not registered as a target" state does not arise:
no registration means no line, and the LB target group field in the info
panel says "0 registered" in text.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from ..model import Node, node_id
from .base import Ctx, NodeDraft, Service, Spec, draft
from .base import sorted_strs as _sorted

SPEC = Spec(
    "autoscaling",
    "describe_auto_scaling_groups",
    "AutoScalingGroups",
    "autoscaling:DescribeAutoScalingGroups",
)


def _id_segment(native: str) -> str:
    """Percent-encode the group name for use in Node.id.

    Encode slashes, spaces, pipes, and percent signs. Store the
    original,
    unencoded group name in Node.native_id.

    AWS does not constrain this name. The botocore model allows spaces,
    pipes and slashes, and a slash may appear anywhere (/app, app/, a//b).
    (network-firewall names are ^[a-zA-Z0-9-]+$ and do not have this
    problem.) The node_id pattern in schema/topology.schema.json is
    ^[a-z0-9_]+/[^/|\\s]+(/[^/|\\s]+)*$, and there is no runtime schema
    validation, so a contract-violating output would be written silently.
    Measured 2026-09-28: a name with a space and a name with a pipe each
    produced one schema error.

    - Whitespace and pipes are percent-encoded. A raw pipe would also break
      the unique parse of edge_id (<type>|<node_id>|<node_id>, see
      collect.py _edge_id()).
    - Slashes are encoded too (safe="", review decision 2026-09-28). The
      problem is not extra segments but empty ones: /app, app/ and a//b
      would yield a node_id with an empty segment. That (a) violates the
      schema node_id pattern, and (b) silently drops out of history:
      split_node_id() raises ValueError, history.target_cells() returns
      None, and the change of that ASG is only counted as an unknown cell
      and is missing from the change list. Common names like team/app-asg
      passed even before encoding, but the id is kept to one shape even for
      edge-case names.
      The parts[3:] rejoin in split_node_id() (multi-segment support) is
      still there. It exists not for ASG but for a future native_id in the
      LB ARN form (app/<name>/<id>), as
      test_model.py::test_a_native_id_containing_a_slash_survives_the_round_trip
      records.
    - The encoding must be injective. Replacing with an underscore would
      map "a b" and "a_b" to the same id and merge two different ASGs into
      one node. quote also encodes the percent sign itself, so there are no
      collisions. urllib.parse.unquote reverses it, but that is rarely
      needed because native_id and name hold the original.

    The same rule is noted in services/load_balancer.py: native_id cannot
    be an ARN because node_id uses the slash as its separator.
    """
    return quote(native, safe="")


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft:
    # The ASG API is account-local and returns no OwnerId, so the queried
    # account is the owner.
    owner = ctx.account_id
    native = item["AutoScalingGroupName"]
    # VPCZoneIdentifier is a comma-joined string of subnet IDs. _sorted drops
    # falsy values, so the empty string of an ASG without subnets falls out.
    subnet_ids = _sorted((item.get("VPCZoneIdentifier") or "").split(","))
    node = Node(
        id=node_id("auto_scaling_group", owner, ctx.region, _id_segment(native)),
        type="auto_scaling_group",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        arn=item.get("AutoScalingGroupARN"),
        name=native,
        attributes={
            "min_size": item.get("MinSize"),
            "max_size": item.get("MaxSize"),
            "desired_capacity": item.get("DesiredCapacity"),
            "availability_zones": _sorted(item.get("AvailabilityZones") or []),
            "subnet_ids": subnet_ids,
            # Schema 2.8.0: LB target groups this group registers instances in
            # (configuration, sorted). Input for folding LB to instance lines
            # into an ASG line on the canvas.
            "target_group_arns": _sorted(item.get("TargetGroupARNs") or []),
        },
    )
    return draft(
        node=node,
        ctx=ctx,
        parents=(ctx.region_node(owner),),
        parent_types=("region",),
        # Current instances. Not stored on the ASG node because they change
        # all the time. Pass 3 sets auto_scaling_group_id on the instance nodes.
        asg_members=frozenset(
            str(i["InstanceId"])
            for i in item.get("Instances") or []
            if i.get("InstanceId")
        ),
    )


SERVICE = Service(spec=SPEC, build=build)
