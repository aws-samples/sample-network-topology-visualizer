"""Calculate utilization from resource metrics, counts, and quotas.

This is a separate axis from flow evaluation (`metrics.py`, ADR 0008). Flow evaluation answers
"is it flowing, is it blocked" from one 15-minute window and sets a status. Utilization never
changes a status; it is written only to the observation document's top-level `utilization`
(ADR 0011 D7).

Three kinds (D3):

- **rate** - fold CloudWatch values into six windows (15 minutes, 1 hour, 24 hours, 1 week,
  1 month, 3 months). The badge is the **busiest step** in the window (D2); the average is the
  second figure. The step comes from the CloudWatch retention resolution (60 seconds up to
  1 week, 300 for 1 month, 3600 for 3 months).
- **events** - rejection and drop counts. These are facts, not percentages (D1): only a sum per
  window.
- **count** - count limits. No window, only the current value. Counted from the topology
  document (SG, NACL, routes, VPC, TGW, DXGW) and this state snapshot (free subnet IPs); no
  CloudWatch calls.

Note: **the window ends at the observation time** (D6, invariant 2; `collect.utc_now()` is the
only wall-clock exception).
Note: **the amount of work is fixed before reading** (D8-D11, observation 1.19.0, plan
   `docs/plans/utilization-budget-plan.md` §3 and §6). `plan_cycle` sets this cycle's level,
   long-cell slice, and quota turns from only the topology document, the previous observation
   document, the observation time, and install values (timeout, memory). It never looks at the
   clock: the same input gives the same plan and the same bytes.
   - The short group (15 minutes, 1 hour, 24 hours) runs every cycle. Long cells (measurement x
     1 week, 1 month, 3 months) are **always split** (D9): over a round of R cycles,
     ceil(long cells / R) per cycle, oldest first (equal ages ordered by the sha256 of the cell
     name); the rest are carried over from the previous document (up to 24 hours).
   - Over budget, step down in a fixed order (D10): 1 week at a 5-minute step, then a longer
     round, then lower-priority measurements marked "over budget" first.
   - Service quotas are read once a day per key (account, region, code), at the key's daily slot
     (sha256); a failed read retries after 1 hour (D11).
Note: unread is not 0 (D1, invariant 4). An unread measure carries `unread` and no value. Cells
   not computed yet (`pending`) and cells skipped on purpose because of scale (`over_budget`)
   carry no value either (observation 1.19.0, ADR 0006 O14). Do not report unread measurements
   as zero.
"""

from __future__ import annotations

import hashlib
import math
import operator
import re
from bisect import bisect_left
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import islice
from typing import Any

from .deadline import DEADLINE_REASON, Deadline, DeadlineReached, PhaseTimer
from .metrics import METRIC_API, _endpoint_values, _lb_dimension, _lb_kind, _stamp
from .model import Node, Reason, Snapshot, split_node_id
from .services.base import alive, classify

QUOTA_API = "servicequotas:GetServiceQuota"
DEFAULT_QUOTA_API = "servicequotas:GetAWSDefaultServiceQuota"

# (window minutes, step seconds): ADR 0011 D2, schema `utilization_window`. The
# step follows the CloudWatch retention resolution (1-minute data for 15 days,
# 5-minute for 63 days, 1-hour for 455 days).
WINDOWS: tuple[tuple[int, int], ...] = (
    (15, 60),
    (60, 60),
    (1440, 60),
    (10080, 60),
    (43200, 300),
    (129600, 3600),
)
SHORT_MINUTES = frozenset({15, 60, 1440})
LONG_MINUTES = frozenset({10080, 43200, 129600})
# Windows of the short group and of the long cells, in a fixed order (never build output by
# iterating a set; plan §12, checked across separate processes)
SHORT_ORDER: tuple[int, ...] = tuple(m for m, _s in WINDOWS if m in SHORT_MINUTES)
LONG_ORDER: tuple[int, ...] = tuple(m for m, _s in WINDOWS if m in LONG_MINUTES)
WEEK_MINUTES = 10080
WEEK_STEP = dict(WINDOWS)[WEEK_MINUTES]

# Upper bounds of one `GetMetricData` response (AWS): points and queries. Past
# the point limit a `NextToken` comes back; it is still followed to the end
# (see `_read_batch`).
MAX_POINTS_PER_CALL = 100_800
MAX_QUERIES_PER_CALL = 500

BITS_PER_BYTE = 8
GBPS = 1_000_000_000

# Shape of the value. Which statistic it is decides how "the busiest step" and
# "the average" are computed.
#   sum   - total per step (bytes, packets): rate = sum x factor / step seconds;
#           average = window sum x factor / covered seconds
#   level - already a rate (DX `VirtualInterfaceBps*` = average bit/s, RDS
#           throughput = average B/s): max = max of the values; average = mean
#           of the points (time average over the covered span)
#   (peak - max within a step: NAT and NLB `PeakBytesPerSecond` and ALB
#    `CapacityUtilization` were removed in the 2026-10-26 usage revision. They
#    cannot be summed, so they cannot say "how much was used". NAT and NLB
#    moved to byte sum metrics, ADR 0011 revision.)
VALUE_SUM = "sum"
VALUE_LEVEL = "level"

# Reporting condition (same meaning as `reporting=` in metrics.py). always = a
# point every step (an empty step means the resource did not exist yet);
# nonzero = a point only when there is a value (an empty step means 0). The
# covered time (D2 "young line") depends on this.
# #128, invariant 4: even for nonzero, a window with no point at all is not 0.
#   There may truly have been no traffic, but a new resource or a metric that is
#   not published (an ALB with no registered targets, for example) gives the
#   same empty response. Such a window is written as `no_points: true` with no
#   value. If there is at least one point, empty steps in between stay 0 (the
#   whole window is the divisor).
# 2026-10-26 usage (user decision 4): usage measures (bytes, requests, calls =
#   `RateSpec.empty_zero`) drop that exception: an empty window is 0. The AWS
#   doc sentence "sent only when there is a value" itself means "absent = 0"
#   (ALB `ProcessedBytes`, Lambda `Invocations`, API GW `Count`), and when the
#   screen asks "how much was used", "no value" is not an answer. The cost
#   remains that new resources and unpublished metrics cannot be told apart
#   (ADR 0011 revision). Event counts (rejections, drops, port allocation
#   errors) keep `no_points` as in #128.
REPORT_ALWAYS = "always"
REPORT_NONZERO = "nonzero"

# Service quotas (D3, D5): (service code, quota code, documented default). The
# codes were read from the console links in the AWS docs; the first run with
# permissions checks them against `QuotaName` in the response (D5, not yet
# measured).
QUOTA_SG_RULES = ("vpc", "L-0EA8095F", 60)
QUOTA_NACL_ENTRIES = ("vpc", "L-2AEEBF1A", 20)
QUOTA_ROUTES = ("vpc", "L-93826ACB", 500)
QUOTA_VPC_IPV4_CIDRS = ("vpc", "L-83CA0A9D", 5)
QUOTA_VPC_SUBNETS = ("vpc", "L-407747CB", 200)
QUOTA_VPC_NACLS = ("vpc", "L-B4A6D682", 200)
QUOTA_VPC_ROUTE_TABLES = ("vpc", "L-589F43AA", 200)
QUOTA_VPC_INTERFACE_ENDPOINTS = ("vpc", "L-29B6F2EB", 50)
QUOTA_VPC_PEERINGS = ("vpc", "L-7E9ECCDB", 50)
QUOTA_TGW_ATTACHMENTS = ("ec2", "L-E0233F82", 5000)
QUOTA_TGW_ROUTE_TABLES = ("ec2", "L-43872EB7", 20)
QUOTA_TGW_PEERINGS = ("ec2", "L-A1B5A36F", 50)

# Limits that cannot be raised (`fixed`) and limits not in Service Quotas
# (`default_quota` with no code). Basis: ADR 0011 D3.
FIXED_PROPAGATED_ROUTES = 100
# "Up to 100 Gbps each direction", per AZ.
FIXED_TGW_VPC_ATTACHMENT_BPS = 100 * GBPS
FIXED_TGW_VPC_ATTACHMENT_PPS = 7_500_000
# Per AZ; "drops any traffic over the limit".
FIXED_NFW_BPS = 100 * GBPS
FIXED_DXGW_VIFS = 30
FIXED_DXGW_VGWS = 20
FIXED_DXGW_TGWS = 6
DEFAULT_TGW_ROUTES = 10_000

# Permissions this tool uses (`docs/required-permissions.md` section 1-5); the
# template test compares against them.
REQUIRED_ACTIONS = (
    "cloudwatch:GetMetricData",
    "servicequotas:GetServiceQuota",
    "servicequotas:GetAWSDefaultServiceQuota",
)

# CloudFront metrics exist only in us-east-1 (docs: "you must use the US East
# (N. Virginia) Region"), with dimension `Region=Global`.
CLOUDFRONT_METRIC_REGION = "us-east-1"
# EC2 basic monitoring has 5-minute points (measured 2026-10-04: even when asked
# at 60 seconds, points are 300 apart). Folding into 1-minute steps would divide
# a 5-minute sum by 60 and report 5 times the rate, so EC2 never uses a step
# finer than 300 (asking at 300 is also correct with detailed monitoring).
EC2_MIN_STEP = 300

_NFW_ENGINES = ("Stateful", "Stateless")
# TGW metrics: "All metrics are always reported" (table in metrics.py).
_ALWAYS_REPORTED_TGW = REPORT_ALWAYS


# ─────────────────────────────────────────────────────────────────────────────
# What to read
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True, order=True)
class Series:
    """Define a CloudWatch metric query for usage calculation.

    account_id: Account where metrics are queried
    region: Region where metrics are queried
    namespace: CloudWatch namespace
    metric: Metric name
    stat: Requested API statistic
    dimensions: Dimension names and values

    (account, region) selects the client; the rest selects the series.
    """

    account_id: str
    region: str
    namespace: str
    metric: str
    stat: str
    dimensions: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class Cell:
    """Group metrics compared within the same direction and Availability
    Zone.

    series: Metrics whose largest value is used at each timestamp
    direction: Traffic direction
    az: Availability Zone

    One cell to divide by (direction x AZ). With several series they are
    merged by taking the maximum at each timestamp (firewall engines, see
    `_nfw`).
    """

    series: tuple[Series, ...]
    direction: str | None = None
    az: str | None = None


@dataclass(frozen=True, slots=True)
class RateSpec:
    """Define usage, rate, and limit calculations for each time window.

    target_id: Target resource's Node.id
    measure: Output measurement name
    kind: Measurement kind (for example, rate or events)
    unit: Measurement unit
    cells: Query metrics grouped by direction and Availability Zone
    value: Rule distinguishing interval totals from direct measurements
    factor: Multiplier for conversion to the output unit
    reporting: Metric reporting behavior
    min_step: Minimum metric aggregation interval in seconds
    limit: Limit used for comparison
    limit_source: Source of the limit
    limit_scope: Scope where the limit applies
    total_unit: Unit of the interval total (omit totals if absent)
    empty_zero: Whether to use zero for empty queries of nonzero-only
        metrics
    includes: Description of traffic or other values included

    `factor` is 8 for bytes -> bits. `total_unit`: usage (user decision
    2026-10-26 "utilization = usage", observation 1.18.0); the window `total`
    is the window sum in this unit, and None means a sum has no meaning.
    `empty_zero`: a "sent only when there is a value" metric with no point in
    the whole window reads as 0 (user decision 2026-10-26 item 4, because "no
    value" looked like "could not confirm"). The #128 "no value" stays only for
    events (rejections, drops) and for rates without this flag. `includes`:
    what is mixed into the value, announced by the screen.
    tunnel_health_checks = VPN tunnel check, ARP and BGP bytes (AWS docs: "can
    report network usage even when the tunnel is down").
    """

    target_id: str
    measure: str
    kind: str
    unit: str
    cells: tuple[Cell, ...]
    value: str
    factor: float
    reporting: str
    min_step: int = 60
    limit: float | None = None
    limit_source: str | None = None
    limit_scope: str | None = None
    total_unit: str | None = None
    empty_zero: bool = False
    includes: str | None = None


@dataclass(frozen=True, slots=True)
class CountSpec:
    """Store current counts and limits for resource count calculations.

    target_id: Target resource's Node.id
    measure: Output measurement name
    used: Known current usage count
    part: Measured part of the resource
    limit: Limit from configuration or specifications
    limit_source: Source of the limit
    quota: (Service name, quota code, fallback limit if unread)
    limit_scope: Scope where the limit applies
    unread: Reason the current value is unknown

    Limit: a fixed value is (limit, limit_source); a service quota is
    quota=(service, code, default); with neither, the limit is "?".
    """

    target_id: str
    measure: str
    used: int | None
    part: str | None = None
    limit: float | None = None
    limit_source: str | None = None
    quota: tuple[str, str, int] | None = None
    limit_scope: str | None = "resource"
    unread: Reason | None = None


def _node(raw: dict[str, Any]) -> Node:
    return Node(
        id=raw["id"],
        type=raw["type"],
        account_id=raw["account_id"],
        region=raw.get("region"),
        native_id=raw.get("native_id"),
        arn=raw.get("arn"),
        name=raw.get("name"),
        parent_id=raw.get("parent_id"),
        attributes=dict(raw.get("attributes") or {}),
    )


def _dims(*pairs: tuple[str, Any]) -> tuple[tuple[str, str], ...] | None:
    """`None` if any dimension value is empty. Querying with an empty value
    returns zero points, which looks the same as "no flow" (section O7-1,
    pitfall 1)."""
    if any(not value for _name, value in pairs):
        return None
    return tuple((name, str(value)) for name, value in pairs)


def _series(
    node: Node,
    namespace: str,
    metric: str,
    stat: str,
    dims: Any,
    *,
    region: str | None = None,
) -> Series:
    return Series(
        node.account_id, region or str(node.region), namespace, metric, stat, dims
    )


_BANDWIDTH = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([MG])bps\s*$", re.IGNORECASE)


def parse_bandwidth(value: Any) -> float | None:
    """Convert a Direct Connect bandwidth string to bits per second.

    Return None if the format is unsupported.

    Input is the DX connection `bandwidth` ("50Mbps", "10Gbps"). An unknown
    shape gives `None`, which means the limit is "?".
    """
    match = _BANDWIDTH.match(str(value or ""))
    if not match:
        return None
    number = float(match.group(1))
    return number * (GBPS if match.group(2).upper() == "G" else 1_000_000)


@dataclass
class _Graph:
    """Index built from a single pass over the topology document."""

    nodes: dict[str, Node]
    children: dict[str, list[Node]]
    by_type: dict[str, list[Node]]
    edges: list[dict[str, Any]]

    @classmethod
    def of(cls, topology: dict[str, Any]) -> _Graph:
        nodes = {raw["id"]: _node(raw) for raw in topology.get("nodes") or []}
        children: dict[str, list[Node]] = {}
        by_type: dict[str, list[Node]] = {}
        for node in sorted(nodes.values(), key=lambda n: n.id):
            if node.parent_id:
                children.setdefault(node.parent_id, []).append(node)
            by_type.setdefault(node.type, []).append(node)
        return cls(nodes, children, by_type, list(topology.get("edges") or []))

    def kids(self, parent: str, node_type: str) -> list[Node]:
        return [n for n in self.children.get(parent, []) if n.type == node_type]

    def of_type(self, node_type: str) -> list[Node]:
        return self.by_type.get(node_type, [])


# ─────────────────────────────────────────────────────────────────────────────
# rate and events: what to read for each node type (ADR 0011 D3)
# ─────────────────────────────────────────────────────────────────────────────


def _two_way(
    node: Node,
    namespace: str,
    stat: str,
    metric_in: str,
    metric_out: str,
    dims: Any,
    *,
    az: str | None = None,
    region: str | None = None,
) -> tuple[Cell, Cell]:
    return (
        Cell(
            (_series(node, namespace, metric_in, stat, dims, region=region),), "in", az
        ),
        Cell(
            (_series(node, namespace, metric_out, stat, dims, region=region),),
            "out",
            az,
        ),
    )


def _one(
    node: Node,
    namespace: str,
    metric: str,
    stat: str,
    dims: Any,
    *,
    region: str | None = None,
) -> tuple[Cell]:
    return (Cell((_series(node, namespace, metric, stat, dims, region=region),)),)


def _bytes(
    node: Node,
    cells: tuple[Cell, ...],
    reporting: str,
    *,
    value: str = VALUE_SUM,
    factor: float = BITS_PER_BYTE,
    min_step: int = 60,
    includes: str | None = None,
) -> RateSpec:
    """Usage = bytes (user decision 2026-10-26). Badge and list = window sum
    (`total`, bytes), busiest step, and average (bit/s).

    No limit (denominator) is set: this is "how much was used", not "how full
    is it" (ADR 0011 D3 revision 2026-10-26). For metrics "sent only when there
    is a value", an empty window is 0 (`empty_zero`, decision 4).
    """
    return RateSpec(
        node.id,
        "bandwidth",
        "rate",
        "bit_per_second",
        cells,
        value,
        factor,
        reporting,
        min_step=min_step,
        total_unit="byte",
        empty_zero=reporting == REPORT_NONZERO,
        includes=includes,
    )


def _calls(node: Node, measure: str, cells: tuple[Cell, ...]) -> RateSpec:
    """Request or call counts (services without bytes: Lambda, API Gateway).
    Window sum = count; busiest step = count per second."""
    return RateSpec(
        node.id,
        measure,
        "rate",
        "count_per_second",
        cells,
        VALUE_SUM,
        1,
        REPORT_NONZERO,
        total_unit="count",
        empty_zero=True,
    )


def _events(node: Node, measure: str, cells: tuple[Cell, ...]) -> RateSpec:
    return RateSpec(
        node.id, measure, "events", "count", cells, VALUE_SUM, 1, REPORT_NONZERO
    )


def _tgw_attachment(node: Node, graph: _Graph) -> list[RateSpec]:
    attrs = node.attributes
    if not alive(attrs.get("state")):
        return []
    base = _dims(
        ("TransitGateway", attrs.get("transit_gateway_id")),
        ("TransitGatewayAttachment", node.native_id),
    )
    if base is None:
        return []
    if attrs.get("resource_type") != "vpc":
        # Peering, DXGW, Connect, VPN: no per-AZ metrics. The bytes of a VPN
        # attachment are the usage of that VPN (decision 5: the tunnel metrics
        # `TunnelData*` never reach 0 because of check bytes; `_vpn` below
        # reads only VGW VPNs).
        return [
            _bytes(
                node,
                _two_way(
                    node, "AWS/TransitGateway", "Sum", "BytesIn", "BytesOut", base
                ),
                _ALWAYS_REPORTED_TGW,
            )
        ]
    # The AZ dimension is the AZ ID (measured). The attachment subnet list is not
    # collected, so every subnet AZ of the VPC is asked. AZs without the
    # attachment have zero points and drop out of the selection (the metric is
    # always reported, so an AZ that has it always gets points).
    vpcs = sorted(
        {
            e["target"]
            for e in graph.edges
            if e.get("type") == "attachment"
            and e.get("source") == node.id
            and str(e.get("target", "")).startswith("vpc/")
        }
    )
    azs = sorted(
        {
            str(s.attributes.get("availability_zone_id"))
            for vpc in vpcs
            for s in graph.kids(vpc, "subnet")
            if s.attributes.get("availability_zone_id")
        }
    )
    if not azs:
        return []
    bytes_cells: list[Cell] = []
    packet_cells: list[Cell] = []
    for az in azs:
        dims = (("AvailabilityZone", az), *base)
        bytes_cells += _two_way(
            node, "AWS/TransitGateway", "Sum", "BytesIn", "BytesOut", dims, az=az
        )
        packet_cells += _two_way(
            node, "AWS/TransitGateway", "Sum", "PacketsIn", "PacketsOut", dims, az=az
        )
    return [
        _bytes(node, tuple(bytes_cells), REPORT_ALWAYS),
        RateSpec(
            node.id,
            "packet_rate",
            "rate",
            "packet_per_second",
            tuple(packet_cells),
            VALUE_SUM,
            1,
            REPORT_ALWAYS,
            total_unit="packet",
        ),
    ]


def _dx_vif(node: Node, graph: _Graph) -> list[RateSpec]:
    attrs = node.attributes
    if not alive(attrs.get("state")):
        return []
    dims = _dims(
        ("ConnectionId", attrs.get("connection_id")),
        ("VirtualInterfaceId", node.native_id),
    )
    if dims is None:
        return []
    # 1-minute points (measured 2026-10-04: 59 points in 60 minutes); Average =
    # mean bit/s for that minute. The docs have no reporting-condition sentence,
    # so only spans with points count as covered (treated as always; empty
    # minutes are not filled with 0). The line bandwidth denominator was removed
    # (2026-10-26).
    return [
        _bytes(
            node,
            _two_way(
                node,
                "AWS/DX",
                "Average",
                "VirtualInterfaceBpsIngress",
                "VirtualInterfaceBpsEgress",
                dims,
            ),
            REPORT_ALWAYS,
            value=VALUE_LEVEL,
            factor=1,
        )
    ]


def _nfw(node: Node, graph: _Graph) -> list[RateSpec]:
    name = node.native_id
    subnets = [
        graph.nodes.get(f"subnet/{node.account_id}/{node.region}/{sid}")
        for sid in node.attributes.get("subnet_ids") or []
    ]
    azs = sorted(
        {
            str(s.attributes.get("availability_zone"))
            for s in subnets
            if s is not None and s.attributes.get("availability_zone")
        }
    )
    if not name or not azs:
        return []
    # The AZ dimension is the AZ name (measured). `Engine` has two values,
    # `Stateless` and `Stateful` (list-metrics 2026-10-04). They are not summed;
    # the larger one at each timestamp is used. The stateless engine receives
    # every packet first and the stateful engine only the ones handed to it, so
    # summing would count the same bytes twice. Whether the two engine values
    # overlap is not measured (both were 0 in the dev account).
    cells = tuple(
        Cell(
            tuple(
                _series(
                    node,
                    "AWS/NetworkFirewall",
                    "ReceivedBytes",
                    "Sum",
                    (
                        ("AvailabilityZone", az),
                        ("Engine", engine),
                        ("FirewallName", name),
                    ),
                )
                for engine in _NFW_ENGINES
            ),
            None,
            az,
        )
        for az in azs
    )
    return [_bytes(node, cells, REPORT_NONZERO)]


def _load_balancer(node: Node, graph: _Graph) -> list[RateSpec]:
    dims = _dims(("LoadBalancer", _lb_dimension(node)))
    if dims is None:
        return []
    kind = _lb_kind(node)
    if kind == "application":
        # `CapacityUtilization` was removed: the five ALBs in the dev account sat
        # between 20 and 40 regardless of traffic (an ALB with 0 requests and
        # one with 671 looked the same, measured 2026-10-26), so it cannot speak
        # for usage (user decision 2026-10-26 "ALB uses ProcessedBytes").
        # `ProcessedBytes` is sent only when "There is a nonzero value" (AWS
        # docs), so an empty window is 0 (decision 4).
        return [
            _bytes(
                node,
                _one(node, "AWS/ApplicationELB", "ProcessedBytes", "Sum", dims),
                REPORT_NONZERO,
            ),
            _events(
                node,
                "rejected_connections",
                _one(
                    node, "AWS/ApplicationELB", "RejectedConnectionCount", "Sum", dims
                ),
            ),
        ]
    if kind == "network":
        # `ProcessedBytes` also sends 0 (measured 2026-10-26: only 127 of 1438
        # points were nonzero). The old `PeakBytesPerSecond` stayed at 30 to
        # 96 B/s even when nearly idle and never reached 0, so it looked
        # "in use".
        return [
            _bytes(
                node,
                _one(node, "AWS/NetworkELB", "ProcessedBytes", "Sum", dims),
                REPORT_ALWAYS,
            ),
            _events(
                node,
                "port_allocation_errors",
                _one(node, "AWS/NetworkELB", "PortAllocationErrorCount", "Sum", dims),
            ),
        ]
    if kind == "gateway":
        # Not measured (no GWLB in the dev account); based on the AWS docs
        # (`AWS/GatewayELB`, `LoadBalancer = gwy/<name>/<hash>`).
        return [
            _bytes(
                node,
                _one(node, "AWS/GatewayELB", "ProcessedBytes", "Sum", dims),
                REPORT_NONZERO,
            )
        ]
    return []


def _nat(node: Node, graph: _Graph) -> list[RateSpec]:
    dims = _dims(("NatGatewayId", node.native_id))
    if dims is None or not alive(node.attributes.get("state")):
        return []
    # in = bytes received from the destination (`BytesInFromDestination`); out =
    # bytes sent to the destination (`BytesOutToDestination`). For both "the most
    # useful statistic is Sum" (AWS docs), and 0 is sent too (measured
    # 1440/1440). The receiving side was 8 times larger (measured 2026-10-26,
    # 238 MB vs 30 MB).
    # Regional NAT uses the `NatGatewayId + AvailabilityZone` dimensions (AWS
    # docs). The docs do not say whether the AZ value is a name or an ID, and
    # there is no regional NAT in the dev account, so it is not measured. Only
    # the zonal dimensions are asked for now; a regional NAT gets no points and
    # shows "utilization ?".
    return [
        _bytes(
            node,
            _two_way(
                node,
                "AWS/NATGateway",
                "Sum",
                "BytesInFromDestination",
                "BytesOutToDestination",
                dims,
            ),
            REPORT_ALWAYS,
        ),
        _events(
            node,
            "port_allocation_errors",
            _one(node, "AWS/NATGateway", "ErrorPortAllocation", "Sum", dims),
        ),
    ]


def _endpoint(node: Node, graph: _Graph) -> list[RateSpec]:
    if str(node.attributes.get("endpoint_type") or "").casefold() != "interface":
        # Gateway endpoints have no metrics (D3 EXCLUDE).
        return []
    values = _endpoint_values(node)
    dims = _dims(
        *zip(
            ("VPC Id", "VPC Endpoint Id", "Endpoint Type", "Service Name"),
            values,
            strict=True,
        )
    )
    if dims is None:
        return []
    return [
        _bytes(
            node,
            _one(node, "AWS/PrivateLinkEndpoints", "BytesProcessed", "Sum", dims),
            REPORT_NONZERO,
        ),
        _events(
            node,
            "packets_dropped",
            _one(node, "AWS/PrivateLinkEndpoints", "PacketsDropped", "Sum", dims),
        ),
    ]


def _ec2(node: Node, graph: _Graph) -> list[RateSpec]:
    dims = _dims(("InstanceId", node.native_id))
    if dims is None or not alive(node.attributes.get("state")):
        return []
    return [
        _bytes(
            node,
            _two_way(node, "AWS/EC2", "Sum", "NetworkIn", "NetworkOut", dims),
            REPORT_ALWAYS,
            min_step=EC2_MIN_STEP,
        )
    ]


def _rds(node: Node, graph: _Graph) -> list[RateSpec]:
    dims = _dims(("DBInstanceIdentifier", node.native_id))
    if dims is None:
        return []
    return [
        _bytes(
            node,
            _two_way(
                node,
                "AWS/RDS",
                "Average",
                "NetworkReceiveThroughput",
                "NetworkTransmitThroughput",
                dims,
            ),
            REPORT_ALWAYS,
            value=VALUE_LEVEL,
        ),
        # Secondary: connection count. Throughput is about 100 kbps even with zero
        # connections (monitoring and replication traffic, measured 2026-10-26),
        # so the connection count is what says "nobody is using it". Max
        # connections in the busiest minute; average = mean of per-minute max.
        RateSpec(
            node.id,
            "connections",
            "rate",
            "count",
            _one(node, "AWS/RDS", "DatabaseConnections", "Maximum", dims),
            VALUE_LEVEL,
            1,
            REPORT_ALWAYS,
        ),
    ]


def _cloudfront(node: Node, graph: _Graph) -> list[RateSpec]:
    dims = _dims(("DistributionId", node.native_id), ("Region", "Global"))
    if dims is None:
        return []
    # in = what viewers uploaded (BytesUploaded); out = what was served
    # (BytesDownloaded).
    return [
        _bytes(
            node,
            _two_way(
                node,
                "AWS/CloudFront",
                "Sum",
                "BytesUploaded",
                "BytesDownloaded",
                dims,
                region=CLOUDFRONT_METRIC_REGION,
            ),
            REPORT_NONZERO,
        )
    ]


def _vpn(node: Node, graph: _Graph) -> list[RateSpec]:
    """Only VPNs attached to a VGW (decision 5). For a VPN attached to a TGW the
    bytes of that TGW attachment (`resource_type = vpn`) are the usage."""
    attrs = node.attributes
    if attrs.get("transit_gateway_id") or not attrs.get("vpn_gateway_id"):
        return []
    if not alive(attrs.get("state")):
        return []
    dims = _dims(("VpnId", node.native_id))
    if dims is None:
        return []
    # "Use the Sum statistic to show the total number of bytes" (AWS docs); 0 is
    # sent too (measured 1440/1440). "These metrics can report network usage
    # even when the tunnel is down ... periodic status checks ... ARP and BGP":
    # check bytes are mixed in, so `includes` lets the screen say so (a nonzero
    # value does not necessarily mean "in use").
    return [
        _bytes(
            node,
            _two_way(node, "AWS/VPN", "Sum", "TunnelDataIn", "TunnelDataOut", dims),
            REPORT_ALWAYS,
            includes="tunnel_health_checks",
        )
    ]


def _lambda(node: Node, graph: _Graph) -> list[RateSpec]:
    dims = _dims(("FunctionName", node.native_id))
    if dims is None:
        return []
    # "equals the number of requests billed" (AWS docs); sent only when there
    # are calls (measured: 7 points in 24 hours), so an empty window means zero
    # calls (decision 4).
    return [
        _calls(
            node, "invocations", _one(node, "AWS/Lambda", "Invocations", "Sum", dims)
        )
    ]


def _api_gateway(node: Node, graph: _Graph) -> list[RateSpec]:
    protocol = str(node.attributes.get("protocol") or "").upper()
    if protocol == "REST":
        # REST has a series keyed by `ApiName` alone (list-metrics 2026-10-26).
        # "The SampleCount statistic represents this metric" (AWS docs); it gave
        # the same value as Sum (measured 282 = 282).
        dims = _dims(("ApiName", node.name))
        if dims is None:
            return []
        return [
            _calls(node, "requests", _one(node, "AWS/ApiGateway", "Count", "Sum", dims))
        ]
    if protocol == "HTTP":
        # HTTP API has a series keyed by `ApiId` alone (list-metrics 2026-10-26,
        # separate from the series with Stage). Bytes = `DataProcessed`.
        dims = _dims(("ApiId", node.native_id))
        if dims is None:
            return []
        return [
            _bytes(
                node,
                _one(node, "AWS/ApiGateway", "DataProcessed", "Sum", dims),
                REPORT_NONZERO,
            ),
            _calls(
                node, "requests", _one(node, "AWS/ApiGateway", "Count", "Sum", dims)
            ),
        ]
    # WebSocket uses different metrics (ConnectCount, MessageCount); out of
    # scope for now.
    return []


def _elasticache(node: Node, graph: _Graph) -> list[RateSpec]:
    """Node-based clusters only (serverless is not collected). Not measured
    (no node-based cluster in the dev account); based on the AWS docs (host
    metrics = `CacheClusterId` + `CacheNodeId`, node IDs numbered from `0001`).
    """
    count = _int(node.attributes.get("num_cache_nodes"))
    if not node.native_id or not count:
        return []
    cells: list[Cell] = []
    for index in range(1, count + 1):
        dims = (("CacheClusterId", node.native_id), ("CacheNodeId", f"{index:04d}"))
        cells += _two_way(
            node, "AWS/ElastiCache", "Sum", "NetworkBytesIn", "NetworkBytesOut", dims
        )
    return [_bytes(node, tuple(cells), REPORT_ALWAYS)]


# Global Accelerator metrics can be queried only in us-west-2 (AWS docs,
# measured 2026-10-26 with list-metrics). Dimension = `Accelerator` (the UUID at
# the end of the ARN).
GLOBAL_ACCELERATOR_METRIC_REGION = "us-west-2"


def _global_accelerator(node: Node, graph: _Graph) -> list[RateSpec]:
    dims = _dims(("Accelerator", node.native_id))
    if dims is None:
        return []
    return [
        _bytes(
            node,
            _two_way(
                node,
                "AWS/GlobalAccelerator",
                "Sum",
                "ProcessedBytesIn",
                "ProcessedBytesOut",
                dims,
                region=GLOBAL_ACCELERATOR_METRIC_REGION,
            ),
            REPORT_NONZERO,
        )
    ]


_RATE_BUILDERS: dict[str, Callable[[Node, _Graph], list[RateSpec]]] = {
    "transit_gateway_attachment": _tgw_attachment,
    "direct_connect_virtual_interface": _dx_vif,
    "network_firewall": _nfw,
    "load_balancer": _load_balancer,
    "nat_gateway": _nat,
    "vpc_endpoint": _endpoint,
    "ec2_instance": _ec2,
    "rds_db_instance": _rds,
    "cloudfront": _cloudfront,
    "vpn_connection": _vpn,
    "lambda_function": _lambda,
    "api_gateway": _api_gateway,
    "elasticache_cluster": _elasticache,
    "global_accelerator": _global_accelerator,
}


def plan_rates(topology: dict[str, Any]) -> list[RateSpec]:
    graph = _Graph.of(topology)
    specs: list[RateSpec] = []
    for node in sorted(graph.nodes.values(), key=lambda n: n.id):
        build = _RATE_BUILDERS.get(node.type)
        if build is not None:
            specs.extend(build(node, graph))
    return specs


# ─────────────────────────────────────────────────────────────────────────────
# count: topology document + state snapshot (free subnet IPs)
# ─────────────────────────────────────────────────────────────────────────────


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _largest(cells: dict[str, int | None]) -> tuple[str, int] | None:
    """Return the entry with the largest value as (name, value).

    Return None for an empty list or if any entry's value is None.

    Ties go to the entry whose name sorts first. One unknown entry makes the
    result `None` because the unknown entry may be the fullest.
    """
    if not cells or any(v is None for v in cells.values()):
        return None
    part = min(cells, key=lambda k: (-int(cells[k] or 0), k))
    return part, int(cells[part] or 0)


def _security_group(node: Node) -> list[CountSpec]:
    a = node.attributes
    cells = {
        f"{d}_{f}": _int(a.get(f"{d}_{f}_rule_count"))
        for d in ("ingress", "egress")
        for f in ("ipv4", "ipv6")
    }
    found = _largest(cells)
    if found is None:
        # The collector has not written the per-limit counts yet (before the
        # structure collector update); no badge.
        return []
    part, used = found
    # A prefix list rule counts as many entries as the list maximum (docs), and
    # that number is not collected, so the limit is "?" (D3).
    prefix = (_int(a.get("ingress_prefix_list_rule_count")) or 0) + (
        _int(a.get("egress_prefix_list_rule_count")) or 0
    )
    if prefix:
        return [CountSpec(node.id, "security_group_rules", used, part)]
    return [
        CountSpec(node.id, "security_group_rules", used, part, quota=QUOTA_SG_RULES)
    ]


def _network_acl(node: Node) -> list[CountSpec]:
    a = node.attributes
    found = _largest(
        {
            "ingress": _int(a.get("ingress_entry_count")),
            "egress": _int(a.get("egress_entry_count")),
        }
    )
    if found is None:
        return []
    return [
        CountSpec(
            node.id, "network_acl_entries", found[1], found[0], quota=QUOTA_NACL_ENTRIES
        )
    ]


def _route_table(node: Node) -> list[CountSpec]:
    a = node.attributes
    out: list[CountSpec] = []
    for measure, key in (
        ("routes_ipv4", "ipv4_route_count"),
        ("routes_ipv6", "ipv6_route_count"),
    ):
        used = _int(a.get(key))
        if used is not None:
            out.append(CountSpec(node.id, measure, used, quota=QUOTA_ROUTES))
    propagated = _int(a.get("propagated_route_count"))
    if propagated is not None:
        out.append(
            CountSpec(
                node.id,
                "routes_propagated",
                propagated,
                limit=FIXED_PROPAGATED_ROUTES,
                limit_source="fixed",
            )
        )
    return out


def _vpc(node: Node, graph: _Graph) -> list[CountSpec]:
    cidrs = node.attributes.get("cidr_blocks")
    endpoints = [
        e
        for e in graph.kids(node.id, "vpc_endpoint")
        if str(e.attributes.get("endpoint_type") or "").casefold()
        in ("interface", "gatewayloadbalancer")
        and alive(e.attributes.get("state"))
    ]
    peerings = {
        e["source"]
        for e in graph.edges
        if e.get("type") == "peering"
        and e.get("target") == node.id
        and str((e.get("attributes") or {}).get("state") or "") == "active"
    }
    out = [
        CountSpec(
            node.id,
            "vpc_subnets",
            len(graph.kids(node.id, "subnet")),
            quota=QUOTA_VPC_SUBNETS,
        ),
        CountSpec(
            node.id,
            "vpc_network_acls",
            len(graph.kids(node.id, "network_acl")),
            quota=QUOTA_VPC_NACLS,
        ),
        CountSpec(
            node.id,
            "vpc_route_tables",
            len(graph.kids(node.id, "route_table")),
            quota=QUOTA_VPC_ROUTE_TABLES,
        ),
        CountSpec(
            node.id,
            "vpc_interface_endpoints",
            len(endpoints),
            quota=QUOTA_VPC_INTERFACE_ENDPOINTS,
        ),
        CountSpec(
            node.id, "vpc_active_peerings", len(peerings), quota=QUOTA_VPC_PEERINGS
        ),
    ]
    if isinstance(cidrs, list):
        out.append(
            CountSpec(node.id, "vpc_ipv4_cidrs", len(cidrs), quota=QUOTA_VPC_IPV4_CIDRS)
        )
    # IPv6 CIDRs are not collected (`vpc.py` writes only IPv4 associations), so no
    # measure is built for them.
    return out


def _tgw(node: Node, graph: _Graph) -> list[CountSpec]:
    mine = [
        a
        for a in graph.of_type("transit_gateway_attachment")
        if a.attributes.get("transit_gateway_id") == node.native_id
        and a.region == node.region
        and alive(a.attributes.get("state"))
    ]
    tables = [
        t
        for t in graph.of_type("transit_gateway_route_table")
        if t.attributes.get("transit_gateway_id") == node.native_id
        and t.region == node.region
    ]
    peering = [
        a
        for a in mine
        if str(a.attributes.get("resource_type") or "") in ("peering", "tgw-peering")
    ]
    # Routes are carried on `route` edges (per target attachment), not on the
    # table node; only blackholes are a node attribute. With ECMP the same
    # destination appears on several edges, so each table counts a set of
    # destinations. A table without the `blackhole_destinations` key is one
    # whose route search failed, so no total is invented.
    destinations: dict[str, set[str]] = {
        t.id: set(t.attributes["blackhole_destinations"])
        for t in tables
        if isinstance(t.attributes.get("blackhole_destinations"), list)
    }
    for e in graph.edges:
        if e.get("type") == "route" and e.get("source") in destinations:
            destinations[e["source"]].update(
                (e.get("attributes") or {}).get("destinations") or []
            )
    out = [
        CountSpec(node.id, "tgw_attachments", len(mine), quota=QUOTA_TGW_ATTACHMENTS),
        CountSpec(
            node.id, "tgw_route_tables", len(tables), quota=QUOTA_TGW_ROUTE_TABLES
        ),
        CountSpec(
            node.id, "tgw_peering_attachments", len(peering), quota=QUOTA_TGW_PEERINGS
        ),
    ]
    if len(destinations) == len(tables):
        # Not in Service Quotas (only through SA or TAM), so the documented
        # default, `default_quota`, no code (D3).
        out.append(
            CountSpec(
                node.id,
                "tgw_routes",
                sum(len(d) for d in destinations.values()),
                limit=DEFAULT_TGW_ROUTES,
                limit_source="default_quota",
            )
        )
    return out


def _dxgw(node: Node, graph: _Graph) -> list[CountSpec]:
    vifs = [
        v
        for v in graph.of_type("direct_connect_virtual_interface")
        if v.attributes.get("direct_connect_gateway_id") == node.native_id
        and alive(v.attributes.get("state"))
    ]
    out = [
        CountSpec(
            node.id,
            "dxgw_virtual_interfaces",
            len(vifs),
            limit=FIXED_DXGW_VIFS,
            limit_source="fixed",
        )
    ]
    for measure, key, limit in (
        (
            "dxgw_virtual_private_gateways",
            "associated_virtual_private_gateway_ids",
            FIXED_DXGW_VGWS,
        ),
        ("dxgw_transit_gateways", "associated_transit_gateway_ids", FIXED_DXGW_TGWS),
    ):
        ids = node.attributes.get(key)
        # If the follow-up call failed the key is absent (unread), so no measure
        # is built.
        if isinstance(ids, list):
            out.append(
                CountSpec(node.id, measure, len(ids), limit=limit, limit_source="fixed")
            )
    return out


def _subnet_limit(cidr: Any) -> int | None:
    """`/p` -> 2^(32-p) - 5 (AWS reserves 5 addresses per subnet). An unknown
    shape gives `None`."""
    try:
        prefix = int(str(cidr).split("/", 1)[1])
    except (IndexError, ValueError):
        return None
    usable = 2 ** (32 - prefix) - 5 if 0 <= prefix <= 32 else 0
    return usable if usable > 0 else None


def _subnets(graph: _Graph, snapshot: Snapshot | None) -> list[CountSpec]:
    if snapshot is None:
        return []
    state = {n.id: n for n in snapshot.nodes if n.type == "subnet"}
    failed = {
        (c.account_id, c.region): c.reason
        for c in snapshot.coverage
        if c.resource_type == "subnet" and c.status not in ("ok", "skipped")
    }
    out: list[CountSpec] = []
    for node in graph.of_type("subnet"):
        limit = _subnet_limit(node.attributes.get("cidr_block"))
        if limit is None:
            continue
        here = state.get(node.id)
        free = (
            _int(here.attributes.get("available_ip_address_count"))
            if here is not None
            else None
        )
        if free is None:
            reason = failed.get((node.account_id, node.region))
            if reason is None:
                # The subnet is gone this time (deleted); the observation has
                # nothing to say about it.
                continue
            out.append(
                CountSpec(
                    node.id,
                    "ip_addresses",
                    None,
                    limit=limit,
                    limit_source="arithmetic",
                    unread=reason,
                )
            )
            continue
        out.append(
            CountSpec(
                node.id,
                "ip_addresses",
                max(limit - free, 0),
                limit=limit,
                limit_source="arithmetic",
            )
        )
    return out


def plan_counts(topology: dict[str, Any], snapshot: Snapshot | None) -> list[CountSpec]:
    graph = _Graph.of(topology)
    out: list[CountSpec] = []
    for node in sorted(graph.nodes.values(), key=lambda n: n.id):
        if node.type == "security_group":
            out += _security_group(node)
        elif node.type == "network_acl":
            out += _network_acl(node)
        elif node.type == "route_table":
            out += _route_table(node)
        elif node.type == "vpc":
            out += _vpc(node, graph)
        elif node.type == "transit_gateway":
            out += _tgw(node, graph)
        elif node.type == "direct_connect_gateway":
            out += _dxgw(node, graph)
    return out + _subnets(graph, snapshot)


# ─────────────────────────────────────────────────────────────────────────────
# Reading CloudWatch
# ─────────────────────────────────────────────────────────────────────────────

# A point's time is an integer count of epoch **microseconds** (UTC; plan §6.1 "epoch integers").
#   Note: microseconds, not seconds, because that is datetime's resolution, so comparison,
#   sorting, merging equal times, covered time, and the earliest time give **the same values** as
#   the old datetime arithmetic (even for fractional-second times; output bytes unchanged, E10).
#   Rounding to seconds would merge two fractional-second points into one (real CloudWatch only
#   sends whole-second step starts).
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MICROSECOND = timedelta(microseconds=1)
_TZINFO = operator.attrgetter("tzinfo")


@dataclass(frozen=True, slots=True)
class _Points:
    """Points of one series (or one cell).

    Times (epoch µs) ascending with no duplicates; each value sits at the same index as its time.
    """

    times: list[int]
    values: list[float]


_NO_POINTS = _Points([], [])


def _us(moment: datetime) -> int:
    return (moment - _EPOCH) // _MICROSECOND


def _moment(us: int) -> datetime:
    return _EPOCH + timedelta(microseconds=us)


def _parse_at(at: str) -> datetime:
    return datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone(timezone.utc)


def _fmt(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stop(end: datetime, step: int) -> datetime:
    """Floor time to a step-second boundary for a completed-window query
    end.

    The window ends at the observation time floored to the step. The step in
    progress is only partly filled; including it would make the last step read
    low and make the covered time of always-reported metrics shorter than the
    window.
    """
    raw = int(end.timestamp())
    return datetime.fromtimestamp(raw - raw % step, tz=timezone.utc)


def _start(end: datetime, minutes: int, step: int) -> datetime:
    """Window start = end - window. The end is aligned to the step, so the start
    is too: the window holds exactly `window / step` full steps."""
    return _stop(end, step) - timedelta(minutes=minutes)


@dataclass(frozen=True, slots=True, order=True)
class _Read:
    """The range read in one go. The three short windows all come out of one
    24-hour read (D6)."""

    minutes: int
    step: int


def _reads_for(
    minutes: int, min_step: int, week_step: int = WEEK_STEP
) -> tuple[_Read, int]:
    """Map a window to (the read that holds it, the window's step).

    `week_step` is this level's 1-week step (300 from D10 b onward). 1 month, 3 months, and the
    short group are unchanged: they are already at the retention resolution.
    """
    base = week_step if minutes == WEEK_MINUTES else dict(WINDOWS)[minutes]
    step = max(base, min_step)
    if minutes in SHORT_MINUTES:
        return _Read(1440, step), step
    return _Read(minutes, step), step


def _pts(read: _Read) -> int:
    """Points **requested** for one series and one read (window / step).

    Counted from the request, not the response (D8: deterministic, an upper bound).
    """
    return read.minutes * 60 // read.step


def _cap(read: _Read) -> int:
    """Series per `GetMetricData` call: min(500, floor(100,800 / points)) (two AWS limits)."""
    return max(1, min(MAX_QUERIES_PER_CALL, MAX_POINTS_PER_CALL // max(1, _pts(read))))


@dataclass
class _Fetched:
    """Points received but not folded yet (`_execute` drops them after folding), and unread
    series.
    """

    points: dict[tuple[Series, _Read], _Points] = field(default_factory=dict)
    failed: dict[tuple[Series, _Read], Reason] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _batches(series: list[Series], read: _Read) -> Iterable[list[Series]]:
    per = _cap(read)
    for i in range(0, len(series), per):
        yield series[i : i + per]


PHASE_SHORT = "short"
PHASE_QUOTA = "quota"
PHASE_LONG = "long"

# (target_id, measure): the name of one measurement (measure names never repeat within a node;
# `_plan` checks this)
MeasureKey = tuple[str, str]
# (account, region, service code, quota code, documented default): one service quota key
# (D11, the unit of calls)
QuotaKey = tuple[str, str, str, str, int]


@dataclass(frozen=True, slots=True)
class WorkUnit:
    """One step of the execution order (plan §4, §6.1).

    Note: the execution order is short group, then service quotas, then the long-cell slice; the
    same plan always gives the same order.

    A metric unit (`short`, `long`) is one `GetMetricData` call (later pages continue the same
    call): one place, one read, and its series.
    `done`: measurements whose series for that read are complete with this batch; they are
    folded as soon as it arrives.
    `release`: series no later measurement uses after folding; they are dropped (bounds the
    points held; plan §6.1, E10).
    A quota unit (`quota`) is one key: at most 2 calls (without an account value, ask once more
    for the AWS default).
    """

    phase: str
    account_id: str
    region: str
    read: _Read | None = None
    series: tuple[Series, ...] = ()
    done: tuple[MeasureKey, ...] = ()
    release: tuple[Series, ...] = ()
    quota: QuotaKey | None = None


def _pack(
    specs: dict[MeasureKey, RateSpec],
    needs: dict[MeasureKey, set[_Read]],
    phase: str,
) -> tuple[WorkUnit, ...]:
    """Chain series in **measurement order** (target_id, measure, cell order) and cut them into
    batches of `cap` per place and read (plan §6.1 `_batches`).

    Note: the cutting rule is the old `_fetch` rule: ceil(distinct series / cap) calls per place
    and read (the same call count; places in sorted order, reads in `_Read` order). Only the
    **order** of series inside a batch changes (the old order was the natural `Series` order,
    which scattered the series of one measurement split by direction or AZ among other
    measurements). A series' points are the same whichever batch it lands in, so output bytes are
    unchanged (E10).
    A measurement's series are contiguous, so they are folded and dropped as they arrive; a
    measurement that spans two batches is folded once the second batch arrives.
    If two measurements use the same series (0 cases in the current topology; the old code
    fetched it once through a set), it is fetched **once**, in the batch of the first measurement
    that uses it, and held until the later measurement is folded (E10b). The short group and the
    long-cell slice are packed separately (`phase`; the execution order is short group, quotas,
    long cells).
    """
    order = sorted(needs)
    lists: dict[tuple[str, str], dict[_Read, list[Series]]] = {}
    seen: set[tuple[Series, _Read]] = set()
    for m in order:
        for read in sorted(needs[m]):
            for cell in specs[m].cells:
                for s in cell.series:
                    if (s, read) not in seen:
                        seen.add((s, read))
                        lists.setdefault((s.account_id, s.region), {}).setdefault(
                            read, []
                        ).append(s)
    batches: list[tuple[tuple[str, str], _Read, tuple[Series, ...]]] = []
    for place, reads in sorted(lists.items()):
        for read, series in sorted(reads.items()):
            for batch in _batches(series, read):
                batches.append((place, read, tuple(batch)))
    fetched_at = {
        (s, read): k for k, (_place, read, batch) in enumerate(batches) for s in batch
    }
    # The batch that completes one measurement and one read is the latest batch among its series
    done: dict[int, list[MeasureKey]] = {}
    release_at: dict[tuple[Series, _Read], int] = {}
    for m in order:
        for read in sorted(needs[m]):
            mine = [(s, read) for cell in specs[m].cells for s in cell.series]
            if not mine:
                continue
            k = max(fetched_at[key] for key in mine)
            done.setdefault(k, []).append(m)
            for key in mine:
                release_at[key] = max(release_at.get(key, k), k)
    release: dict[int, list[Series]] = {}
    for (s, _read), k in release_at.items():
        release.setdefault(k, []).append(s)
    return tuple(
        WorkUnit(
            phase,
            place[0],
            place[1],
            read,
            batch,
            tuple(done.get(k, ())),
            tuple(sorted(release.get(k, ()))),
        )
        for k, (place, read, batch) in enumerate(batches)
    )


@dataclass
class _Executed:
    """Execution result: (measurement, read) -> window -> window row (or unread), quotas read this
    time, unread records, and the maximum points held at once (E10 counter).

    `done` is the number of finished units (the cut point k: only the first `done` units of the
    plan's order made it into the result; PR-4). Without a deadline it is all of them.
    """

    folded: dict[tuple[MeasureKey, _Read], dict[int, dict[str, Any] | Reason]]
    quotas: dict[tuple[str, str, str], QuotaValue]
    fetched: _Fetched
    held_max: int
    done: int = 0


def _client(
    cache: dict[tuple[str, str, str], tuple[Any, Reason | None]],
    factory: Any,
    account_id: str,
    region: str,
    service: str,
) -> tuple[Any, Reason | None]:
    """Create a client **once** per place and service.

    The same count as the old `_fetch` and `read_quotas`: once, even when the short group and the
    long cells pass the same place twice. If creation fails, every unit for that place is unread
    with that reason (a credential failure, recorded as sts, as at the same spot in
    `metrics.read_metrics`). Credential errors are recorded without replacing measurements with
    zero.
    """
    key = (account_id, region, service)
    if key not in cache:
        try:
            cache[key] = (factory(account_id, region, service), None)
        except Exception as exc:  # noqa: BLE001 — credential failure (assume refused, no session)
            operation = getattr(exc, "operation_name", None)
            _status, refused = classify(
                exc, f"sts:{operation}" if operation else "nettopo:client_factory"
            )
            cache[key] = (None, refused)
    return cache[key]


def _execute(
    units: tuple[WorkUnit, ...],
    specs: dict[MeasureKey, RateSpec],
    metric_factory: Any,
    quota_factory: Any,
    end: datetime,
    week_step: int,
    *,
    deadline: Deadline | None = None,
    timer: PhaseTimer | None = None,
) -> _Executed:
    """Run the plan's units in order.

    A metric batch is fetched, each measurement whose series are complete is folded **as soon as
    they arrive**, and points no longer needed are dropped. A quota unit reads one key.

    Note: units are atomic (plan §6.1). Only units that finished fetching, folding, and entering
    the result table are in the result (the cut point k is always a unit boundary; PR-4).
    `deadline` is the time safety net (ADR 0011 D12): before each unit it asks for the time needed
    (a metric batch = one call, a quota = one key) and, if short, stops **everything** there (a
    latch). If the backstop (`DeadlineReached`) fires inside a unit, that unit's half-done result
    is discarded, so the cut point always sits on a boundary of the order.
    Without a deadline nothing is cut (the same determinism as today).
    """
    folded: dict[tuple[MeasureKey, _Read], dict[int, dict[str, Any] | Reason]] = {}
    quotas: dict[tuple[str, str, str], QuotaValue] = {}
    held = _Fetched()
    held_points = held_max = 0
    clients: dict[tuple[str, str, str], tuple[Any, Reason | None]] = {}
    done = 0
    for k, unit in enumerate(units):
        phase = f"util_{unit.phase}"
        if deadline is not None and not deadline.step(
            phase,
            k,
            deadline.needs.quota_s if unit.quota is not None else deadline.needs.call_s,
        ):
            break
        try:
            with timer.phase(phase) if timer is not None else _no_phase():
                got_here = _Fetched()
                folds: dict[
                    tuple[MeasureKey, _Read], dict[int, dict[str, Any] | Reason]
                ] = {}
                value: QuotaValue | None = None
                if unit.quota is not None:
                    _account, _region, service, code, default = unit.quota
                    client, refused = _client(
                        clients,
                        quota_factory,
                        unit.account_id,
                        unit.region,
                        "service-quotas",
                    )
                    value = (
                        QuotaValue(float(default), "default_quota", refused)
                        if refused is not None
                        else _read_quota(client, service, code, default)
                    )
                else:
                    assert unit.read is not None  # metric unit
                    client, refused = _client(
                        clients,
                        metric_factory,
                        unit.account_id,
                        unit.region,
                        "cloudwatch",
                    )
                    if refused is not None:
                        for s in unit.series:
                            got_here.failed[(s, unit.read)] = refused
                    else:
                        _read_batch(client, list(unit.series), unit.read, end, got_here)
                    # Fold on a **copy** of the held points plus the received batch: if the
                    # backstop fires mid-fold, this unit counts as not done (held points and
                    # the result table stay unchanged)
                    merged = _Fetched(
                        {**held.points, **got_here.points},
                        {**held.failed, **got_here.failed},
                        held.warnings,
                    )
                    folds = {
                        (m, unit.read): _fold_read(
                            specs[m], unit.read, merged, end, week_step
                        )
                        for m in unit.done
                    }
        except DeadlineReached:
            if deadline is None:
                raise
            deadline.cut(phase, k)
            break
        if value is not None and unit.quota is not None:
            # The quota unit is finished: only now enter it in the result table (atomic)
            quotas[(unit.account_id, unit.region, unit.quota[3])] = value
            done = k + 1
            continue
        # The unit is finished: only now update the result table and held points (atomic)
        held.points.update(got_here.points)
        held.failed.update(got_here.failed)
        for s in unit.series:
            got = got_here.points.get((s, unit.read))
            if got is not None:
                held_points += len(got.times)
        held_max = max(held_max, held_points)
        folded.update(folds)
        for s in unit.release:
            got = held.points.pop((s, unit.read), None)
            if got is not None:
                held_points -= len(got.times)
            held.failed.pop((s, unit.read), None)
        done = k + 1
    return _Executed(folded, quotas, held, held_max, done)


@contextmanager
def _no_phase() -> Iterator[None]:
    yield


def _series_points(stamps: list[Any], values: list[Any]) -> _Points:
    """Turn one series' response (pages joined) into points.

    A point whose time cannot be read (no time zone, unknown shape) is dropped (`metrics._stamp`
    rule). If the same step arrives on two pages, only one is kept (the later value; the time is
    the key). Sorted by time ascending.
    """
    if (
        stamps
        and set(map(type, stamps)) == {datetime}
        and set(map(_TZINFO, stamps)) == {timezone.utc}
    ):
        # Fast path: UTC times from the metric client
        # (`awsguard.read_only_client(utc_timestamps=True)`) are not checked one by one
        times = [(t - _EPOCH) // _MICROSECOND for t in stamps]
        numbers = list(map(float, values))
    else:
        times, numbers = [], []
        for stamp, value in zip(stamps, values, strict=True):
            moment = _stamp(stamp)
            if moment is not None:
                times.append(_us(moment))
                numbers.append(float(value))
    if all(map(operator.lt, times, islice(times, 1, None))):
        return _Points(times, numbers)
    merged = dict(zip(times, numbers, strict=True))
    ordered = sorted(merged)
    return _Points(ordered, [merged[t] for t in ordered])


def _read_batch(
    client: Any, batch: list[Series], read: _Read, end: datetime, out: _Fetched
) -> None:
    ids = {f"u{i}": s for i, s in enumerate(batch)}
    stamps_of: dict[str, list[Any]] = {key: [] for key in ids}
    values_of: dict[str, list[Any]] = {key: [] for key in ids}
    kwargs: dict[str, Any] = {
        "MetricDataQueries": [
            {
                "Id": key,
                "MetricStat": {
                    "Metric": {
                        "Namespace": s.namespace,
                        "MetricName": s.metric,
                        "Dimensions": [
                            {"Name": n, "Value": v} for n, v in s.dimensions
                        ],
                    },
                    "Period": read.step,
                    "Stat": s.stat,
                },
                "ReturnData": True,
            }
            for key, s in ids.items()
        ],
        "StartTime": _start(end, read.minutes, read.step),
        "EndTime": _stop(end, read.step),
        "ScanBy": "TimestampAscending",
    }
    while True:
        try:
            response = client.get_metric_data(**kwargs)
        except Exception as exc:  # noqa: BLE001
            # Both ClientError and BotoCoreError. Distinguish API and SDK errors
            # from an observed zero.
            _status, reason = classify(exc, METRIC_API)
            for s in batch:
                out.failed[(s, read)] = reason
            return
        for result in response.get("MetricDataResults") or []:
            key = str(result.get("Id"))
            if key not in stamps_of:
                continue
            values = list(result.get("Values") or [])
            stamps = list(result.get("Timestamps") or [])
            if len(values) != len(stamps):
                # Which value belongs to which step is unknown, so nothing is
                # chosen (the busiest time is never invented).
                out.failed[(ids[key], read)] = Reason(
                    "api_error", METRIC_API, "값과 시각의 개수가 다르다"
                )
                continue
            stamps_of[key] += stamps
            values_of[key] += values
        token = response.get("NextToken")
        if not token:
            break
        kwargs["NextToken"] = token
    for key, s in ids.items():
        if (s, read) not in out.failed:
            out.points[(s, read)] = _series_points(stamps_of[key], values_of[key])


# ─────────────────────────────────────────────────────────────────────────────
# Folding: busiest step, average, covered time (ADR 0011 D2)
# ─────────────────────────────────────────────────────────────────────────────


def _cell_points(cell: Cell, read: _Read, fetched: _Fetched) -> _Points | Reason:
    """Points for one cell and one read.

    Built **once** per (cell, read) and shared by that read's windows (the three short windows;
    plan §6.1). With one series these are that series' points (the per-time maximum is itself).
    With two or more (firewall engines) it is the **maximum** at each time.
    """
    if len(cell.series) == 1:
        s = cell.series[0]
        reason = fetched.failed.get((s, read))
        if reason is not None:
            return reason
        return fetched.points.get((s, read), _NO_POINTS)
    merged: dict[int, float] = {}
    for s in cell.series:
        reason = fetched.failed.get((s, read))
        if reason is not None:
            return reason
        got = fetched.points.get((s, read), _NO_POINTS)
        for moment, value in zip(got.times, got.values, strict=True):
            merged[moment] = max(merged.get(moment, value), value)
    ordered = sorted(merged)
    return _Points(ordered, [merged[t] for t in ordered])


def _round(value: float) -> float:
    return round(value, 3)


def _total(spec: RateSpec, total: float | None, step: int) -> float | None:
    """Return the window total (usage, in `spec.total_unit`).

    With no points (`total` is None) return `None` (an empty window of an always-reported metric
    is unknown).
    sum   - add the per-step sums (bytes, packets, request counts). For a bit/s measurement
            `factor` is 8 (bytes to bits), so the total stays in bytes.
    level - already a rate (DX = average bit/s, RDS = average B/s): rate x step seconds per
            point = that step's amount, converted to bytes (/ 8 x factor).
    Anything else (level values such as connection counts) -> `None`.
    """
    if total is None:
        return None
    if spec.value == VALUE_SUM:
        if spec.unit == "bit_per_second":
            total = total * spec.factor / BITS_PER_BYTE
        return _round(total)
    if spec.value == VALUE_LEVEL and spec.unit == "bit_per_second":
        return _round(total * step * spec.factor / BITS_PER_BYTE)
    return None


def _fold(
    spec: RateSpec, points: _Points, minutes: int, step: int, end: datetime
) -> dict[str, Any]:
    """Fold one cell and one window into a window row (direction and AZ are attached after the
    pick).

    The window is [start, stop). Stop and start are computed **once** (the old code recomputed
    the stop for every point) and the sorted times are cut by binary search.
    Note: the arithmetic order is the old code's. The total adds the same points in the same
    order (`sum`), and the busiest step is the first maximum in ascending time order (`max` only
    replaces on a larger value, which picks the same point as the old
    `min(key=(-value, time))`, NaN included).
    """
    start = _start(end, minutes, step)
    stop = _stop(end, step)
    lo = bisect_left(points.times, _us(start))
    hi = bisect_left(points.times, _us(stop), lo)
    values = points.values[lo:hi]
    window_seconds = minutes * 60
    row: dict[str, Any] = {"minutes": minutes, "step_seconds": step}
    if not values and spec.reporting == REPORT_NONZERO and spec.empty_zero:
        # Read (call succeeded), 0 points, usage metric: **0** (user decision 2026-10-26, item 4).
        #   With no traffic AWS sends no points (ALB `ProcessedBytes` "Reporting criteria: There
        #   is a nonzero value"). Covered time = the whole window (same rule as empty step = 0).
        row["peak"] = 0.0
        row["average"] = 0.0
        if spec.total_unit is not None:
            row["total"] = 0.0
        row["covered_seconds"] = window_seconds
        row["computed_at"] = _fmt(end)
        return row
    if not values and spec.reporting == REPORT_NONZERO:
        # Read (call succeeded), 0 points: "no value" (#128). Writing 0 would look the same on
        # screen as a real 0.
        if spec.kind != "events":
            row["peak"] = None
            row["average"] = None
        row["no_points"] = True
        row["covered_seconds"] = 0
        row["computed_at"] = _fmt(end)
        return row
    if spec.reporting == REPORT_NONZERO:
        covered = window_seconds  # empty step = 0: divide by the whole window (D2)
    elif values:
        covered = min(
            window_seconds,
            max(0, int((stop - _moment(points.times[lo])).total_seconds())),
        )
    else:
        covered = 0
    if spec.kind == "events":
        row["sum"] = round(sum(values))
    else:
        total: float | None = None
        if not values:
            # Only always-reported series get here (an empty nonzero window already
            # returned "no value" above)
            peak, peak_at, average = None, None, None
        else:
            total = sum(values)
            top = max(values)
            index = values.index(top)
            if spec.value == VALUE_SUM:
                peak = top * spec.factor / step
                average = total * spec.factor / covered if covered else None
            else:  # VALUE_LEVEL
                peak = top * spec.factor
                average = total * spec.factor / len(values)
            peak_at = _fmt(_moment(points.times[lo + index]))
        row["peak"] = None if peak is None else _round(peak)
        if peak_at is not None:
            row["peak_at"] = peak_at
        row["average"] = None if average is None else _round(min(average, peak or 0.0))
        if spec.total_unit is not None:
            row["total"] = _total(spec, total, step)
    row["covered_seconds"] = covered
    row["computed_at"] = _fmt(end)
    return row


def _fold_read(
    spec: RateSpec,
    read: _Read,
    fetched: _Fetched,
    end: datetime,
    week_step: int = WEEK_STEP,
) -> dict[int, dict[str, Any] | Reason]:
    """Fold one measurement and one read into the windows that read covers (or unread).

    Cell points are built only once.
    """
    cells = [_cell_points(cell, read, fetched) for cell in spec.cells]
    return {
        minutes: _window(spec, minutes, cells, end, week_step)
        for minutes, _step in WINDOWS
        if _reads_for(minutes, spec.min_step, week_step)[0] == read
    }


def _window(
    spec: RateSpec,
    minutes: int,
    cells: list[_Points | Reason],
    end: datetime,
    week_step: int = WEEK_STEP,
) -> dict[str, Any] | Reason:
    _read, step = _reads_for(minutes, spec.min_step, week_step)
    rows: list[tuple[Cell, dict[str, Any]]] = []
    for cell, points in zip(spec.cells, cells, strict=True):
        if isinstance(points, Reason):
            return points
        rows.append((cell, _fold(spec, points, minutes, step, end)))
    if spec.kind == "events":
        # Only cells with points are added. If every cell is empty the window has
        # no value (#128; it is not 0).
        seen = [r for _c, r in rows if not r.get("no_points")]
        if not seen:
            return rows[0][1]
        return {
            **seen[0],
            "sum": sum(r["sum"] for r in seen),
            "covered_seconds": max(r["covered_seconds"] for r in seen),
        }
    # The single highest cell among the cells (direction x AZ) (D2); ties go to
    # the earlier cell order (direction in < out, AZ by name).
    measured = [(c, r) for c, r in rows if r["peak"] is not None]
    if not measured:
        return rows[0][1]
    cell, row = max(measured, key=lambda cr: cr[1]["peak"])
    row = dict(row)
    if spec.total_unit is not None:
        # Usage = the sum over all cells (direction x AZ), not the busiest cell
        # ("how much was used" is everything that came in plus went out).
        totals = [r["total"] for _c, r in rows if r.get("total") is not None]
        row["total"] = _round(sum(totals)) if totals else None
    if cell.direction is not None:
        row["peak_direction"] = cell.direction
    if cell.az is not None:
        row["peak_az"] = cell.az
    return row


_WINDOW_KEYS = (
    "minutes",
    "step_seconds",
    "peak",
    "peak_at",
    "peak_direction",
    "peak_az",
    "average",
    "total",
    "sum",
    "no_points",
    "covered_seconds",
    "computed_at",
    # Observation 1.19.0 (ADR 0006 O14): the three valueless kinds, coarsening, and the
    # previous-value marker
    "pending",
    "over_budget",
    "unread",
    "coarsened",
    "refresh_unread",
)
# The three valueless kinds (computing, over budget, this window unread) carry no value, time,
# or step (O14) and are never carry-over material (E17)
_VALUELESS_KEYS = ("pending", "over_budget", "unread")


def _ordered(row: dict[str, Any]) -> dict[str, Any]:
    return {k: row[k] for k in _WINDOW_KEYS if k in row}


def _valueless(row: dict[str, Any]) -> bool:
    return any(k in row for k in _VALUELESS_KEYS)


# ─────────────────────────────────────────────────────────────────────────────
# Service quotas (D5, D11)
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class QuotaValue:
    """Store a limit, its source, and any query failure reason.

    limit: Limit used to compare usage
    source: Applied quota, AWS default, or code default used
    reason: Quota query failure Reason
    """

    limit: float
    source: str
    reason: Reason | None = None


def _quota_number(response: Any) -> float | None:
    value = ((response or {}).get("Quota") or {}).get("Value")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    return None


def _error_code(exc: Exception) -> str:
    return str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))


def _read_quota(client: Any, service: str, code: str, default: int) -> QuotaValue:
    """Read one key (the plan's quota unit): account value, then AWS default, then the
    documented default (D5).

    Query failure reasons are recorded in QuotaValue.reason.
    """
    reason: Reason | None = None
    try:
        applied = _quota_number(
            client.get_service_quota(ServiceCode=service, QuotaCode=code)
        )
    except Exception as exc:  # noqa: BLE001
        applied = None
        # "No applied value" is not a failure (docs: "the quota is not retrieved"), so no
        # reason is attached.
        if _error_code(exc) != "NoSuchResourceException":
            _s, reason = classify(exc, QUOTA_API)
    if applied is not None:
        return QuotaValue(applied, "account_quota")
    try:
        fallback = _quota_number(
            client.get_aws_default_service_quota(ServiceCode=service, QuotaCode=code)
        )
    except Exception as exc:  # noqa: BLE001
        fallback = None
        if reason is None:
            _s, reason = classify(exc, DEFAULT_QUOTA_API)
    return QuotaValue(fallback or float(default), "default_quota", reason)


# One day in seconds: the period of a quota's daily slot (a second of the UTC day)
_DAY_S = 86_400


def quota_slot(account_id: str, region: str, code: str) -> int:
    """Return a key's daily slot: sha256(account|region|code) mod 86,400, a second of the UTC
    day (D11, plan §3.4).

    Different per key and the same everywhere (Python `hash()` differs per process, so it is not
    used). A successful value is re-read once a day, each time this slot passes, so reads bunch
    up only on the first day and spread over the whole day afterwards. (Independent review:)
    with "24 hours after the read", keys read together in the first cycle would come back
    together in the same cycle the next day, which does not spread them.
    """
    digest = hashlib.sha256(f"{account_id}|{region}|{code}".encode()).digest()
    return int.from_bytes(digest, "big") % _DAY_S


def _last_slot(at: datetime, slot: int) -> datetime:
    """Return the latest occurrence of the daily slot at or before `at`.

    That is today's slot, or yesterday's if today's has not come yet.
    """
    moment = at.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(
        seconds=slot
    )
    return moment if moment <= at else moment - timedelta(seconds=_DAY_S)


# ─────────────────────────────────────────────────────────────────────────────
# Plan (D8-D11): made **before** reading, from only the topology document, the previous
# observation document, the observation time, and install values (never the clock)
# ─────────────────────────────────────────────────────────────────────────────

# Levels (D10, cumulative): a normal; b 1 week at a 5-minute step; c = b + a longer round;
# d = c + lower-priority measurements marked "over budget" first
LEVELS = ("normal", "week_coarse", "round_stretched", "over_budget")

# Level d priority (D10, plan §3.3, user decision 2026-11-30 §19-1): add in tier order and stop
#   at the first measurement that exceeds the budget.
#   1 network chokepoints (many workloads pass through them; a blockage does the most harm),
#   2 entry points, 3 workloads (the most numerous). Within a tier: target_id, then measure.
#   A kind missing from the table (a new service) goes last in tier 3; an engine test enforces
#   "kinds in `_RATE_BUILDERS` are a subset of this table" so a new kind never silently ends up
#   last (E6). Note: the order is fixed. Rotating exclusions per cycle would make the same
#   resource flicker between a value and "over budget".
PRIORITY: tuple[tuple[str, ...], ...] = (
    (
        "transit_gateway_attachment",
        "direct_connect_virtual_interface",
        "nat_gateway",
        "network_firewall",
        "vpn_connection",
        "vpc_endpoint",
        "global_accelerator",
    ),
    ("load_balancer", "cloudfront", "api_gateway"),
    ("rds_db_instance", "elasticache_cluster", "lambda_function", "ec2_instance"),
)
_TIER = {kind: tier for tier, kinds in enumerate(PRIORITY) for kind in kinds}


@dataclass(frozen=True, slots=True)
class Install:
    """Two facts about the install (ADR 0011 D8, plan §4): template parameter, then state
    function environment variable, then CLI `--install-*`.

    Note: these are **inputs**, not coefficients (deterministic; not the clock during a run).
    The budget derived from them is written to the document (`utilization_plan.budget_seconds`),
    so the document records why the same engine and topology get different levels on different
    installs. Defaults are the stack A template defaults.
    """

    timeout_s: int = 240  # StateTimeoutSeconds
    memory_mb: int = 2048  # StateMemoryMb


DEFAULT_INSTALL = Install()


@dataclass(frozen=True, slots=True)
class Budget:
    """Plan coefficients (plan §3.5; "estimate" marks a value to replace with measurements).
    These are **code constants**, tied to this `tool_version`.

    Note: not exposed through the handler or the CLI; doing so would turn the same input on the
    same engine version into different documents per install. No automatic tuning during a run
    either (adjusting from the previous cycle's elapsed time would turn the same input into a
    different plan; D8). A person tunes them through a PR after measurement (M1-M3).
    """

    target_share: float = (
        0.625  # T_target = 0.625 × timeout (240 -> 150 s; 60 s margin to the deadline)
    )
    c_call_s: float = 0.5  # estimate: per call
    # estimate: per planned point at 2048 MB; actual = × max(1, 1769 ÷ memory MB)
    c_point_s: float = 2.0e-6
    c_quota_s: float = 0.25  # estimate: per quota call
    one_vcpu_mb: int = 1769  # memory where Lambda gives 1 vCPU (one thread's CPU share)
    # Layer combination -> (m_0, m_pair, m_node). Estimate: both start with the same values
    # (split at M1; flow logs on uses the same row as layer 2 on)
    mon: tuple[tuple[str, float, float, float], ...] = (
        ("metric", 50.0, 2.5, 0.0),
        ("describe_only", 50.0, 2.5, 0.0),
    )
    round_cycles: int = 12  # one round: 5 min × 12 = 1 hour (old long-group refresh)
    round_cycles_stretched: int = 24  # from c on, about 2 hours
    week_step_coarse: int = 300  # 1-week step from b onward
    max_carry_s: int = 86_400  # maximum carry-over age (user decision 2026-11-30 §19-2)
    # A failed quota read retries after 1 hour (a customer who fixed permissions need not
    # wait a day)
    quota_retry_s: int = 3_600
    quota_keys: tuple[int, int] = (
        12,
        150,
    )  # quota **keys** read per cycle (minimum = all codes of one place, maximum)

    def target_s(self, install: Install) -> float:
        return self.target_share * install.timeout_s

    def point_s(self, install: Install) -> float:
        """Return the time per point. Memory sets the CPU share (so a 1024 MB install gets a
        lower level rather than running out of time; independent review).
        """
        return self.c_point_s * max(1.0, self.one_vcpu_mb / install.memory_mb)


BUDGET = Budget()


def monitor_estimate(
    topology: dict[str, Any], *, metric: bool, budget: Budget = BUDGET
) -> float:
    """Estimate monitoring time (seconds) in the same cycle:
    `M = m_0 + m_pair·pairs + m_node·nodes` (D8, plan §3.2). Reads only the topology document
    (independent of responses and the clock).

    Note: coefficients are per layer combination (layer 2 on; usage only = layer 1 only).
    Subtracting the layer 2 share in a usage-only cycle would give too little budget
    (plan §3.5). pairs = accounts × regions in the topology scope; nodes = topology node count.
    """
    combo = "metric" if metric else "describe_only"
    m0, per_pair, per_node = next((a, b, c) for n, a, b, c in budget.mon if n == combo)
    scope = topology.get("scope") or {}
    pairs = len(scope.get("account_ids") or ()) * len(scope.get("regions") or ())
    return m0 + per_pair * pairs + per_node * len(topology.get("nodes") or ())


# ─── Previous document: carry-over material (D9, D11)


@dataclass(frozen=True, slots=True)
class _Carry:
    """One **computed** long window from the previous document (carry-over material) and the
    time it was computed.
    """

    row: dict[str, Any]
    computed: datetime


@dataclass(frozen=True, slots=True)
class _PrevQuota:
    """One quota key from the previous document: the value, the read time, and the original
    text to write back (`limit_read_at`).
    """

    value: QuotaValue
    read_at: datetime
    read_text: str


@dataclass(frozen=True, slots=True)
class _Previous:
    long: dict[tuple[str, str, int], _Carry]
    quotas: dict[tuple[str, str, str], _PrevQuota]
    # Measurements unread as a whole (short read failed) -> that document's observation time,
    # so their long cells do not take the front of the slice as "no value" (`_long_cell`)
    unread: dict[tuple[str, str], datetime] = field(default_factory=dict)


def _maybe_at(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _parse_at(value)
    except ValueError:
        return None


def _previous_index(previous: dict[str, Any] | None) -> _Previous:
    """Index the previous observation document: the **computed** window per long cell, and the
    value and read time per quota key (plan §6.1 `_previous_index`).

    - Note: valueless windows (`pending`, `over_budget`, `unread`) are not carry-over material.
      Picking up "every long window" as the old loop did would carry such a window forever
      (another way for "computing" never to end; E17).
    - If several measurements carry the same quota key (the same quota for every security
      group), take the **earliest** read time (deterministic; leaning to the later read would
      delay the re-read).
    - A quota without a read time (observation 1.18.0 has no such key) counts as read at that
      document's `observed_at` (the old engine read within 1 hour; this keeps quota calls from
      bunching up in the first cycle after an upgrade). Keys that were `limit_pending`, or whose
      time is unknown, count as never read.
    - Measurements unread as a whole (rate, events: short read failed, no windows) -> that
      document's observation time (queueing material for `_long_cell`).
    """
    long_rows: dict[tuple[str, str, int], _Carry] = {}
    quotas: dict[tuple[str, str, str], _PrevQuota] = {}
    unread: dict[tuple[str, str], datetime] = {}
    doc = previous or {}
    observed_text = (doc.get("run") or {}).get("observed_at")
    observed = _maybe_at(observed_text)
    for item in doc.get("utilization") or []:
        target = str(item.get("target_id"))
        try:
            _type, account_id, region, _native = split_node_id(target)
        except ValueError:
            continue
        for m in item.get("measures") or []:
            measure = str(m.get("measure"))
            if m.get("unread") and m.get("kind") in ("rate", "events") and observed:
                unread[(target, measure)] = observed
            for w in m.get("windows") or []:
                minutes = w.get("minutes")
                if minutes not in LONG_MINUTES or _valueless(w):
                    continue
                computed = _maybe_at(w.get("computed_at"))
                if computed is None:
                    continue
                long_rows[(target, measure, minutes)] = _Carry(w, computed)
            code = m.get("quota_code")
            if (
                code
                and m.get("limit_source") in ("account_quota", "default_quota")
                and m.get("limit")
                and not m.get("limit_pending")
            ):
                text = m.get("limit_read_at") or observed_text
                read_at = _maybe_at(text)
                if read_at is None:
                    continue
                raw = m.get("limit_reason")
                reason = (
                    Reason(
                        raw.get("code", "api_error"), raw.get("api"), raw.get("message")
                    )
                    if raw
                    else None
                )
                key = (account_id, str(region), str(code))
                old = quotas.get(key)
                if old is None or read_at < old.read_at:
                    quotas[key] = _PrevQuota(
                        QuotaValue(float(m["limit"]), m["limit_source"], reason),
                        read_at,
                        str(text),
                    )
    return _Previous(long_rows, quotas, unread)


def _carry_of(
    prev: _Previous, cell: tuple[str, str, int], at: datetime, budget: Budget
) -> _Carry | None:
    """Return a value that may be carried over: a computed window aged 0 to 24 hours (user
    decision 2026-11-30 §19-2).

    Older cells are dropped and go back to "computing", so a screen turned off for more than a
    day does not show a three-day-old trend as the current trend. A compute time later than the
    observation (a previous document whose clock went backwards) is not carried either (that
    would give `computed_at > observed_at`, a document outside the contract).
    """
    carry = prev.long.get(cell)
    if carry is None:
        return None
    age = (at - carry.computed).total_seconds()
    if age < 0 or age > budget.max_carry_s:
        return None
    return carry


def _prev_quota(
    prev: _Previous, key: tuple[str, str, str], at: datetime
) -> _PrevQuota | None:
    """Return a quota that may be carried over.

    A value read later than the observation (a previous document whose clock went backwards)
    counts as never read (`limit_read_at ≤ observed_at`).
    """
    got = prev.quotas.get(key)
    return None if got is None or got.read_at > at else got


# ─── Plan size (D8): counted from requests


@dataclass
class _Cost:
    """Amount of work counted from requests (D8): distinct series per (place, read).

    calls = ceil(series / cap) per place and read (the same cutting rule as `_pack`, so it equals
    the real call count); points = series × points of that read. The same value even with 0
    responses (deterministic, an upper bound). A series used by two measurements (0 cases in the
    current topology) is counted once (`_pack` also asks for it once).
    """

    sets: dict[tuple[str, str, _Read], set[Series]] = field(default_factory=dict)

    def add(self, spec: RateSpec, reads: Iterable[_Read]) -> None:
        for read in reads:
            for cell in spec.cells:
                for s in cell.series:
                    self.sets.setdefault((s.account_id, s.region, read), set()).add(s)

    def calls(self) -> int:
        return sum(-(-len(v) // _cap(k[2])) for k, v in self.sets.items())

    def points(self) -> int:
        return sum(len(v) * _pts(k[2]) for k, v in self.sets.items())


@dataclass(frozen=True, slots=True)
class _Rung:
    level: str
    week_step: int
    rounds: int


def _rungs(budget: Budget) -> tuple[_Rung, ...]:
    """Return the step-down ladder (D10): a fixed order; move to the next level only when the
    previous one still exceeds the budget.
    """
    return (
        _Rung(LEVELS[0], WEEK_STEP, budget.round_cycles),
        _Rung(LEVELS[1], budget.week_step_coarse, budget.round_cycles),
        _Rung(LEVELS[2], budget.week_step_coarse, budget.round_cycles_stretched),
        _Rung(LEVELS[3], budget.week_step_coarse, budget.round_cycles_stretched),
    )


def _short_read(spec: RateSpec) -> _Read:
    return _reads_for(SHORT_ORDER[0], spec.min_step)[0]


def _long_reads(spec: RateSpec, week_step: int) -> tuple[_Read, ...]:
    return tuple(_reads_for(m, spec.min_step, week_step)[0] for m in LONG_ORDER)


def _seconds(
    short: _Cost, long: _Cost, rounds: int, budget: Budget, point_s: float
) -> float:
    """`W = short share + (share of all long cells) / R`: the average per round (seconds, D8).

    (Independent review:) counting the actual cells of this slice would make the level wobble
    from cycle to cycle with the first round's cell order (1 week 60 <-> 300, R 12 <-> 24). The
    average does not look at the previous document, so it does not wobble, and adding
    measurements never lowers it (monotonic; E2). Note: quota calls are excluded. If the burst of
    quota reads in the first cycle moved the level, the same topology would get a different
    level right after enabling than on the next day (D11).
    """
    return budget.c_call_s * (short.calls() + long.calls() / rounds) + point_s * (
        short.points() + long.points() / rounds
    )


@dataclass(frozen=True, slots=True, order=True)
class LongCell:
    """One long cell (measurement × 1 week, 1 month, 3 months). Cells queue by `order`; the first
    ceil(cells / R) form this slice (D9).

    `order` = (0 = no value, 1 = carried value or unread as a whole last time; -age in seconds;
    hex sha256(target_id|measure|window)). Cells without a value (first enable, new resource,
    carry too old) go first, then the oldest; a cell that was cut off or failed and could not be
    recomputed moves to the front on the next cycle by itself. (Independent review:) equal ages
    are shuffled by the name hash; in `target_id` order the first round's slices would cluster
    by kind (only the EC2 slice cheap, the others expensive).
    A cell of a measurement unread as a whole in the previous document is not a no-value cell
    but a cell attempted at the previous observation (`_long_cell`; so it does not take up the
    slice).
    """

    order: tuple[int, int, str]
    target_id: str
    measure: str
    minutes: int

    @property
    def cell(self) -> tuple[str, str, int]:
        return (self.target_id, self.measure, self.minutes)


def _long_cell(
    spec: RateSpec, minutes: int, prev: _Previous, at: datetime, budget: Budget
) -> LongCell:
    carry = _carry_of(prev, (spec.target_id, spec.measure, minutes), at, budget)
    name = hashlib.sha256(
        f"{spec.target_id}|{spec.measure}|{minutes}".encode()
    ).hexdigest()
    if carry is not None:
        age = int((at - carry.computed).total_seconds())
        return LongCell((1, -age, name), spec.target_id, spec.measure, minutes)
    # Found in the PR-3 replay measurement; pending approval. For a measurement unread **as a
    #   whole** in the previous document (short read failed; persistent failures such as denied
    #   permissions are common), queue its long cells as attempted at the previous observation,
    #   not as no-value cells (front). At the front they never get a value and **keep taking the
    #   front of every slice**: in a recorded replay (23 of 527 measurements denied), after 12
    #   cycles 57 of the 132 slice cells were such cells, and 273 cells were still "computing"
    #   after 13 cycles (plan M1b "0 within 13 cycles" failed, with metric calls to the denied
    #   place every cycle). A measurement unread as a whole writes no long values anyway (no
    #   windows). When the short read recovers, that cycle shows "computing" and from the next
    #   cycle on the cells are no-value cells (front).
    since = prev.unread.get((spec.target_id, spec.measure))
    if since is not None and since <= at:
        age = int((at - since).total_seconds())
        return LongCell((1, -age, name), spec.target_id, spec.measure, minutes)
    return LongCell((0, 0, name), spec.target_id, spec.measure, minutes)


def _priority(spec: RateSpec) -> tuple[int, str, str]:
    kind = spec.target_id.split("/", 1)[0]
    return (_TIER.get(kind, len(PRIORITY)), spec.target_id, spec.measure)


@dataclass(frozen=True, slots=True)
class CyclePlan:
    """This cycle's plan (plan §4): a function of the inputs only (topology, previous document,
    observation time, install values, coefficients; E1).

    Note: no set fields; only sorted tuples are iterated (building output by iterating a set
    depends on `PYTHONHASHSEED`; E18).
    `planned_*` = the per-round average that chose the level (short share + all long cells / R);
    `points` and `calls` = what this cycle actually requests (short group + slice).
    """

    level: str
    round_cycles: int
    week_step: int
    budget_s: float
    monitor_s: float
    planned_s: float
    planned_points: float
    planned_calls: float
    included: tuple[MeasureKey, ...]
    excluded: tuple[MeasureKey, ...]
    long_slice: tuple[LongCell, ...]
    long_total: int
    quota_due: int
    quota_read: tuple[QuotaKey, ...]
    units: tuple[WorkUnit, ...]

    @property
    def points(self) -> int:
        return sum(len(u.series) * _pts(u.read) for u in self.units if u.read)

    @property
    def calls(self) -> int:
        return sum(1 for u in self.units if u.read is not None)


def plan_cycle(
    rates: list[RateSpec],
    counts: list[CountSpec],
    previous: dict[str, Any] | None,
    at: str,
    *,
    monitor_s: float,
    install: Install = DEFAULT_INSTALL,
    budget: Budget = BUDGET,
) -> CyclePlan:
    """Plan this cycle's level, long-cell slice, quota turns, and execution order.

    D8-D11, plan §3.2-§3.4. A pure function: no AWS, no clock.
    """
    return _plan(
        list(rates),
        list(counts),
        _previous_index(previous),
        _parse_at(at),
        monitor_s=monitor_s,
        install=install,
        budget=budget,
    )


def _plan(
    rates: list[RateSpec],
    counts: list[CountSpec],
    prev: _Previous,
    at: datetime,
    *,
    monitor_s: float,
    install: Install,
    budget: Budget,
) -> CyclePlan:
    specs = {(s.target_id, s.measure): s for s in rates}
    if len(specs) != len(rates):
        raise ValueError(
            "사용량 측정 이름이 겹친다(target_id · measure) — 계획을 세울 수 없다"
        )
    budget_s = max(0.0, budget.target_s(install) - monitor_s)
    point_s = budget.point_s(install)
    rungs = _rungs(budget)

    # Level: the first of a, b, c with W(level, all) ≤ U (D8). If all three exceed U, d.
    rung: _Rung | None = None
    keys: list[MeasureKey] = []
    for candidate in rungs[:3]:
        short, long = _Cost(), _Cost()
        for spec in rates:
            short.add(spec, (_short_read(spec),))
            long.add(spec, _long_reads(spec, candidate.week_step))
        if _seconds(short, long, candidate.rounds, budget, point_s) <= budget_s:
            rung, keys = candidate, [(s.target_id, s.measure) for s in rates]
            break
    if rung is None:
        # d: add measurements one at a time in priority order and recount with **the same
        #   formula** (rounded up per place and read); stop at the first measurement that would
        #   exceed U (do not pick cheaper later ones). (Independent review:) adding a separate
        #   per-measurement "call share" drops the minimum of 1 call per place and read, looks
        #   cheaper than reality, and can yield a d with **every** measurement included
        #   (`over_budget` level with 0 over-budget windows). With the same formula that cannot
        #   happen: W with everything in is exactly W(c) > U (E25).
        rung = rungs[3]
        short, long = _Cost(), _Cost()
        for spec in sorted(rates, key=_priority):
            short.add(spec, (_short_read(spec),))
            long.add(spec, _long_reads(spec, rung.week_step))
            if _seconds(short, long, rung.rounds, budget, point_s) > budget_s:
                break
            keys.append((spec.target_id, spec.measure))
    included = tuple(sorted(keys))
    chosen = set(included)
    excluded = tuple(sorted(k for k in specs if k not in chosen))

    # Per-round average recounted with only the chosen measurements (for d, without the first
    # one that overflowed)
    short, long = _Cost(), _Cost()
    for k in included:
        short.add(specs[k], (_short_read(specs[k]),))
        long.add(specs[k], _long_reads(specs[k], rung.week_step))
    planned_s = _seconds(short, long, rung.rounds, budget, point_s)

    # Long-cell slice (D9): queue the chosen measurements' long cells by (no value, then oldest,
    # then name hash) and take the first ceil(cells / R)
    cells = sorted(
        _long_cell(specs[k], minutes, prev, at, budget)
        for k in included
        for minutes in LONG_ORDER
    )
    take = -(-len(cells) // rung.rounds)
    long_slice = tuple(cells[:take])

    # Service quota turns (D11, plan §3.4): key = (account, region, code) (independent of the
    # number of resources; at most 12 codes per place)
    wanted: list[QuotaKey] = []
    for count in counts:
        if count.quota is None:
            continue
        _type, account_id, region, _native = split_node_id(count.target_id)
        service, code, default = count.quota
        wanted.append((account_id, str(region), service, code, default))
    quota_keys = sorted(set(wanted))
    due: list[tuple[tuple[int, datetime, str, str, str], QuotaKey]] = []
    for qkey in quota_keys:
        account_id, region, _service, code, _default = qkey
        last = _last_slot(at, quota_slot(account_id, region, code))
        got = _prev_quota(prev, (account_id, region, code), at)
        if got is None:
            is_due = True  # never read (front)
        elif got.value.reason is not None:
            is_due = (at - got.read_at).total_seconds() >= budget.quota_retry_s
        else:
            is_due = got.read_at < last
        if is_due:
            due.append(
                ((0 if got is None else 1, last, account_id, region, code), qkey)
            )
    due.sort()
    room = math.floor((budget_s - planned_s) / (2 * budget.c_quota_s))
    lowest, highest = budget.quota_keys
    quota_read = tuple(
        qkey for _o, qkey in due[: min(len(due), max(lowest, min(highest, room)))]
    )

    # Execution order (plan §6.1): short group (place, read, batch), then quotas (in turn
    # order), then the long-cell slice (place, read, batch)
    long_needs: dict[MeasureKey, set[_Read]] = {}
    for c in long_slice:
        spec = specs[(c.target_id, c.measure)]
        long_needs.setdefault((c.target_id, c.measure), set()).add(
            _reads_for(c.minutes, spec.min_step, rung.week_step)[0]
        )
    units = (
        _pack(specs, {k: {_short_read(specs[k])} for k in included}, PHASE_SHORT)
        + tuple(WorkUnit(PHASE_QUOTA, q[0], q[1], quota=q) for q in quota_read)
        + _pack(specs, long_needs, PHASE_LONG)
    )
    return CyclePlan(
        level=rung.level,
        round_cycles=rung.rounds,
        week_step=rung.week_step,
        budget_s=budget_s,
        monitor_s=monitor_s,
        planned_s=planned_s,
        planned_points=short.points() + long.points() / rung.rounds,
        planned_calls=short.calls() + long.calls() / rung.rounds,
        included=included,
        excluded=excluded,
        long_slice=long_slice,
        long_total=len(cells),
        quota_due=len(due),
        quota_read=quota_read,
        units=units,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Assembly
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class CycleStats:
    """Counts for logs only (not written to the document; no account or resource IDs).

    Used by the CLI summary line and the state function's cycle line (PR-4).
    """

    plan: CyclePlan
    refreshed_long: int  # long cells newly computed in this slice
    pending: int  # windows still computing
    over_budget: int  # measurements excluded as over budget
    refresh_unread: int  # previous value, not recomputed (carried + read failed now)
    window_unread: int  # only this window unread (slice read failed, nothing carried)
    quota_read: int  # quota keys read this time
    quota_failed: int  # of those, keys that failed (with a reason)
    quota_pending: int  # keys never read yet (checking account quota)
    # Time safety net (PR-4, ADR 0011 D12): cut point k = finished units; windows (short
    # windows, this slice's long cells) and quota keys not done because of the deadline
    done_units: int = 0
    timed_out: int = 0
    quota_cut: int = 0


@dataclass(frozen=True, slots=True)
class UtilizationResult:
    """Store usage and utilization results for the observation document.

    items: Measurements by target and calculation results by time window
    warnings: Metric query warnings
    """

    items: list[dict[str, Any]]
    plan_doc: dict[str, Any]  # top-level `utilization_plan` (1.19.0, deterministic)
    stats: CycleStats | None  # absent on a usage-stage defect (`failed_utilization`)
    warnings: tuple[str, ...] = ()
    # Maximum points held at once (before folding; E10 counter, not written to the document).
    # If a measurement's series fit within cap, at most two batches.
    held_points_max: int = 0
    # Exception type name of a usage-stage defect (`failed_utilization`; for logs; the document
    # carries the same name in each measurement's `unread.message`)
    failure: str | None = None


def _measure_doc(
    measure: str,
    kind: str,
    unit: str,
    limit: float | None,
    source: str | None,
    *,
    quota_code: str | None = None,
    limit_reason: Reason | None = None,
    limit_scope: str | None = None,
    part: str | None = None,
    total_unit: str | None = None,
    includes: str | None = None,
    limit_pending: bool = False,
    limit_read_at: str | None = None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "measure": measure,
        "kind": kind,
        "unit": unit,
        "limit": None
        if limit is None
        else (int(limit) if float(limit).is_integer() else limit),
        "limit_source": source if limit is not None else None,
    }
    if quota_code and source in ("account_quota", "default_quota"):
        doc["quota_code"] = quota_code
        # 1.19.0: a key not read yet = "checking account quota" (divided by the documented
        # default); a read (or carried) key = the time of the observation that read it (D11)
        if limit_pending:
            doc["limit_pending"] = True
        elif limit_read_at is not None:
            doc["limit_read_at"] = limit_read_at
    if limit_reason is not None and source == "default_quota":
        doc["limit_reason"] = limit_reason.to_dict()
    if limit_scope and limit is not None:
        doc["limit_scope"] = limit_scope
    if part:
        doc["part"] = part
    if total_unit:
        doc["total_unit"] = total_unit
    if includes:
        doc["includes"] = includes
    return doc


def _finish_at(units: tuple[WorkUnit, ...]) -> dict[tuple[MeasureKey, _Read], int]:
    """Map (measurement, read) to the index of the unit that completes that read's series.

    Compared against the cut point k (PR-4).
    """
    out: dict[tuple[MeasureKey, _Read], int] = {}
    for k, unit in enumerate(units):
        if unit.read is not None:
            for m in unit.done:
                out[(m, unit.read)] = k
    return out


def _folded(
    executed: _Executed,
    spec: RateSpec,
    read: _Read,
    end: datetime,
    week_step: int,
    finish_at: dict[tuple[MeasureKey, _Read], int] | None = None,
) -> dict[int, dict[str, Any] | Reason] | None:
    """Return the folded result, or `None` if the deadline stopped that read (after the cut
    point; not a defect).
    """
    key = ((spec.target_id, spec.measure), read)
    done = executed.folded.get(key)
    if done is not None:
        return done
    if finish_at is not None and finish_at.get(key, -1) >= executed.done:
        return None
    if any(cell.series for cell in spec.cells):
        # A planned read with no result: an executor defect (do not swallow it)
        raise RuntimeError(f"사용량 실행 결과가 없다: {spec.measure} {read}")
    # A measurement with no series (builders never make one): fold an empty read, as the old
    # code did
    return _fold_read(spec, read, _Fetched(), end, week_step)


def _carried(carry: _Carry) -> dict[str, Any]:
    """Carry the previous document's row as is (same `computed_at`, so its age shows).

    The previous-value marker belongs to **this** attempt, so it is not copied.
    """
    return _ordered({k: v for k, v in carry.row.items() if k != "refresh_unread"})


def _count_measures(
    counts: list[CountSpec],
    prev: _Previous,
    read_now: dict[tuple[str, str, str], QuotaValue],
    quota_cut: set[tuple[str, str, str]],
    at: str,
    end: datetime,
    measures: dict[str, list[dict[str, Any]]],
) -> set[tuple[str, str, str]]:
    """Build count measurements.

    The limit is read this time, carried, (for a cut-off turn) the default limit + deadline
    reason, or being checked. Return the set of keys never read yet.
    """
    quota_pending: set[tuple[str, str, str]] = set()
    for spec in counts:
        limit, source, code, reason = spec.limit, spec.limit_source, None, None
        pending_limit, read_at = False, None
        if spec.quota is not None:
            _type, account_id, region, _native = split_node_id(spec.target_id)
            _service, qcode, default = spec.quota
            qkey = (account_id, str(region), qcode)
            got_quota = read_now.get(qkey)
            earlier = _prev_quota(prev, qkey, end)
            if got_quota is not None:
                value, read_at = got_quota, at
            elif earlier is not None:
                value, read_at = earlier.value, earlier.read_text
            elif qkey in quota_cut:
                value = QuotaValue(float(default), "default_quota", DEADLINE_REASON)
            else:
                # Never read yet: documented default + "checking account quota" (D11; "default
                # limit" alone would mislead about an account with a raised quota)
                value, pending_limit = QuotaValue(float(default), "default_quota"), True
                quota_pending.add(qkey)
            limit, source, code, reason = value.limit, value.source, qcode, value.reason
        doc = _measure_doc(
            spec.measure,
            "count",
            "count",
            limit,
            source,
            quota_code=code,
            limit_reason=reason,
            limit_scope=spec.limit_scope,
            part=spec.part,
            limit_pending=pending_limit,
            limit_read_at=read_at,
        )
        if spec.unread is not None:
            doc["unread"] = spec.unread.to_dict()
        else:
            doc["now"] = {"used": int(spec.used or 0)}
        measures.setdefault(spec.target_id, []).append(doc)
    return quota_pending


def _assemble(
    plan: CyclePlan,
    rates: list[RateSpec],
    counts: list[CountSpec],
    prev: _Previous,
    executed: _Executed,
    at: str,
    end: datetime,
    budget: Budget,
) -> tuple[list[dict[str, Any]], CycleStats]:
    """Assemble the measurements. Each window is one of four (observation 1.19.0: computed,
    computing, over budget, this window unread); limits are read, carried, or being checked
    (plan §6.1 window decision table).

    A measurement-level `unread` means the measurement's **short read** failed with an API error
    (today's rule as is; no windows). Note: a long-cell read failure stops at that cell: with a
    carried value, that value + `refresh_unread`; without one, `unread` on that window only.
    Applying today's measurement-level rule would, now that long cells are read 1/12 per cycle,
    make even the short windows of measurements in the slice flicker as "?" (12 times as many
    cycles hit a failure; D9).
    """
    excluded = set(plan.excluded)
    in_slice = {c.cell for c in plan.long_slice}
    finish_at = _finish_at(plan.units)
    deadline_row = DEADLINE_REASON.to_dict()
    refreshed = pending = refresh = window_unread = timed_out = 0
    measures: dict[str, list[dict[str, Any]]] = {}
    for spec in rates:
        key = (spec.target_id, spec.measure)
        doc = _measure_doc(
            spec.measure,
            spec.kind,
            spec.unit,
            spec.limit,
            spec.limit_source,
            limit_scope=spec.limit_scope,
            total_unit=spec.total_unit,
            includes=spec.includes,
        )
        windows: list[dict[str, Any]] = []
        if key in excluded:
            # Excluded at d: short windows = over budget; long windows = the carried value if
            # any (its age grows), otherwise over budget
            for minutes, _step in WINDOWS:
                carry = (
                    _carry_of(prev, (*key, minutes), end, budget)
                    if minutes in LONG_MINUTES
                    else None
                )
                windows.append(
                    _carried(carry)
                    if carry is not None
                    else {"minutes": minutes, "over_budget": True}
                )
            doc["windows"] = windows
            measures.setdefault(spec.target_id, []).append(doc)
            continue
        got_short = _folded(
            executed, spec, _short_read(spec), end, plan.week_step, finish_at
        )
        if got_short is None:
            # The time safety net cut in the short group: each window is "not checked, out of
            # time" (not measurement-level; long cells proceed below as usual; D12)
            windows = [
                {"minutes": minutes, "unread": dict(deadline_row)}
                for minutes in SHORT_ORDER
            ]
            timed_out += len(windows)
        else:
            short = [got_short[minutes] for minutes in SHORT_ORDER]
            failed = next((r for r in short if isinstance(r, Reason)), None)
            if failed is not None:
                doc["unread"] = failed.to_dict()
                measures.setdefault(spec.target_id, []).append(doc)
                continue
            windows = [_ordered(row) for row in short if not isinstance(row, Reason)]
        for minutes in LONG_ORDER:
            cell = (spec.target_id, spec.measure, minutes)
            carry = _carry_of(prev, cell, end, budget)
            if cell not in in_slice:
                # Outside the slice: the carried value if any, otherwise "computing" (no value;
                # neither 0 nor "?")
                if carry is not None:
                    windows.append(_carried(carry))
                else:
                    windows.append({"minutes": minutes, "pending": True})
                    pending += 1
                continue
            read, step = _reads_for(minutes, spec.min_step, plan.week_step)
            got_read = _folded(executed, spec, read, end, plan.week_step, finish_at)
            if got_read is None:
                # In this slice but cut by the time safety net: the carried value + "previous
                #   value, could not recompute" if any, otherwise "out of time". Note: not
                #   "computing"; on an install that is cut every cycle the cell would stay
                #   "computing" forever with no "!" shown (D9, D12)
                if carry is not None:
                    windows.append(
                        {**_carried(carry), "refresh_unread": dict(deadline_row)}
                    )
                    refresh += 1
                else:
                    windows.append({"minutes": minutes, "unread": dict(deadline_row)})
                timed_out += 1
                continue
            got = got_read[minutes]
            if isinstance(got, Reason):
                # A read failure in this slice: stop at that cell (short windows are unchanged)
                if carry is not None:
                    windows.append({**_carried(carry), "refresh_unread": got.to_dict()})
                    refresh += 1
                else:
                    windows.append({"minutes": minutes, "unread": got.to_dict()})
                    window_unread += 1
                continue
            row = dict(got)
            # Mark 1 week when the level made it 5 minutes (D10 b). EC2's 5 minutes is its
            # normal step, so no mark (that step is the same at this level and normally)
            if minutes == WEEK_MINUTES and step > _reads_for(minutes, spec.min_step)[1]:
                row["coarsened"] = True
            windows.append(_ordered(row))
            refreshed += 1
        doc["windows"] = windows
        measures.setdefault(spec.target_id, []).append(doc)

    read_now = executed.quotas
    # Keys whose turn was this cycle but fell after the cut point (D11: carried if there is a
    # carried value, otherwise documented default + deadline reason -> "!", not "checking")
    quota_cut = {
        (unit.quota[0], unit.quota[1], unit.quota[3])
        for k, unit in enumerate(plan.units)
        if unit.quota is not None and k >= executed.done
    }
    quota_pending = _count_measures(
        counts, prev, read_now, quota_cut, at, end, measures
    )

    items = [
        {"target_id": target, "measures": sorted(ms, key=lambda m: m["measure"])}
        for target, ms in sorted(measures.items())
    ]
    stats = CycleStats(
        plan=plan,
        refreshed_long=refreshed,
        pending=pending,
        over_budget=len(plan.excluded),
        refresh_unread=refresh,
        window_unread=window_unread,
        quota_read=len(read_now),
        quota_failed=sum(1 for v in read_now.values() if v.reason is not None),
        quota_pending=len(quota_pending),
        done_units=executed.done,
        timed_out=timed_out,
        quota_cut=len(quota_cut),
    )
    return items, stats


def plan_document(plan: CyclePlan) -> dict[str, Any]:
    """Build the document's top-level `utilization_plan` (observation 1.19.0, ADR 0006 O14).

    Level, cycles per round, and that cycle's usage budget (seconds). All deterministic.
    """
    return {
        "level": plan.level,
        "round_cycles": plan.round_cycles,
        "budget_seconds": round(plan.budget_s, 3),
    }


def compute_utilization(
    topology: dict[str, Any],
    snapshot: Snapshot | None,
    *,
    metric_factory: Any,
    quota_factory: Any,
    at: str,
    previous: dict[str, Any] | None = None,
    install: Install = DEFAULT_INSTALL,
    monitor_s: float | None = None,
    budget: Budget = BUDGET,
    deadline: Deadline | None = None,
    timer: PhaseTimer | None = None,
) -> UtilizationResult:
    """Query metrics and quotas and build the observation document's `utilization` array and
    `utilization_plan`.

    topology: Topology JSON for resource configuration and limit calculations
    snapshot: Current usage data (for example, available subnet IP addresses)
    metric_factory, quota_factory: `(account, region, service) -> client`
    at: Observation time, the end of the metric windows
    previous: Previous observation document (`--previous`), the material for carrying long
        cells and quotas. Without it this is the first cycle (only the long-cell slice is
        computed; the rest is "computing").
    install: Install values (timeout, memory; inputs to the budget)
    monitor_s: Estimated monitoring time in the same cycle (if absent, counted with layer 1
        only; `monitor_estimate`)
    budget: Plan coefficients (code constants; only tests change them)
    deadline: Time safety net (PR-4, ADR 0011 D12). Without it nothing is cut (same input, same
        bytes). With it, each unit asks first and everything stops at the first unit that
        lacks time; the document is built from what finished (short windows and this slice's
        long cells = "out of time" or carried + "previous value"; quotas = carried, or default
        limit + deadline reason).
    timer: Per-phase timings (logs and `--stats-out` only; outside the document)
    """
    end = _parse_at(at)
    prev = _previous_index(previous)
    rates = plan_rates(topology)
    counts = plan_counts(topology, snapshot)
    plan = _plan(
        rates,
        counts,
        prev,
        end,
        monitor_s=(
            monitor_estimate(topology, metric=False, budget=budget)
            if monitor_s is None
            else monitor_s
        ),
        install=install,
        budget=budget,
    )
    specs = {(s.target_id, s.measure): s for s in rates}
    executed = _execute(
        plan.units,
        specs,
        metric_factory,
        quota_factory,
        end,
        plan.week_step,
        deadline=deadline,
        timer=timer,
    )
    items, stats = _assemble(plan, rates, counts, prev, executed, at, end, budget)
    return UtilizationResult(
        items=items,
        plan_doc=plan_document(plan),
        stats=stats,
        warnings=tuple(executed.fetched.warnings),
        held_points_max=executed.held_max,
    )


# Reason API for a usage-stage defect (observation 1.19.0 item 12, ADR 0011 D12). Not an AWS
# API (the screen shows "usage could not be calculated (tool problem)"; U11)
UTILIZATION_FAIL_API = "nettopo:utilization"


def failed_utilization(
    topology: dict[str, Any],
    snapshot: Snapshot | None,
    *,
    at: str,
    error: BaseException,
    previous: dict[str, Any] | None = None,
    install: Install = DEFAULT_INSTALL,
    monitor_s: float | None = None,
    budget: Budget = BUDGET,
) -> UtilizationResult:
    """Turn a usage-stage defect into "usage could not be calculated" (ADR 0011 D12,
    observation 1.19.0 item 12, plan §6.3). **Monitoring is still published** (decision 3).

    If the plan can be made: each rate and events measurement gets a measurement-level
    `unread {api_error, nettopo:utilization, message = exception type name}`; count measurements
    stay as they are (limits carried or being checked; values read this cycle were lost with the
    defect); `utilization_plan` = that plan's round and budget + `level = failed`.
    If even the plan fails (or assembling it fails again): `utilization: []` + `level = failed`.
    Note: this does not hide the defect. The caller (`cli`) logs a one-line usage-stage defect
    (development) message plus the stack, and the screen's "!" says "tool problem" prominently.
    Only the exception **type name** is written (the message may contain account or resource
    IDs).
    """
    reason = Reason("api_error", UTILIZATION_FAIL_API, type(error).__name__)
    monitor = (
        monitor_estimate(topology, metric=False, budget=budget)
        if monitor_s is None
        else monitor_s
    )
    bare = {
        "level": "failed",
        "round_cycles": budget.round_cycles,
        "budget_seconds": round(max(0.0, budget.target_s(install) - monitor), 3),
    }
    try:
        end = _parse_at(at)
        prev = _previous_index(previous)
        rates = plan_rates(topology)
        counts = plan_counts(topology, snapshot)
        plan = _plan(
            rates, counts, prev, end, monitor_s=monitor, install=install, budget=budget
        )
    except Exception:  # noqa: BLE001 — even the plan failed -> empty array (item 12, 2nd form)
        return UtilizationResult(
            items=[], plan_doc=bare, stats=None, failure=type(error).__name__
        )
    plan_doc = {**plan_document(plan), "level": "failed"}
    try:
        measures: dict[str, list[dict[str, Any]]] = {}
        for spec in rates:
            doc = _measure_doc(
                spec.measure,
                spec.kind,
                spec.unit,
                spec.limit,
                spec.limit_source,
                limit_scope=spec.limit_scope,
                total_unit=spec.total_unit,
                includes=spec.includes,
            )
            doc["unread"] = reason.to_dict()
            measures.setdefault(spec.target_id, []).append(doc)
        _count_measures(counts, prev, {}, set(), at, end, measures)
        items = [
            {"target_id": target, "measures": sorted(ms, key=lambda m: m["measure"])}
            for target, ms in sorted(measures.items())
        ]
    except Exception:  # noqa: BLE001 — assembly failed again -> empty array
        items = []
    return UtilizationResult(
        items=items, plan_doc=plan_doc, stats=None, failure=type(error).__name__
    )


# ─── Carry usage across turning it off and on (D13, user approval 2026-12-02)
#
# Note: a document from a cycle with usage off has no usage (`observe.build_observation` writes
#    `layers.utilization` and `utilization` only when it is on). If the only carry-over material
#    were the previous document, then after pausing only usage with monitoring on, the first
#    cycle after turning it back on would show 1 week, 1 month, and 3 months all "computing" as
#    if enabled for the first time (a pause with monitoring off too published nothing, so it
#    carried over; the same pause behaved differently depending on how it was turned off). So
#    the "last good usage document" kept by the state function (`--utilization-previous`; kept
#    on on-to-off cycles and on usage-stage defect cycles, D13-2) is taken as a second source.
#    The 24-hour, valueless-window, future-value, and quota daily-slot rules still apply
#    (`_carry_of`, `_previous_index`, `_prev_quota`), so the result is byte-identical to a pause
#    with monitoring off too.


def has_utilization(doc: dict[str, Any] | None) -> bool:
    """Return whether the observation document carries usage.

    The engine writes `layers.utilization = true` only when usage is on (the key is absent when
    it is off).
    """
    layers = (doc or {}).get("layers")
    return isinstance(layers, dict) and layers.get("utilization") is True


def usage_failed(doc: dict[str, Any] | None) -> bool:
    """Return whether the document's usage stage ended in a defect
    (`utilization_plan.level = failed`, D13-2).

    Such a document carries no long windows for rate measurements (`failed_utilization`).
    """
    plan = (doc or {}).get("utilization_plan")
    return isinstance(plan, dict) and plan.get("level") == "failed"


def _good_usage(doc: dict[str, Any] | None) -> bool:
    """Return whether the document is preferred carry-over material (D13-2): it carries usage
    and its usage stage did not end in a defect.
    """
    return has_utilization(doc) and not usage_failed(doc)


def usage_part(doc: dict[str, Any]) -> dict[str, Any]:
    """Keep only the part read as carry-over material: observation time, layers, usage, and the
    usage plan (exactly the keys `_previous_index` and `carry_source` read).

    Note: the kept copy is a whole document (tens of MB at scale). Keep only this part as soon
    as it is read, so the re-enable cycle does not hold **both** the previous document (history)
    and the copy in full. That cycle's memory is then the same as a normal enabled cycle (one
    previous document and its usage). The plan (`utilization_plan`) is kept so a defect
    document received as the copy is still recognized as a defect (D13-2).
    """
    run = doc.get("run")
    return {
        "run": {"observed_at": run.get("observed_at")} if isinstance(run, dict) else {},
        "layers": doc.get("layers"),
        "utilization": doc.get("utilization"),
        "utilization_plan": doc.get("utilization_plan"),
    }


def _newest(
    previous: dict[str, Any] | None,
    kept: dict[str, Any] | None,
    usable: Callable[[dict[str, Any] | None], bool],
) -> dict[str, Any] | None:
    """Return the `usable` document with the later observation.

    On a tie, the previous document; an unreadable time counts as earliest. The key is the
    document's `run.observed_at` (not the clock).
    """
    chosen: dict[str, Any] | None = None
    chosen_at = _EPOCH
    for doc in (previous, kept):
        if not usable(doc):
            continue
        run = (doc or {}).get("run")
        at = _maybe_at(run.get("observed_at") if isinstance(run, dict) else None)
        moment = _EPOCH if at is None else at
        if chosen is None or moment > chosen_at:
            chosen, chosen_at = doc, moment
    return chosen


def carry_source(
    previous: dict[str, Any] | None, kept: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Choose the material for carrying long cells and quotas (D9, D11, D13, D13-2).

    The **last good usage document** (the later observation among those that carry usage and
    are not defects; on a tie, the previous document); otherwise the later of the documents that
    carry usage; if neither, `None` (first enable).

    `previous` = the previous document (`--previous`; still the only input for history);
    `kept` = the last good usage document kept by the state function (`--utilization-previous`).
    Note: a document without usage is not material; picking a later usage-off document would
    break the carry-over (the defect D13 fixes). Note: a defect document (`level = failed`) is
    not chosen when a good one exists; it carries no long windows for rate measurements, so
    choosing it for being later would restart the next cycle at "computing" (D13-2). A defect
    document is used only when there is no good one; it still carries quota read times (today's
    behaviour).
    """
    good = _newest(previous, kept, _good_usage)
    return good if good is not None else _newest(previous, kept, has_utilization)
