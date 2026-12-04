"""Collect Lambda configuration and VPC subnet membership (contract seam
2, schema 2.8.0, user decision 2026-10-20).

Up to schema 2.7.0 Lambda functions were derived nodes only. They were
built from name, account, and region when a load balancer target group
named a function ARN (`nettopo/lb_targets.py`). Without knowing whether
the function was attached to a VPC, they sat in the regional resource
row (canvas section 17.27). This collector reads `VpcConfig` from
`lambda:ListFunctions` to learn the subnets the function spans, so the
screen can place it in those subnet cells (same `spans` rule as ECS
services, section 17.12). Load balancer target resolution uses the same
Node.id (`lambda_function/<account>/<region>/<function name>`), so when a
collected node exists no derived node is built. If this type is removed
from the collection scope or denied, it falls back to a derived node as
before.

ENI owner: the ENIs of VPC functions (`InterfaceType` = `lambda`,
description `AWS Lambda VPC ENI-<function name>-...`) are shared by all
functions with the same subnet and security group combination
(Hyperplane). So link shared Hyperplane ENIs to functions only when the
owner is unique: exactly one collected function with matching subnets
and security groups (`lb_targets._eni_owner`). With two or more, do not
pick one (`ambiguous`).

Store configuration only. `LastModified` (wall clock), `CodeSha256`,
`Version`, and `State` (usually absent from ListFunctions) change with
every deployment, so they are not stored (invariant 2). Runtime is a
setting a person chose, so it is stored.
"""

from __future__ import annotations

from typing import Any

from ..model import Node, node_id
from .base import Ctx, NodeDraft, Service, Spec, draft
from .base import sorted_strs as _sorted

SPEC = Spec("lambda", "list_functions", "Functions", "lambda:ListFunctions")


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft:
    # The Lambda API is account local, so the queried account is the owner
    # (same as ASG and CloudFront).
    owner = ctx.account_id
    name = str(item["FunctionName"])
    vpc_cfg = item.get("VpcConfig") or {}
    vpc_id = str(vpc_cfg.get("VpcId") or "")
    parents: list[str] = []
    parent_types: list[str] = []
    if vpc_id:
        parents.append(node_id("vpc", owner, ctx.region, vpc_id))
        parent_types.append("vpc")
    parents.append(ctx.region_node(owner))
    parent_types.append("region")
    node = Node(
        id=node_id("lambda_function", owner, ctx.region, name),
        type="lambda_function",
        account_id=owner,
        region=ctx.region,
        native_id=name,
        arn=item.get("FunctionArn"),
        name=name,
        attributes={
            "function_name": name,
            "runtime": item.get("Runtime"),
            # A function not attached to a VPC gives `[]` (read and empty, so it
            # sits in the regional resource row). An attached function gives
            # its subnets, sorted.
            "subnet_ids": _sorted(vpc_cfg.get("SubnetIds") or []),
            "security_group_ids": _sorted(vpc_cfg.get("SecurityGroupIds") or []),
        },
    )
    return draft(
        node=node,
        ctx=ctx,
        parents=tuple(parents),
        parent_types=tuple(parent_types),
    )


SERVICE = Service(spec=SPEC, build=build)
