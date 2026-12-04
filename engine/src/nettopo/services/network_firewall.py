"""Collect Network Firewall configuration through listing and detail
APIs.

Include SyncStates endpoint IDs in topology to resolve route targets.
Store per-AZ attachment readiness in observations.

The firewall has the same listing -> detail shape as EKS: `list_firewalls`
gives only names and ARNs, and `describe_firewall` fills in the
configuration. `describe_firewall` returns a single object
(`{"Firewall": {...}, "FirewallStatus": {...}}`), not a list, so `pages()`
(which assumes a list under the response key) cannot read it; enrich calls
it directly. Unlike EKS, the listing gives name/ARN dicts, not name strings.

Status is not stored. `FirewallStatus.Status` and
`SyncStates[az].Attachment.Status` (READY/PROVISIONING) change moment to
moment; putting them into `topology.json` would break invariant 2 (same
reason as EKS `status` and LB target health, ADR 0006 observation
contract).

`firewall_endpoint_ids` sits inside `FirewallStatus.SyncStates` but is
structure, not status. Network Firewall is inserted into the path as a
`vpce-*` route table target, and its `Attachment.EndpointId` is the key for
joining route tables. Only the per-AZ `Status` is status, so that is dropped
and only EndpointId is kept. `SyncStates` is a map keyed by AZ, not an array
(checked against botocore), so iterate with `.values()`.

No edges are made. The firewall location is expressed only by its parent
(VPC -> region) and the `subnet_ids` attribute. It spans several subnets,
so no single subnet parent is invented (same as EKS and ASG). A route table
to firewall endpoint edge will come once a shared `vpce-*` namespace is
settled.
"""

from __future__ import annotations

from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from ..model import Node, node_id
from .base import Ctx, Fetched, NodeDraft, Service, Spec, classify, draft
from .base import sorted_strs as _sorted

SPEC = Spec(
    "network-firewall",
    "list_firewalls",
    "Firewalls",
    "network-firewall:ListFirewalls",
)

_DESCRIBE_API = "network-firewall:DescribeFirewall"


# Store per-AZ SyncStates endpoint IDs separately from readiness.
def enrich(client: Any, items: list[Fetched]) -> list[Fetched]:
    """Describe each firewall to enrich configuration and per-AZ
    attachments.

    client: boto3 client for this service
    items: Fetched items from the listing API

    A denial only becomes a reason on that firewall. The listing succeeded,
    so the firewall is known to exist: the item is kept even if describe is
    denied (dropping it would say "no firewall", which is false, invariant
    4). The payload with only name and ARN becomes a partial node under the
    region in `build`, and `collect` attaches the reason.

    On success, `Firewall` (configuration) and `SyncStates` (source of the
    EndpointId) go into the payload. The detail is passed through as is;
    the decision to drop status is made in one place, `build`.
    """
    out: list[Fetched] = []
    for item in items:
        # list_firewalls always gives name and ARN together. If either is
        # missing that is a contract violation, so let it raise.
        arn = item.payload["FirewallArn"]
        name = item.payload["FirewallName"]
        try:
            resp = client.describe_firewall(FirewallArn=arn)
        except (ClientError, BotoCoreError) as exc:
            out.append(
                Fetched(
                    payload={"FirewallName": name, "FirewallArn": arn},
                    reasons=item.reasons + (classify(exc, _DESCRIBE_API)[1],),
                )
            )
            continue
        status = resp.get("FirewallStatus") or {}
        out.append(
            Fetched(
                payload={
                    "FirewallName": name,
                    "FirewallArn": arn,
                    "Firewall": resp.get("Firewall") or {},
                    "SyncStates": status.get("SyncStates"),
                    # Read only by the status probe (`state`). `build` never
                    # looks at this key (no status in the structure).
                    "_status": status.get("Status"),
                },
                reasons=item.reasons,
            )
        )
    return out


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft:
    owner = ctx.account_id
    native = item["FirewallName"]
    nid = node_id("network_firewall", owner, ctx.region, native)

    # `Firewall` exists only if describe succeeded. If it failed (payload
    # with only name and ARN), the configuration keys are not created.
    # Filling `[]` or None would make "none" and "could not read" look the
    # same (same rule as LB listeners).
    firewall = item.get("Firewall")
    attributes: dict[str, Any] = {}
    parents: list[str] = []
    parent_types: list[str] = []
    if firewall is not None:
        attributes = {
            "firewall_policy_arn": firewall.get("FirewallPolicyArn"),
            "subnet_ids": _sorted(
                m.get("SubnetId") for m in firewall.get("SubnetMappings") or []
            ),
            # EndpointId lives in FirewallStatus.SyncStates (a map keyed by
            # AZ) but is structure, not status: the join key that lets a
            # vpce-* route table target point at this firewall. Status is
            # not stored.
            "firewall_endpoint_ids": _sorted(
                att.get("EndpointId")
                for sync in (item.get("SyncStates") or {}).values()
                if (att := sync.get("Attachment"))
            ),
            "delete_protection": firewall.get("DeleteProtection"),
        }
        vpc_id = firewall.get("VpcId")
        if vpc_id:
            parents.append(node_id("vpc", owner, ctx.region, str(vpc_id)))
            parent_types.append("vpc")
    parents.append(ctx.region_node(owner))
    parent_types.append("region")

    node = Node(
        id=nid,
        type="network_firewall",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        arn=item.get("FirewallArn"),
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
    # Status probe, status layer only (`Service.state`). None if
    # `DescribeFirewall` was denied.
    value = item.get("_status")
    return str(value) if value else None


SERVICE = Service(spec=SPEC, build=build, enrich=enrich, state=state)
