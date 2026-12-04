"""Collect VPC endpoints and optional endpoint service ownership.

Link interface endpoints to subnets and use route links for gateway
endpoints. Classify Bedrock only for listed service names owned by
amazon.
Omit classification attributes if ownership or service identity is
unknown.

Both kinds come from one API: Interface (ENIs live in subnets) and Gateway
(attaches to route tables). `endpoint_connection` edges are made only for
endpoints with subnets; the line for a gateway endpoint is the `route` edge
made by the route table. Drawing both kinds with the same line would make a
gateway endpoint look as if it sits inside a subnet.

Endpoint service owner account (2.8.0, user decision 2026-10-20 P2-1): for
endpoints that use a customer or partner service (`...vpce-svc-...`), the
question is which account NLB or GWLB the endpoint finally reaches.
Consumer side `DescribeVpcEndpointServices` does not name the LB but does
name the owner account (`Owner`), stored as `service_owner` (follow-up call
in `enrich`, once per service name). If the provider account was collected,
pass 3 links through to that LB (`nettopo/endpoint_providers.py`, provider
side configuration). AWS services (`com.amazonaws.<region>.<service>`) are
not queried: the name already says the owner is `amazon`. Three outcomes
(invariant 4): read = `service_owner`; service no longer exists
(`InvalidServiceName`) = no key (a fact, no reason); denied = no key plus
the endpoint is `partial`.

Bedrock endpoints (2.9.0, ADR 0013 "Bedrock"): the attribute
`aws_service: "bedrock"` is set only when the interface endpoint service
name exactly equals a name in the fixed list
(`com.amazonaws.<that region>.<suffix>`, see `BEDROCK_SUFFIXES`) and the
`Owner` from `DescribeVpcEndpointServices` is `amazon`. Never match on a
substring (contains `bedrock`): customer or partner PrivateLink names
(`com.amazonaws.vpce.<region>.vpce-svc-...`) and new names not in the list
stay ordinary endpoints; we do not call something Bedrock without knowing.
The owner is asked by the same follow-up call as P2-1 (Bedrock names were
added to its targets, `service_owner`). If that call is denied, only that
endpoint is partially unread and has no `aws_service`: that means "could
not confirm", not "not Bedrock".
"""

from __future__ import annotations

import re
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
    alive,
    classify,
    draft,
    gone,
    pages,
    tags_of,
)
from .base import sorted_strs as _sorted

SPEC = Spec("ec2", "describe_vpc_endpoints", "VpcEndpoints", "ec2:DescribeVpcEndpoints")
# Classify only after checking the listed service name and amazon owner.
# Fixed list (ADR 0013 "Bedrock endpoint service names"), added only when
# two sources name the same set:
#   1. AWS docs (Bedrock user guide "Interface endpoints", the PrivateLink
#      supported services list, the AgentCore developer guide)
#   2. a real account `DescribeVpcEndpointServices` (2026-10-20, read only
#      profile, 14 names in us-east-1, all Owner = amazon)
# When a new name appears, update this table and the ADR together. Until
# then it shows as an ordinary endpoint (nothing is invented).
BEDROCK_SUFFIXES = frozenset(
    {
        "bedrock",
        "bedrock-fips",
        "bedrock-runtime",
        "bedrock-runtime-fips",
        "bedrock-agent",
        "bedrock-agent-runtime",
        "bedrock-agentcore",
        "bedrock-agentcore-control",
        "bedrock-agentcore.gateway",
        "bedrock-data-automation",
        "bedrock-data-automation-fips",
        "bedrock-data-automation-runtime",
        "bedrock-data-automation-runtime-fips",
        "bedrock-mantle",
    }
)
_AWS_NAME = re.compile(r"^com\.amazonaws\.([a-z]{2}(?:-[a-z]+)+-\d+)\.(.+)$")
_OWNER = "_ServiceOwner"


def bedrock_region(name: Any) -> str | None:
    # The region if the service name is a Bedrock name from the fixed list,
    # else None. Exact match only (no substring match).
    m = _AWS_NAME.match(str(name or ""))
    return m.group(1) if m and m.group(2) in BEDROCK_SUFFIXES else None


SERVICE_API = "ec2:DescribeVpcEndpointServices"
# Name shape of customer or partner endpoint services
# (`com.amazonaws.vpce.<region>.vpce-svc-...`). Only these get the owner
# query.
_CUSTOMER_SERVICE = ".vpce-svc-"


ENI_API = "ec2:DescribeNetworkInterfaces"
_ENIS = "_Enis"
_CHUNK = 100


def enrich(client: Any, items: list[Fetched]) -> list[Fetched]:
    """Query endpoint ENIs and required service ownership details.

    client: boto3 client for this service
    items: Fetched items from the listing API

    Service owner (`_enrich_owners`) plus per-subnet IP and ENI of interface
    endpoints (`_enrich_enis`).
    """
    return _enrich_enis(client, _enrich_owners(client, items))


def _eni_ids(item: dict[str, Any]) -> list[str]:
    return sorted({str(e) for e in item.get("NetworkInterfaceIds") or [] if e})


def _enrich_enis(client: Any, items: list[Fetched]) -> list[Fetched]:
    # IPv4 address and network interface id of the console "Subnets" tab
    # (user decision 2026-10-24). `DescribeVpcEndpoints` gives only ENI ids,
    # so read subnet, AZ and private IP of those ENIs with the already used
    # `ec2:DescribeNetworkInterfaces` (no new permission). On denial the
    # endpoint gets the reason (invariant 4: "could not read", not "no IP").
    want = sorted({e for it in items for e in _eni_ids(it.payload)})
    if not want:
        return items
    got: list[dict[str, Any]] = []
    try:
        for i in range(0, len(want), _CHUNK):
            got.extend(
                pages(
                    client,
                    "describe_network_interfaces",
                    "NetworkInterfaces",
                    Filters=[
                        {"Name": "network-interface-id", "Values": want[i : i + _CHUNK]}
                    ],
                )
            )
    except (ClientError, BotoCoreError) as exc:
        reason = classify(exc, ENI_API)[1]
        return [
            Fetched(it.payload, it.reasons + (reason,)) if _eni_ids(it.payload) else it
            for it in items
        ]
    by = {
        str(e.get("NetworkInterfaceId")): e for e in got if e.get("NetworkInterfaceId")
    }
    out: list[Fetched] = []
    for it in items:
        ids = _eni_ids(it.payload)
        if not ids:
            out.append(it)
            continue
        out.append(
            Fetched({**it.payload, _ENIS: [by[e] for e in ids if e in by]}, it.reasons)
        )
    return out


def _subnet_rows(item: dict[str, Any]) -> list[str]:
    # One console "Subnets" table row = "subnet id TAB AZ TAB IPv4 address
    # TAB network interface id", sorted by subnet. If the ENIs could not be
    # read (node partial), the caller `build` does not create the key at
    # all rather than storing an empty list.
    rows = []
    for e in item.get(_ENIS) or []:
        rows.append(
            "\t".join(
                (
                    str(e.get("SubnetId") or ""),
                    str(e.get("AvailabilityZone") or ""),
                    str(e.get("PrivateIpAddress") or ""),
                    str(e.get("NetworkInterfaceId") or ""),
                )
            )
        )
    return sorted(rows)


def _enrich_owners(client: Any, items: list[Fetched]) -> list[Fetched]:
    # Ask the owner account (`Owner`) once per customer or partner endpoint
    # service. Consumer side, read only (`Describe*`).
    # Call per name: if one name is a service that no longer exists, AWS
    # rejects the whole call with `InvalidServiceName`, and every other name
    # would become unknown too. A vanished service is a fact, so no reason
    # is attached; any other denial puts a reason on the endpoints that use
    # that service.
    # 2.9.0: also ask for fixed Bedrock names (interface, this client region)
    # to double check "owner = amazon" (ADR 0013).
    here = getattr(getattr(client, "meta", None), "region_name", None)
    names = sorted(
        {
            str(it.payload.get("ServiceName"))
            for it in items
            if _CUSTOMER_SERVICE in str(it.payload.get("ServiceName") or "")
            or (
                it.payload.get("VpcEndpointType") == "Interface"
                and (r := bedrock_region(it.payload.get("ServiceName")))
                and (here is None or r == here)
            )
        }
    )
    owners: dict[str, str] = {}
    failed: dict[str, Any] = {}
    for name in names:
        try:
            got = client.describe_vpc_endpoint_services(ServiceNames=[name])
        except ClientError as exc:
            if (exc.response.get("Error") or {}).get("Code") == "InvalidServiceName":
                continue
            failed[name] = classify(exc, SERVICE_API)[1]
            continue
        except BotoCoreError as exc:
            failed[name] = classify(exc, SERVICE_API)[1]
            continue
        for detail in got.get("ServiceDetails") or []:
            if detail.get("ServiceName") == name and detail.get("Owner"):
                owners[name] = str(detail["Owner"])
    out: list[Fetched] = []
    for it in items:
        name = str(it.payload.get("ServiceName") or "")
        if name in owners:
            out.append(Fetched({**it.payload, _OWNER: owners[name]}, it.reasons))
        elif name in failed:
            out.append(Fetched(it.payload, it.reasons + (failed[name],)))
        else:
            out.append(it)
    return out


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft | None:
    if gone("vpc_endpoint", item.get("State")):
        # AWS says this resource no longer exists: no node (`base.GONE_STATES`).
        return None
    tags = tags_of(item)
    owner, extra = ctx.attribute(item)
    native = item["VpcEndpointId"]
    nid = node_id("vpc_endpoint", owner, ctx.region, native)
    state = str(item.get("State") or "")
    subnets = _sorted(item.get("SubnetIds") or [])
    edges = [
        EdgeDraft(
            "endpoint_connection",
            nid,
            subnet,
            "subnet",
            False,
            {"state": state},
            live=alive(state),
        )
        for subnet in subnets
    ]
    node = Node(
        id=nid,
        type="vpc_endpoint",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        name=tags.get("Name"),
        attributes={
            "state": state,
            "endpoint_type": item.get("VpcEndpointType"),
            "service_name": item.get("ServiceName"),
            "private_dns_enabled": bool(item.get("PrivateDnsEnabled", False)),
            "subnet_ids": subnets,
            # Gateway endpoints attach to route tables, not subnets. The
            # line comes from the route edge.
            "route_table_ids": _sorted(item.get("RouteTableIds") or []),
            # Console "Security groups" tab (interface endpoints):
            # "id TAB name", sorted by id
            "security_groups": sorted(
                f"{g.get('GroupId')}\t{g.get('GroupName') or ''}"
                for g in item.get("Groups") or []
                if g.get("GroupId")
            ),
            "network_interface_ids": _eni_ids(item),
            "ip_address_type": item.get("IpAddressType"),
            **({"subnet_addresses": _subnet_rows(item)} if _ENIS in item else {}),
            # 2.8.0 (P2-1): owner account of the endpoint service (customer
            # or partner services only; no key if unread or vanished)
            **({"service_owner": item[_OWNER]} if _OWNER in item else {}),
            **_bedrock(item, ctx),
            **extra,
        },
        tags=tags,
    )
    return draft(
        node=node,
        ctx=ctx,
        parents=(
            node_id("vpc", owner, ctx.region, str(item.get("VpcId"))),
            ctx.region_node(owner),
        ),
        parent_types=("vpc", "region"),
        edges=edges,
    )


def _bedrock(item: dict[str, Any], ctx: Ctx) -> dict[str, Any]:
    # Exact Bedrock name + this region + owner read as `amazon` ->
    # `aws_service`. If the owner could not be read (no key), add nothing.
    if (
        item.get(_OWNER) == "amazon"
        and bedrock_region(item.get("ServiceName")) == ctx.region
    ):
        return {"aws_service": "bedrock"}
    return {}


SERVICE = Service(spec=SPEC, build=build, enrich=enrich)
