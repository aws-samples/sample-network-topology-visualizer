"""Collect Site-to-Site VPN customer gateway configuration (contract seam
2, secondary Site-to-Site VPN, schema 2.6.0).

A CGW is an AWS resource that represents an on premises device. The
device itself is not visible through the API, and "a CGW resource does
not configure or create the device" (`docs/resource-catalog.md` section
4.1). So the parent is the region (unrelated to any VPC), and the VPN
connection side emits the `attachment` edge to this node
(`services/vpn_connection.py`).

IP addresses and BGP ASNs are configuration values. Do not query the
connection state of on-premises devices. `IpAddress` is the public IP
of the customer on premises site. Real account output is never
committed anyway, but when promoting to a fixture it must be scrubbed
(security rule). `DescribeCustomerGateways` has no paginator (section
4.5-11).
"""

from __future__ import annotations

from typing import Any

from ..model import Node, node_id
from .base import Ctx, NodeDraft, Service, Spec, draft, gone, tags_of

SPEC = Spec(
    "ec2",
    "describe_customer_gateways",
    "CustomerGateways",
    "ec2:DescribeCustomerGateways",
)


def _asn(item: dict[str, Any]) -> int | None:
    # `BgpAsn` is a string and holds values only up to 2,147,483,647.
    # Four byte ASNs beyond that range appear only in `BgpAsnExtended`.
    for key in ("BgpAsnExtended", "BgpAsn"):
        raw = item.get(key)
        if raw not in (None, ""):
            try:
                return int(raw)
            except (TypeError, ValueError):
                return None
    return None


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft | None:
    if gone("customer_gateway", item.get("State")):
        # AWS says this resource no longer exists, so do not make a node
        # (see `base.GONE_STATES`).
        return None
    tags = tags_of(item)
    owner, extra = ctx.attribute(item)
    native = item["CustomerGatewayId"]
    node = Node(
        id=node_id("customer_gateway", owner, ctx.region, native),
        type="customer_gateway",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        name=tags.get("Name") or (item.get("DeviceName") or None),
        attributes={
            "state": item.get("State"),
            "type": item.get("Type"),
            "ip_address": item.get("IpAddress"),
            "bgp_asn": _asn(item),
            "device_name": item.get("DeviceName"),
            # A CGW that authenticates with a certificate may have no fixed IP.
            # Store only that fact, not the certificate ARN.
            "uses_certificate": bool(item.get("CertificateArn")),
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
