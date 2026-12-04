"""Collect Cloud WAN core networks and attachments in us-west-2.

Resolve VPC targets using the account and region in attachment ARNs.
Place nodes in the owner account when in scope. Record attachments that
cannot be resolved to VPCs in other_attachments.

Schema 2.11.0, ADR 0002 section 13-2; the fifth global resource. It follows
the convention set by Global Accelerator (`global_accelerator.py` module
docstring): region slot of the id = `GLOBAL`, `region` = null, parent =
account node.

The API exists only in us-west-2. Network Manager (the Cloud WAN API) is a
global service whose home region is US West (Oregon) (AWS docs: "Network
Manager is hosted in us-west-2"; botocore sends to
`networkmanager.us-west-2.amazonaws.com` whatever region the client is
built for, confirmed 2026-10-21 with botocore 1.43 in this repo). So
`Spec.region = "us-west-2"` pins the client to that region (same door as
Global Accelerator, `collect._fetch`), and IAM in stack B is a separate
statement (`ReadCloudWan`, `aws:RequestedRegion` = us-west-2).

Edge `core_network_attachment` (core network to VPC, undirected): VPC
attachments from `ListAttachments(CoreNetworkId=...)` (`AttachmentType` =
VPC, `ResourceArn` = `arn:aws:ec2:<region>:<account>:vpc/<vpc-id>`). The ARN
names the account and region, so the VPC node id is built from it
(`EdgeDraft.by_id`). Several attachments of the same VPC make one line
(`attachment_ids`, `segments`, `edge_locations`). Unlinkable attachments are
never invented: `unresolved_attachments` = "<ref> <reason> [region]" for a
VPC in an account or region outside the collection scope
(`not_in_scope <region>`) or a VPC not in this snapshot (`not_collected`,
pass 3). Attachment kinds not yet drawn as lines (Connect, Site-to-Site
VPN, TGW route table, DX gateway) go to `other_attachments` as
"<id> <kind> <edge location>" with the kind in lower case. Dead attachments
(`DELETING`, `REJECTED`, `FAILED`) make no line (`base.DEAD_STATES`, ADR
0002 section 3).

`CoreNetworkArn` route targets are rewritten by `route_table.py` to this
node native id (`core-network-...`) so pass 3 can link them.

If the owner account is in the collection scope, only the owner account
response becomes a node. `ListCoreNetworks` also returns the core network
in accounts that received it via RAM, but their `ListAttachments` sees only
their own attachments. If the "first view seen wins" rule
(`collect._resolve`) kept a receiving account view, the attachments of
other accounts that the owner sees would vanish. If the owner is out of
scope, what the querying account saw is attributed to that account
(`owner_account_id`, ADR 0002 section 2).

Only configuration is stored. The `State` of the core network and its
attachments (`UPDATING` on every policy change, moment to moment) is not on
the node; only the attachment line has `state`, as with TGW attachment
lines. The dev account has no Cloud WAN, so this was measured only against
the fake world (`engine/tests/rel_world.py`).
"""

from __future__ import annotations

from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from ..model import GLOBAL, Node, node_id
from .base import (
    Ctx,
    EdgeDraft,
    Fetched,
    NodeDraft,
    Service,
    Spec,
    alive,
    classify,
    draft,
    pages,
    tags_of,
)
from .base import sorted_strs as _sorted

API_REGION = "us-west-2"
SPEC = Spec(
    "networkmanager",
    "list_core_networks",
    "CoreNetworks",
    "networkmanager:ListCoreNetworks",
    region=API_REGION,
)
ATTACHMENTS_API = "networkmanager:ListAttachments"
_ATT = "_Attachments"
WHY_ATTR = "unresolved_attachments"


def enrich(client: Any, items: list[Fetched]) -> list[Fetched]:
    """Query core network attachments to resolve VPCs and other
    attachments.

    client: boto3 client for this service
    items: Fetched items from the listing API
    """
    out: list[Fetched] = []
    for it in items:
        try:
            got = pages(
                client,
                "list_attachments",
                "Attachments",
                CoreNetworkId=str(it.payload["CoreNetworkId"]),
            )
        except (ClientError, BotoCoreError) as exc:
            # The attachment list could not be read. Keep the node, partially
            # unread (no key, no lines, invariant 4).
            out.append(
                Fetched(it.payload, it.reasons + (classify(exc, ATTACHMENTS_API)[1],))
            )
            continue
        out.append(Fetched({**it.payload, _ATT: got}, it.reasons))
    return out


def _vpc_ref(arn: str) -> tuple[str, str, str] | None:
    # VPC ARN -> (region, account, vpc id), or None if the shape does not match.
    parts = str(arn).split(":", 5)
    if len(parts) != 6 or parts[0] != "arn" or parts[2] != "ec2":
        return None
    kind, _, vid = parts[5].partition("/")
    if kind != "vpc" or not vid:
        return None
    return parts[3], parts[4], vid


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft | None:
    raw_owner = str(item.get("OwnerAccountId") or "")
    if raw_owner and raw_owner != ctx.account_id and raw_owner in ctx.scope_accounts:
        # The owner account is in scope: its response sees every attachment (header
        # note). Drop this view (the coverage item count stays the listed one)
        return None
    owner, extra = ctx.attribute(item, "OwnerAccountId")
    native = str(item["CoreNetworkId"])
    nid = node_id("core_network", owner, GLOBAL, native)
    tags = tags_of(item)
    attributes: dict[str, Any] = {
        "global_network_id": item.get("GlobalNetworkId"),
        "description": item.get("Description") or None,
        **extra,
    }
    edges: list[EdgeDraft] = []
    atts = item.get(_ATT)
    if atts is not None:
        per: dict[str, dict[str, Any]] = {}
        why: set[str] = set()
        others: set[str] = set()
        locations: set[str] = set()
        live_n = 0
        for a in sorted(atts, key=lambda x: str(x.get("AttachmentId"))):
            state = str(a.get("State") or "").lower()
            if not alive(state):
                continue  # a dead attachment is not a relation (ADR 0002 section 3)
            live_n += 1
            kind = str(a.get("AttachmentType") or "")
            loc = str(a.get("EdgeLocation") or "")
            if loc:
                locations.add(loc)
            aid = str(a.get("AttachmentId") or "?")
            ref = _vpc_ref(str(a.get("ResourceArn") or "")) if kind == "VPC" else None
            if ref is None:
                # Attachment kinds not yet drawn as lines (Connect, VPN, TGW
                # route table, DX gateway). The info panel lists them.
                others.add(f"{aid} {kind.lower() or 'unknown'} {loc or '?'}".rstrip())
                continue
            region, account, vid = ref
            if account not in ctx.scope_accounts or region not in ctx.scope_regions:
                why.add(f"{vid} not_in_scope {region}")
                continue
            target = node_id("vpc", account, region, vid)
            slot = per.setdefault(
                target,
                {
                    "ids": set(),
                    "segments": set(),
                    "locations": set(),
                    "states": set(),
                    "ref": vid,
                },
            )
            slot["ids"].add(aid)
            if a.get("SegmentName"):
                slot["segments"].add(str(a["SegmentName"]))
            if loc:
                slot["locations"].add(loc)
            slot["states"].add(state)
        for target, v in sorted(per.items()):
            edges.append(
                EdgeDraft(
                    "core_network_attachment",
                    nid,
                    target,
                    None,
                    False,  # core network to VPC, undirected (like TGW attachments)
                    {
                        "attachment_ids": sorted(v["ids"]),
                        "segments": sorted(v["segments"]),
                        "edge_locations": sorted(v["locations"]),
                        "state": ",".join(sorted(v["states"])),
                    },
                    by_id=True,
                    ref=v["ref"],
                    why_attr=WHY_ATTR,
                )
            )
        # Live attachment count (any kind, any scope): the info panel headline number
        attributes["attachment_count"] = live_n
        attributes["edge_locations"] = _sorted(locations)
        attributes["other_attachments"] = sorted(others)
        if why:
            attributes[WHY_ATTR] = sorted(why)
    node = Node(
        id=nid,
        type="core_network",
        account_id=owner,
        region=None,
        native_id=native,
        arn=item.get("CoreNetworkArn"),
        name=tags.get("Name") or native,
        attributes={k: v for k, v in attributes.items() if v is not None},
        tags=tags,
    )
    return draft(
        node=node,
        ctx=ctx,
        parents=(node_id("account", owner),),
        parent_types=("account",),
        edges=edges,
    )


SERVICE = Service(spec=SPEC, build=build, enrich=enrich)
