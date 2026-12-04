"""Query CloudWatch metrics and aggregate traffic evidence by target.

Probe defines namespaces, dimensions, and metrics. MetricRef defines
statistics and aggregation. Distinguish query failures and missing data
points from observed zero values.

This is the layer-2 (metrics) adapter and implements the flow verdict of
ADR 0008 (D2 fixed metric table, D3 blocking signals, D6 verdict window).
ADR 0008 revised the layer-2 column of ADR 0006 O7. The four changes:

1. The window is 900 seconds (D6, user decision 2026-09-24) and the verdict
   covers the whole window: counters use the window sum, rates and gauges
   the window maximum, state and health the window minimum or maximum. The
   old verdict used the last point with a value, and on a real account it
   produced 8 live/up round trips (it dropped at 04:18:02 and came back
   8 seconds later; traffic had not vanished, the verdict only looked at
   the last bucket).
2. One target has several metrics with four roles: flow (throughput),
   drop (discarded), health (target health) and state (segment state). The
   role makes the verdict, never the metric name.
3. Edges also get layer 2 (D8, a revision of ADR 0006 O7 rule 1), but only
   from metrics whose dimension combination identifies the segment. Copying
   a node metric onto an edge is still forbidden (that is the abandoned
   end-to-end inference).
4. Layer 2 may emit down (D3). The old header said layer 2 only produces
   live, because ALB 5XX can be an application error. That is still true,
   so blocking is claimed only when throughput is 0. When throughput is
   above 0 the verdict is live even with drops (D3: drops above 0 do not
   deny flow).

Dimension combinations are measured facts. "The metric name exists" and "it
is published with that dimension combination" are different facts, and a
wrong combination returns an empty array instead of an error, which is
byte-identical to "no flow" (ADR 0006 O7-1, pitfall 1). Every combination in
the tables below was confirmed as published in the dev account with
cloudwatch:list-metrics (free) on 2026-09-24. Re-measure the same way when
changing a combination.

The window end is the snapshot time, not the wall clock (invariant 2:
collect.utc_now() is the only wall-clock exception, and reading the clock
again here would make two exceptions).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from .deadline import DEADLINE_REASON, Deadline, DeadlineReached, open_step
from .model import Reason, Snapshot
from .services.base import classify

METRIC_API = "cloudwatch:GetMetricData"

# period is fixed at 60 (approved 2026-09-23). The window is 900 (ADR 0008
# D6): a 15 minute window at 1 minute resolution gives 15 datapoints per
# metric. A shorter window leaves the latest part empty because of publish
# delay (PrivateLink 246 s, O7-1); a longer one answers "did it flow
# recently" instead of "is it flowing now".
PERIOD_SECONDS = 60
WINDOW_SECONDS = 900

# Queries per GetMetricData call (one query = one metric x one target). The
# AWS limits are 500 queries and MaxDatapoints 100,800; at 15 datapoints per
# query, 100 queries need 1,500, which leaves plenty of room.
QUERIES_PER_CALL = 100

# Four roles. The verdict is made by role. Branching on metric names would
# split the verdict code with every new service, and each call site would
# interpret "is this name throughput or drop" differently.
ROLE_FLOW = "flow"
ROLE_DROP = "drop"
ROLE_HEALTH = "health"
ROLE_STATE = "state"

# Three ways to fold the window. The statistic (Stat) and the fold are
# choices at different layers: Stat folds inside one 1 minute bucket,
# aggregate folds the 15 buckets. max on a counter sees only the busiest
# minute; sum on a rate gives a meaningless sum of bits per second per
# minute (ADR 0008 D2 statistic rule).
AGG_SUM = "sum"
AGG_MAX = "max"
AGG_MIN = "min"

# Four publish rules (ADR 0009 D3). Only REPORT_ALWAYS may state "there was
# no flow in this window". For the other three, datapoints are not sent at
# all when the value is 0, so seeing 0 means "not observable with that
# metric", not "no flow". Showing both in the same color would make the
# screen assert "no traffic" while some cases were only a quiet metric
# (ADR 0009 item 4).
REPORT_ALWAYS = "always"
REPORT_NONZERO_ONLY = "nonzero_only"
# Published only when a precondition holds (registered targets, feature
# enabled), so absence means "precondition not met", not "blocked".
REPORT_CONDITIONAL = "conditional"
# The AWS documentation does not state when this metric is published.
# Writing nonzero_only would claim a fact we did not confirm (same rule as
# ADR 0009 D2: do not record unknown as off). The verdict treats it exactly
# like nonzero_only, as not qualified. Remove this value once the
# documentation is confirmed.
REPORT_UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class MetricRef:
    """Define metric statistics and aggregation rules for traffic
    evaluation.

    name: CloudWatch metric name
    statistic: API statistic (for example, Sum or Maximum)
    aggregate: How to combine values in the queried interval (sum, min,
        max)
    role: Role in traffic, drop, state, or health evaluation
    reporting: Whether the metric reports continuously or only when
        nonzero
    blocking: Whether drop or error values can establish blocking
    arrival_only: Whether the metric shows arrivals without confirming
        passage
    empty_is_zero: Whether a completed empty query is treated as zero

    role is the meaning in the verdict and aggregate is how the window is
    folded. reporting is when AWS publishes the metric, a fact at a
    different layer than the fold: no fold can create datapoints that never
    arrived (ADR 0009 D3).

    blocking (drop only): whether the metric is a blocking signal of
    ADR 0008 D3. Having the drop role and being entitled to say "blocked"
    are different facts. NAT PacketsDropCount drops 49 packets in the first
    3 minutes of a freshly created healthy NAT (lab A1 measurement); using
    it as blocking would paint every NAT younger than 15 minutes red. So
    that metric stays badge-only and is excluded from blocking evidence. As
    with roles, the verdict reads only the declaration, never the name.

    arrival_only (flow only): whether the metric counts only arrivals
    (ADR 0008 correction 1-2). TGW BytesIn counts "entered the TGW", not
    "crossed it": in the lab BytesIn was 420 while all of it was dropped
    into a blackhole (correction 1). Such a metric cannot prove flow alone;
    it becomes flow only when the blocking drops are measured and are 0
    (_fold). Forgetting this paints a blackhole segment green.

    empty_is_zero (flow only): whether an empty response is read as
    "measured and 0" (user decision 2026-10-21). reporting is when AWS
    publishes (a fact); this flag is how we read an empty response (an
    interpretation); the two layers are kept in separate values. When true:
    if the call succeeded (StatusCode Complete for that query) and the
    window has 0 points, the metric counts as measured at 0
    (Reading.zero_filled), so the verdict is up (no flow, datapoints 0).
    Unreadable cases (call denied, query Forbidden, missing response) stay
    partial and unconfirmed (invariant 4). Currently true for ALB
    ProcessedBytes (node and placement edge) and BytesProcessed of accepted
    endpoints (node and subnet segment, ACCEPTED_ENDPOINT_PROBES, chosen by
    state); see the empty response table below. Utilization
    (utilization.py) treats the same empty response as "no value": "is it
    flowing now" may report ALB silence as "not flowing", but "how full is
    it" cannot invent 0%.
    """

    name: str
    statistic: str
    aggregate: str
    role: str
    reporting: str
    blocking: bool = False
    arrival_only: bool = False
    empty_is_zero: bool = False


def _flow(
    name: str,
    *,
    reporting: str,
    statistic: str = "Sum",
    aggregate: str = AGG_SUM,
    arrival_only: bool = False,
    empty_is_zero: bool = False,
) -> MetricRef:
    """Throughput. The default is a counter (Sum and window sum); callers
    pass Average with max for gauges.

    reporting has no default. The publish rule of a throughput metric
    decides whether 0 may be read as "no flow", so a default would let
    someone add a metric without checking, and that gap shows up on screen
    as a false assertion (ADR 0009 item 4).
    """
    return MetricRef(
        name,
        statistic,
        aggregate,
        ROLE_FLOW,
        reporting,
        arrival_only=arrival_only,
        empty_is_zero=empty_is_zero,
    )


def _drop(name: str, *, reporting: str, blocking: bool) -> MetricRef:
    """Discarded amount. A counter: a window sum above 0 means "there were
    drops in this window".

    blocking also has no default (same reason as reporting). "There were
    drops" and "it may be called blocked" are different claims, and a
    default would let someone add a metric without reading the ADR 0008 D3
    table. A True default paints healthy segments red; a False default
    silently swallows real blocking. test_metrics.py checks this value
    against the D3 table.
    """
    return MetricRef(name, "Sum", AGG_SUM, ROLE_DROP, reporting, blocking)


def _health(name: str, *, reporting: str = REPORT_CONDITIONAL) -> MetricRef:
    """Healthy target count. Minimum with the window minimum: one bucket at
    0 means the window had a period with no healthy target.

    The conditional default: this family is published only when targets are
    registered (ADR 0009 D3 corollary). Reading absence as unhealthy would
    paint a load balancer with no targets red, which is why the verdict
    also requires measured (_fold).
    """
    return MetricRef(name, "Minimum", AGG_MIN, ROLE_HEALTH, reporting)


def _state(name: str, *, reporting: str = REPORT_ALWAYS) -> MetricRef:
    """Segment state (1 = up). Maximum with the window maximum: only a whole
    window at 0 counts as blocked.

    Writing down when a single bucket is 0 would turn every maintenance or
    reconvergence into a red line (the same family as the D6 flicker).
    "It dropped once" belongs to history; this says "is it blocked now".

    The always default: for a state metric, a value of 0 is itself the fact,
    so it only means something if published (if TunnelState were not sent
    at 0, nobody would see the tunnel go down). Confirm with the
    documentation in the PR that actually adds the metric, and change it
    here if it differs.
    """
    return MetricRef(name, "Maximum", AGG_MAX, ROLE_STATE, reporting)


@dataclass(frozen=True, slots=True)
class Probe:
    """Define CloudWatch metrics to query for a resource or
    relationship.

    key: Name identifying the query rules
    namespace: CloudWatch namespace
    dimensions: Dimension names, paired with values in order
    metrics: Metrics and aggregation rules to query

    Dimension names are code constants here (O7-1 decision). They are not
    found with ListMetrics: all dimension values come from layer-1
    Describe responses, so no discovery is needed, and "ListMetrics is not
    a product path" (docs/required-permissions.md section 1-2) still holds.
    engine/tests/test_metrics.py parses ADR 0008 and enforces agreement
    with its D2 table.
    """

    key: str
    namespace: str
    dimensions: tuple[str, ...]
    metrics: tuple[MetricRef, ...]


# -----------------------------------------------------------------------------
# Basis for reporting= (AWS documentation checked directly 2026-09-25,
# ADR 0009 D3)
#
# Never guess this value. It decides whether "quiet" may be read as "no
# flow", and a wrong value makes the screen assert something false
# (ADR 0009 item 4). When adding a metric, find its "Reporting criteria"
# sentence and record it below; if there is none, unknown is the answer.
#
# | Namespace | Publish rule stated by the docs | Value |
# |---|---|---|
# | AWS/TransitGateway | "All metrics are always reported. Their values are dependent on the traffic through the transit gateway." (also in the attachment section) | always |
# | AWS/PrivateLinkEndpoints | "Reporting criteria: The endpoint received traffic during the one-minute period." | nonzero_only |
# | AWS/ApplicationELB ProcessedBytes | "Reporting criteria: There is a nonzero value" | nonzero_only |
# | AWS/ApplicationELB RequestCount | "Reporting criteria: Reported if there are registered targets." | conditional |
# | AWS/NetworkELB throughput and reject (4 metrics) | The docs contradict themselves (below); real-account measurement sided with the table | always |
# | AWS/NATGateway PacketsDropCount | No publish rule sentence at all (0 hits for "Reporting criteria" on the NAT page); measured to publish 0 | always |
# | AWS/NATGateway bytes (2 metrics) | No docs; settled by lab A1 (a NAT with no traffic published 0 in 72 of 73 minutes) | always |
# | AWS/NATGateway ErrorPortAllocation | No docs; measured 36 to 37 points in 73 minutes at irregular intervals | unknown |
#
# The NLB contradiction: the metric table says "Reporting criteria: Always
# reported." for ActiveFlowCount, NewFlowCount, ProcessedBytes and
# RejectedFlowCount, while the header of the same page says ELB "reports
# metrics to CloudWatch only when requests are flowing through the load
# balancer ... the metric is not reported". The ALB page has the same
# header, and there the table ("There is a nonzero value") agrees with it,
# so the header is shared by ELB and only the NLB table differs. The docs
# cannot decide which is right, so a real account decided (table below):
# NLB publishes 0 values and ALB does not. The header is wrong for NLB.
#
# Real-account measurement 2026-09-25 (get_metric_data, dev account,
# 3 hour and 24 hour windows, period 60 s). Rule: points > 0 with at least
# one 0-valued point means the table wins (always); points == 0 means the
# header is right (nonzero_only). This table is the only basis for raising
# a value; do not raise one from the docs alone.
#
# | Target | Metric | 180 minute window | Verdict |
# |---|---|---|---|
# | 1 NLB | NewFlowCount | 179 points, all 0 | always |
# | 1 NLB | RejectedFlowCount | 179 points, all 0 | always |
# | 1 NLB | ProcessedBytes | 179 points, 157 zeros | always |
# | 1 NLB | ActiveFlowCount | 179 points, 86 zeros | always |
# | 1 NLB | HealthyHostCount | 0 points | stays conditional (no targets) |
# | same NLB with AZ dimension | throughput and reject (3) | 180 points, all 0 | always (same for placement probe) |
# | 1 ALB | ProcessedBytes | 9 points, no zeros | nonzero_only confirmed |
# | 1 ALB | RequestCount, HealthyHostCount | 0 points (throughput had 9) | conditional confirmed |
# | 1 NAT | PacketsDropCount | 180 points, then 1,440 in 24 h, all 0 | always |
# | 1 NAT | BytesInFromSource, BytesOutToDestination | 1,440 points, no zeros, minimum 5,669 | not measured |
# | lab NAT (no traffic) | BytesInFromSource, BytesOutToDestination | 72 each (73 minute window), all 0 | always |
# | same lab NAT, control | PacketsDropCount | 72 points, sum 49 (all in the first 3 minutes) | always reconfirmed |
# | same lab NAT, negative control | IdleTimeoutCount | 0 points (absent from list-metrics) | proves the test can discriminate |
#
# Promoted 2026-09-26 (lab A1, docs/verification-lab.md:141,148). The
# 24 hour measurement stayed unknown not because 0 is never published but
# because that NAT never had a quiet minute. A NAT with no routes, measured
# for 73 minutes, sent points in 72 minutes, all 0, so a quiet NAT may be
# reported as "no flow". The control in the same window returned a nonzero
# value (49), which rules out a wrong call or dimension, and a call that can
# return 0 points (negative control) returned 72, so the measurement can
# discriminate.
# The same measurement found a defect: the 49 drops all came in the first
# 3 minutes after the NAT was created while throughput in that window was 0.
# Applying "throughput 0 and drops > 0 = blocked" as is would mark every
# freshly created healthy NAT as blocked for 15 minutes. NAT drop counts are
# badge-only and not used for blocking (ADR 0008 measured correction 5,
# docs/verification-lab.md:153-159).
#
# -- Empty response reading by publish rule (flow verdict, user decision
#    2026-10-21, ADR 0006 O7 empty response reading) --
#
# How to read "the call succeeded but the 15 minute window has 0 points"
# per metric family. Unreadable cases (permissions, throttling, query
# Forbidden, missing response) are unconfirmed with a reason in every
# family (invariant 4); this table covers only successful empty responses.
#
# | Family | Empty response means | Basis |
# |---|---|---|
# | always (TGW, NLB, NAT bytes and drops) | suspect our own defect: unconfirmed with a "check dimension combination" reason | 0 values are published too (measured above) |
# | ALB ProcessedBytes (empty_is_zero) | measured 0, so up (no flow); the placement edge row stays | "There is a nonzero value" plus measurement (9 points, no zeros); user decision 2026-10-21: when the row vanished, history never recorded "flow stopped" |
# | ALB RequestCount (conditional) | unconfirmed (unchanged); ProcessedBytes makes the verdict | not sent without registered targets (absence = precondition not met) |
# | PrivateLinkEndpoints BytesProcessed of accepted (State available) interface endpoints (node and subnet segment) | measured 0, so up (no flow); the segment row stays (ACCEPTED_ENDPOINT_PROBES) | "The endpoint received traffic during the one-minute period", same shape as ALB; user decision 2026-10-21 (ADR 0006 O7-2a revision) |
# | same metric, not yet accepted or failed (pendingAcceptance, pending, failed, partial, no value; rejected and expired nodes are dropped by the structure) | unconfirmed (unchanged, no segment row); an endpoint that cannot receive traffic is never "no flow" | pending endpoints also have 0 points (ADR 0008 correction 4); layer 1 already marks the node down (observe.NODE_RULES) |
# | PrivateLinkEndpoints NewConnections, PacketsDropped | unconfirmed (unchanged, ADR 0009 D3); BytesProcessed makes the verdict; blocking only when drops were received | inventing 0 would make "drops measured at 0" false evidence |
# | unknown (NAT ErrorPortAllocation) | unconfirmed (unchanged) | publish rule unknown |
#
# Utilization (utilization.py) reads this differently: an empty window of a
# nonzero family is "no value" (no_points), not 0%.
# -----------------------------------------------------------------------------

# Node probes: "did this resource itself pass anything".
NODE_PROBES: dict[str, Probe] = {
    "nat_gateway": Probe(
        "nat_gateway",
        "AWS/NATGateway",
        ("NatGatewayId",),
        (
            # Promoted from unknown to always by lab A1 measurement
            # (2026-09-26, verification-lab.md:141,148).
            _flow("BytesOutToDestination", reporting=REPORT_ALWAYS),
            _flow("BytesInFromSource", reporting=REPORT_ALWAYS),
            # Badge-only (blocking=False, ADR 0008 D3 and measured correction
            # 5). Using this count for blocking makes a freshly created healthy
            # NAT red for 15 minutes: in lab A1 the 49 drops all came in the
            # first 3 minutes after creation while throughput in that window
            # was 0 (docs/verification-lab.md:143,153).
            _drop("PacketsDropCount", reporting=REPORT_ALWAYS, blocking=False),
            # The only NAT blocking signal is port exhaustion: it really cannot
            # open new connections (D3 table). unknown: lab A1 received only 36
            # to 37 points in 73 minutes at irregular intervals, so always would
            # be false, and 0 was seen published, so nonzero_only is wrong too.
            # The signal is used only when the value is above 0, so treating it
            # as not qualified does not weaken the verdict.
            _drop("ErrorPortAllocation", reporting=REPORT_UNKNOWN, blocking=True),
        ),
    ),
    "transit_gateway": Probe(
        "transit_gateway",
        "AWS/TransitGateway",
        ("TransitGateway",),
        (
            _flow("BytesIn", reporting=REPORT_ALWAYS, arrival_only=True),
            _flow("BytesOut", reporting=REPORT_ALWAYS),
            _drop("PacketDropCountBlackhole", reporting=REPORT_ALWAYS, blocking=True),
            # No-route drops must be measured on the card too (correction 1-2).
            # Measuring only blackhole drops would draw a TGW that discards
            # everything for lack of a route as "arrived > 0, blocking drops 0",
            # that is, as flowing.
            _drop("PacketDropCountNoRoute", reporting=REPORT_ALWAYS, blocking=True),
        ),
    ),
    # Note: a TGW attachment is both a node and a segment, so it uses the same series as the edge
    # probe below. Both are needed: the ADR 0006 §O7 node table promised `live`/`up`/`down` for
    # this type, and D8-1 says the same dimensions also identify a segment. Without the node
    # probe the screen shows the attachment box forever gray while the lines on both sides are
    # green (the same fact drawn two ways). The same series is not bought three times:
    # `_expand()` folds duplicate series into one.
    "transit_gateway_attachment": Probe(
        "transit_gateway_attachment",
        "AWS/TransitGateway",
        ("TransitGateway", "TransitGatewayAttachment"),
        (
            _flow("BytesIn", reporting=REPORT_ALWAYS, arrival_only=True),
            _flow("BytesOut", reporting=REPORT_ALWAYS),
            _drop("PacketDropCountBlackhole", reporting=REPORT_ALWAYS, blocking=True),
            _drop("PacketDropCountNoRoute", reporting=REPORT_ALWAYS, blocking=True),
        ),
    ),
    # The dimension names contain spaces, and all four must be set for the
    # combination to exist (O7-1 pitfall 2). Measured 2026-09-24: both this
    # 4-dimension combination and the one with Subnet Id added (5) are
    # published. The node (whole endpoint) uses 4; the segment (endpoint to
    # subnet) uses 5 (edge probe below).
    "vpc_endpoint": Probe(
        "vpc_endpoint",
        "AWS/PrivateLinkEndpoints",
        ("VPC Id", "VPC Endpoint Id", "Endpoint Type", "Service Name"),
        (
            _flow("BytesProcessed", reporting=REPORT_NONZERO_ONLY),
            _flow("NewConnections", reporting=REPORT_NONZERO_ONLY),
            _drop("PacketsDropped", reporting=REPORT_NONZERO_ONLY, blocking=True),
        ),
    ),
    "load_balancer:application": Probe(
        "load_balancer:application",
        "AWS/ApplicationELB",
        ("LoadBalancer",),
        (
            # empty_is_zero: a successful empty response means no flow (see
            # the empty response table above; user decision 2026-10-21).
            _flow("ProcessedBytes", reporting=REPORT_NONZERO_ONLY, empty_is_zero=True),
            _flow("RequestCount", reporting=REPORT_CONDITIONAL),
        ),
    ),
    "load_balancer:network": Probe(
        "load_balancer:network",
        "AWS/NetworkELB",
        ("LoadBalancer",),
        (
            _flow("ProcessedBytes", reporting=REPORT_ALWAYS),
            _flow("NewFlowCount", reporting=REPORT_ALWAYS),
            # A gauge. With Sum the same flow is added once per sample, giving
            # "3,600 flows per minute". Only presence of flow matters, so
            # Average with the window maximum is correct.
            _flow(
                "ActiveFlowCount",
                reporting=REPORT_ALWAYS,
                statistic="Average",
                aggregate=AGG_MAX,
            ),
            _drop("RejectedFlowCount", reporting=REPORT_ALWAYS, blocking=True),
        ),
    ),
}

# Edge probes: "did anything cross this segment". ADR 0008 D8 qualification:
# the dimension combination must identify the segment. So every probe here
# has at least 2 dimensions, one of which is the other side.
EDGE_PROBES: dict[str, Probe] = {
    # Attachment = the segment between a TGW and a VPC. Measured: the
    # TransitGateway + TransitGatewayAttachment combination publishes
    # BytesIn/Out and 5 drop metrics.
    "attachment": Probe(
        "attachment",
        "AWS/TransitGateway",
        ("TransitGateway", "TransitGatewayAttachment"),
        (
            _flow("BytesIn", reporting=REPORT_ALWAYS, arrival_only=True),
            _flow("BytesOut", reporting=REPORT_ALWAYS),
            _drop("PacketDropCountBlackhole", reporting=REPORT_ALWAYS, blocking=True),
            _drop("PacketDropCountNoRoute", reporting=REPORT_ALWAYS, blocking=True),
        ),
    ),
    # Endpoint to subnet. Measured correction 2026-09-24: the Subnet Id
    # dimension is published, so this segment is measured directly, not
    # deduced (the old "subnet bundle deduction" was dropped in D4).
    "endpoint_connection": Probe(
        "endpoint_connection",
        "AWS/PrivateLinkEndpoints",
        ("VPC Id", "VPC Endpoint Id", "Endpoint Type", "Service Name", "Subnet Id"),
        (
            _flow("BytesProcessed", reporting=REPORT_NONZERO_ONLY),
            _flow("NewConnections", reporting=REPORT_NONZERO_ONLY),
            _drop("PacketsDropped", reporting=REPORT_NONZERO_ONLY, blocking=True),
        ),
    ),
    # LB to subnet placement. AWS publishes no subnet dimension, only an AZ
    # dimension (measured: AvailabilityZone + LoadBalancer). A subnet belongs
    # to one AZ, so the query uses the AZ of the subnet. When the same LB has
    # two subnets in one AZ, both lines get the same value: that is the
    # finest resolution AWS knows, and splitting further would be invention
    # (invariant 3).
    "load_balancer_placement:application": Probe(
        "load_balancer_placement:application",
        "AWS/ApplicationELB",
        ("LoadBalancer", "AvailabilityZone"),
        (
            # empty_is_zero: before this fix, in an AZ without targets (where
            # RequestCount is not sent either) the row for this line vanished
            # entirely (observe._metric_only_edge: no measurement, no row), so
            # history never recorded "flow stopped". "Placement flow stopped"
            # appeared only in windows where RequestCount of that AZ sent 0
            # (QA B round 2 F5, 2026-10-16).
            _flow("ProcessedBytes", reporting=REPORT_NONZERO_ONLY, empty_is_zero=True),
            _flow("RequestCount", reporting=REPORT_CONDITIONAL),
        ),
    ),
    "load_balancer_placement:network": Probe(
        "load_balancer_placement:network",
        "AWS/NetworkELB",
        ("LoadBalancer", "AvailabilityZone"),
        (
            _flow("ProcessedBytes", reporting=REPORT_ALWAYS),
            _flow("NewFlowCount", reporting=REPORT_ALWAYS),
            _drop("RejectedFlowCount", reporting=REPORT_ALWAYS, blocking=True),
        ),
    ),
}

# Verdict probes for accepted endpoints (user decision 2026-10-21, ADR 0006
# O7-2a revision, empty response table above). Dimensions, metrics and
# publish rules are the constants above as they are (built from them, not
# copied: two copies of the dimension constants means only one gets fixed).
# The only difference is how BytesProcessed is read: a successful empty
# response counts as measured 0 (empty_is_zero). Not used before acceptance
# (pendingAcceptance and similar): such an endpoint also has 0 points
# (ADR 0008 correction 4), and reading that as "no flow" would make an
# endpoint that cannot receive traffic look quietly healthy. Selected in
# _endpoint_probe.
_ENDPOINT_ACCEPTED = "available"
_ENDPOINT_ZERO_FILLED = "BytesProcessed"


def _accepted_variant(probe: Probe) -> Probe:
    return replace(
        probe,
        metrics=tuple(
            replace(ref, empty_is_zero=True)
            if ref.name == _ENDPOINT_ZERO_FILLED
            else ref
            for ref in probe.metrics
        ),
    )


ACCEPTED_ENDPOINT_PROBES: dict[str, Probe] = {
    "vpc_endpoint": _accepted_variant(NODE_PROBES["vpc_endpoint"]),
    "endpoint_connection": _accepted_variant(EDGE_PROBES["endpoint_connection"]),
}

# Types that have no layer-2 metrics (last two rows of ADR 0008 D2 = "none"
# in O7). Listed to tell them apart from "not built yet": a test checks that
# this set together with NODE_PROBES covers every observed type. A route
# table is an input to the verdict (D5) and has no flow vocabulary itself.
NO_METRIC_TYPES = frozenset(
    {
        "vpc",
        "subnet",
        "route_table",
        "internet_gateway",
        "vpc_peering_connection",
        # W3: W2 types whose layer-2 cell in O7 is "none".
        "transit_gateway_route_table",
        "sagemaker_notebook_instance",
        "sagemaker_domain",
        "ec2_instance_connect_endpoint",
        # 2.6.0: the two VPN gateways. Metrics exist only on the VPN
        # connection dimension (VpnId) (O7, Site-to-Site VPN rows).
        "vpn_gateway",
        "customer_gateway",
        # 2026-10-13: a DXGW is global and has no CloudWatch metrics (O7 DX
        # row; metrics exist only on connection and VIF dimensions).
        "direct_connect_gateway",
    }
)

# The third branch: types for which O7 lists metrics but no probe exists yet
# (W3 added only layer 1). Putting them in NO_METRIC_TYPES would falsely say
# "no metrics", and the layer-2 coverage would become ok with 0, which reads
# as "read and quiet". So even with layer 2 on, these cells are skipped (not
# done) (observe.build_observation). The PR that builds the probe removes the
# line.
METRIC_PENDING_TYPES = frozenset(
    {
        "rds_db_instance",
        "ecs_service",
        "sagemaker_endpoint",
        "ec2_instance",
        "eks_cluster",
        "network_firewall",
        # 2.6.0: AWS/VPN TunnelState and TunnelDataIn/Out. No real resource
        # existed, so the coordinates could not be confirmed without a lab.
        "vpn_connection",
        # 2.9.0: AWS/ElastiCache CurrConnections and NetworkBytesIn/Out
        # (CacheClusterId dimension); only layer 1 is attached.
        "elasticache_cluster",
        # AWS/RDS DatabaseConnections (DBClusterIdentifier dimension).
        "rds_db_cluster",
        # AWS/ES SearchRate and IndexingRate (DomainName and ClientId
        # dimensions).
        "opensearch_domain",
        # AWS/Kafka BytesInPerSec and BytesOutPerSec (Cluster Name and
        # Broker ID dimensions).
        "msk_cluster",
        # 2026-10-13: AWS/DX ConnectionState and
        # VirtualInterfaceBpsEgress/Ingress (only layer 1 attached; layer 2
        # follows later).
        "direct_connect_connection",
        "direct_connect_virtual_interface",
    }
)

# Gateway endpoints and gateway load balancers have no metrics (O7:
# interface only).
_INTERFACE = "interface"


@dataclass(frozen=True, slots=True)
class MetricQuery:
    """Store an observation target and its CloudWatch query parameters.

    target_id: Observed Node.id or Edge.id
    target_kind: Target kind (node or edge)
    account_id: Account where metrics are queried
    region: Region where metrics are queried
    resource_type: Resource type used to record query status
    probe: Rules defining metrics and dimension names
    values: Dimension values in Probe.dimensions order
    observed_on: Measured resource's Node.id if it differs from the
        target

    One target x one probe. observed_on is the target the metric was
    actually measured on (ADR 0008 D8-2). When it differs from target_id
    the row is grade B (deduced) and the renderer says so with a badge;
    when equal (the default) it is grade A (measured directly).
    """

    target_id: str
    target_kind: str
    account_id: str
    region: str
    resource_type: str
    probe: Probe
    values: tuple[str, ...]
    observed_on: str | None = None

    def dimensions(self) -> list[dict[str, str]]:
        return [
            {"Name": name, "Value": value}
            for name, value in zip(self.probe.dimensions, self.values, strict=True)
        ]


@dataclass(frozen=True, slots=True)
class Reading:
    """Store one metric's aggregate and data point counts.

    metric: Metric name
    role: Role in traffic, drop, state, or health evaluation
    aggregate: How values in the interval are combined
    points: Number of returned data points
    nonzero: Number of nonzero data points
    value: Aggregate value (None if unknown)
    reporting: Metric reporting behavior
    blocking: Whether the metric can establish blocking
    first_nonzero_at: Time of the first nonzero value
    last_nonzero_at: Time of the last nonzero value
    arrival_only: Whether the metric shows only arriving traffic
    zero_filled: Whether a completed empty query was treated as zero by
        rule

    value=None differs from an observed zero.

    points is the number of returned points (0 = empty array = unconfirmed)
    and value is the whole window folded with aggregate. points == 0 and
    value == 0 are different facts: the first is "not measured", the second
    "measured and 0". The schema field evidence.datapoints demands the same
    distinction (null versus 0).

    blocking carries the declaration (MetricRef.blocking) unchanged; the
    verdict reads only this value to decide whether it may say blocked. The
    False default applies to non-drop roles (flow, state, health).

    first_nonzero_at and last_nonzero_at are the times of the first and last
    nonzero points (RFC3339, the start of that bucket: 1 minute, 5 minutes
    for basic EC2 monitoring). History uses them to record the minute flow
    actually stopped or started, separate from the time it was checked
    (ADR 0008 D6 supplement, user decision 2026-09-27). When the response
    has no times or they do not pair with the values, they are None: times
    are never estimated, because an estimated minute cannot be reproduced in
    the console.

    arrival_only carries MetricRef.arrival_only unchanged, so _fold can
    separate "arrived" from "passed".

    zero_filled: no points, yet read as "measured and 0"
    (MetricRef.empty_is_zero; only when the call succeeded with StatusCode
    Complete, see read_metrics). points stays 0: points that AWS never sent
    are not invented.
    """

    metric: str
    role: str
    aggregate: str
    points: int
    nonzero: int
    value: float | None
    reporting: str
    blocking: bool = False
    first_nonzero_at: str | None = None
    last_nonzero_at: str | None = None
    arrival_only: bool = False
    zero_filled: bool = False

    @property
    def measured(self) -> bool:
        return self.points > 0 or self.zero_filled

    @property
    def silence_is_expected(self) -> bool:
        """Return whether reporting is configured to a value other than
        always.

        True does not establish that missing data points are actual
        zeros.

        That is, empty responses are normal for this metric: AWS does not
        publish it when the value is 0 (ADR 0009 D3). This splits "0
        datapoints" in two. When not always, silence may mean either no
        traffic or that we could not see, and the two cannot be told apart,
        so the screen says "unconfirmed" with a reason instead of a settled
        gray (no flow). When always and silent, suspect our own side: a
        wrong dimension combination returns an empty array, not an error
        (ADR 0006 O7-1 pitfall 1).
        """
        return self.reporting != REPORT_ALWAYS


@dataclass(frozen=True, slots=True)
class Verdict:
    """Combine target metrics into traffic, drop, error, and blocking
    evidence.

    metric_names: Names of queried metrics
    flow_names: Metric names used for traffic evaluation
    flow_metric: Metric selected for traffic evaluation
    flow_value: Aggregate value of the selected traffic metric
    flow_points: Nonzero data point count for the selected traffic
        metric
    drop_metric: Metric selected as drop or error evidence
    drop_value: Aggregate value of the selected drop or error metric
    block_drop_metric: Drop or error metric that can establish blocking
    block_drop_value: Aggregate value of that blocking metric
    blocked_metric: Metric whose state value establishes blocking
    measured: Whether any metric supplied a value or a rule-based zero
    arrival_metric: Metric showing only arriving traffic
    arrival_value: Aggregate value of the selected arrival metric

    Raw material for the layer-2 verdict of one target. The grade is decided
    in observe; this class only folds numbers.

    flow_names lists every throughput metric asked for, kept even when not
    measured (ADR 0009 D3). flow_metric means "measured", so it is None when
    nothing was measured; picking the evidence name from metric_names[0] in
    that case would choose the alphabetically first metric, and a health or
    state point count could be written as flow datapoints.

    Badge drops and blocking drops are separate fields (ADR 0008 D3,
    measured correction 5). drop_metric and drop_value cover every drop used
    for the "drops N" badge; block_drop_metric and block_drop_value hold
    only metrics listed as blocking signals in the D3 table. Merging them
    would let NAT PacketsDropCount create blocking again, and a fresh NAT
    would be red for 15 minutes.

    arrival_metric and arrival_value: the maximum of the "arrivals only"
    metrics (ADR 0008 correction 1-2). Meaningful only when passage was not
    proven: the blocking reason then shows "arrived N", and when neither
    blocking nor flow is proven the result is "cannot decide".
    """

    metric_names: tuple[str, ...]
    flow_names: tuple[str, ...]
    flow_metric: str | None
    flow_value: float
    flow_points: int
    drop_metric: str | None
    drop_value: float
    block_drop_metric: str | None
    block_drop_value: float
    blocked_metric: str | None
    measured: bool
    arrival_metric: str | None = None
    arrival_value: float = 0.0

    @property
    def flowing(self) -> bool:
        """Throughput existed in the window: grade A (or B when deduced)."""
        return self.flow_metric is not None and self.flow_value > 0

    @property
    def blocked(self) -> bool:
        """Return True for blocking evidence without evidence of passing
        traffic.

        blocked_metric or a positive block_drop_value establishes
        blocking.

        Blocking is claimed only when throughput is 0 (D3). Throughput above
        0 with drops above 0 is live plus a badge. Only drops listed as
        blocking signals in the D3 table count (block_drop_value): reading
        any drop as blocking would make every NAT red within 15 minutes of
        creation (lab A1 correction 5).
        """
        if self.flowing:
            return False
        return self.blocked_metric is not None or self.block_drop_value > 0

    @property
    def arrival_unproven(self) -> bool:
        """Arrived, but whether it crossed is unknown (ADR 0008 correction
        1-2): neither flow nor blocking can be claimed.

        BytesIn above 0, the outgoing side 0, and blocking drops not
        measured. Calling it flow paints a blackhole green; calling it "no
        flow" asserts that arriving traffic never existed. So no number is
        reported.
        """
        return not self.flowing and not self.blocked and self.arrival_value > 0

    @property
    def arrival_why(self) -> str | None:
        if not self.arrival_unproven:
            return None
        return (
            f"{self.arrival_metric} = {self.arrival_value:g} 로 들어왔지만 나간 통과량이 없고 "
            f"차단 드롭을 측정하지 못했습니다 — 건너갔는지 버려졌는지 알 수 없습니다 (창 {WINDOW_SECONDS}초)"
        )

    @property
    def drops(self) -> int | None:
        """Return the displayed drop or error aggregate as an integer.

        Return None if the metric is unknown. This value alone does not
        establish
        blocking.

        This is the badge maximum (drop_value, the maximum of all drops),
        not the blocking value. Using block_drop_value would hide the 49
        PacketsDropCount drops of a healthy NAT (badge-only metrics have
        blocking=False).

        None means "not measured, or this resource has no drop metric", and
        the row then gets no key at all. "Measured and 0" stays 0 (ADR 0007
        "absent versus unreadable", drops in observation.schema.json). A
        metric published only when nonzero (REPORT_NONZERO_ONLY) has
        points == 0 when quiet, so it is None here as well: whether it was 0
        in that window or we could not see it cannot be told apart
        (ADR 0009 D3).

        A counter sum is an integer, but CloudWatch returns a float, hence
        round (schema integer).
        """
        if self.drop_metric is None:
            return None
        return round(self.drop_value)

    @property
    def block_reason(self) -> str | None:
        if not self.blocked:
            return None
        if self.blocked_metric is not None:
            return f"{self.blocked_metric} = 0 (창 {WINDOW_SECONDS}초)"
        # Also show the arrived amount. "Throughput 0, drops 5" alone does not
        # let a person tell one-way sending from a partial blackhole (the
        # remaining case of correction 1-2).
        arrived = (
            f"들어옴 {self.arrival_metric} = {self.arrival_value:g} · "
            if self.arrival_metric is not None and self.arrival_value > 0
            else ""
        )
        return (
            f"통과량 0 · {arrived}{self.block_drop_metric} = "
            f"{self.block_drop_value:g} (창 {WINDOW_SECONDS}초)"
        )

    @property
    def report_metric(self) -> str | None:
        """Name for evidence.metric: the metric that made the verdict, else
        the first metric asked for.

        The order checks blocked before the plain flow name. The old version
        put flow_metric is not None first, but that value only means
        "measured" (it is set even at 0), so blocking verdicts also showed a
        throughput name. The screen then said "blocked" with a dashed line
        and ! while citing "BytesIn = 0 points", and a person opening that
        metric in the console read "it is 0, nothing happened", a red that
        cannot be reproduced. The _report_points() comment already said "if
        drops spoke, the number is the drop number too", but name selection
        here disagreed (measured by test_metrics 2026-09-25).
        """
        if self.flowing:
            return self.flow_metric
        if self.blocked_metric is not None:
            return self.blocked_metric
        # A badge-only drop can never be the evidence name; only what made the
        # verdict goes here. A NAT with throughput 0 and PacketsDropCount 49
        # is not blocked, so citing that name would show a drop metric as the
        # evidence in a "no flow" cell, an explanation nobody can reproduce in
        # the console.
        if self.block_drop_metric is not None and self.block_drop_value > 0:
            return self.block_drop_metric
        # The evidence for "cannot decide" is the arriving side; citing the
        # outgoing 0 would read as "nothing happened".
        if self.arrival_unproven:
            return self.arrival_metric
        if self.flow_metric is not None:
            return self.flow_metric
        # Even when no throughput was measured at all, the name must be a
        # throughput name. Otherwise a person sees a name like
        # HealthyHostCount in a "no flow" cell and opens the console, and what
        # we asked for is not visible either (ADR 0009 D3).
        if self.flow_names:
            return self.flow_names[0]
        return self.metric_names[0] if self.metric_names else None


def _fold(readings: dict[str, Reading], *, complete: bool = True) -> Verdict:
    """Fold per-metric results into the verdict material of one target.
    Sorting provides determinism (invariant 2).

    Selection rules: throughput takes the metric with the largest value,
    ties going to the name that sorts first; drops likewise. State and
    health take the first-named metric among those that reported 0 (any of
    them means blocked). Drops are picked twice: the maximum shown as the
    "drops N" badge (drop_*) and the maximum among blocking=True metrics
    used for the blocking verdict (block_drop_*). Merging them turns a
    healthy NAT into "blocked".

    Arrival-only metrics are not throughput candidates (ADR 0008 correction
    1-2). Their value supports flow only when the outgoing side is 0 and
    every blocking drop was measured at 0 (one-way sending). complete means
    every series that was sent came back; if a blocking drop series is
    missing from the response, it is not "measured 0".
    """
    names = tuple(sorted(readings))
    measured_flow = [r for r in readings.values() if r.role == ROLE_FLOW and r.measured]
    flow = [r for r in measured_flow if not r.arrival_only]
    arrivals = [r for r in measured_flow if r.arrival_only]
    drops = [r for r in readings.values() if r.role == ROLE_DROP and r.measured]
    blocked = [
        r
        for r in readings.values()
        if r.role in (ROLE_STATE, ROLE_HEALTH) and r.measured and (r.value or 0) <= 0
    ]
    best_flow = max(
        flow, key=lambda r: (r.value or 0.0, [-ord(c) for c in r.metric]), default=None
    )
    best_drop = max(
        drops, key=lambda r: (r.value or 0.0, [-ord(c) for c in r.metric]), default=None
    )
    # Drops used as blocking signals are picked separately: only those whose
    # blocking declaration is true (ADR 0008 D3 table). The largest drop on a
    # resource can be badge-only (NAT: PacketsDropCount 49 versus
    # ErrorPortAllocation 0), so judging blocking from the overall maximum
    # would make a healthy NAT "blocked".
    best_block_drop = max(
        (r for r in drops if r.blocking),
        key=lambda r: (r.value or 0.0, [-ord(c) for c in r.metric]),
        default=None,
    )
    first_block = min(blocked, key=lambda r: r.metric, default=None)
    best_arrival = max(
        arrivals,
        key=lambda r: (r.value or 0.0, [-ord(c) for c in r.metric]),
        default=None,
    )
    arrival_value = float(best_arrival.value or 0.0) if best_arrival else 0.0
    blocking = [r for r in readings.values() if r.role == ROLE_DROP and r.blocking]
    # "Blocking drops are 0" holds only when every declared blocking drop was
    # measured at 0. If even one is an empty array, it is unknown whether
    # traffic was dropped for that reason, and counting the arrivals as flow
    # would paint a blackhole green.
    block_drops_zero = (
        complete
        and bool(blocking)
        and all(r.measured and (r.value or 0.0) <= 0 for r in blocking)
    )
    crossed = best_flow is not None and (best_flow.value or 0.0) > 0
    if not crossed and arrival_value > 0 and block_drops_zero:
        best_flow = best_arrival
    return Verdict(
        metric_names=names,
        flow_names=tuple(
            sorted(r.metric for r in readings.values() if r.role == ROLE_FLOW)
        ),
        flow_metric=best_flow.metric if best_flow else None,
        flow_value=float(best_flow.value or 0.0) if best_flow else 0.0,
        flow_points=best_flow.nonzero if best_flow else 0,
        drop_metric=best_drop.metric if best_drop else None,
        drop_value=float(best_drop.value or 0.0) if best_drop else 0.0,
        block_drop_metric=best_block_drop.metric if best_block_drop else None,
        block_drop_value=(
            float(best_block_drop.value or 0.0) if best_block_drop else 0.0
        ),
        blocked_metric=first_block.metric if first_block else None,
        measured=any(r.measured for r in readings.values()),
        arrival_metric=best_arrival.metric if best_arrival else None,
        arrival_value=arrival_value,
    )


@dataclass(frozen=True, slots=True)
class MetricLayer:
    """Pass metric query results and failures to observation processing.

    enabled: Whether metric queries are enabled
    window_seconds: Length of the metric aggregation interval in seconds
    readings: Results by (target ID, metric name)
    planned: Target IDs with planned queries
    failures: Failure status and Reason by (account ID, region, resource
        type)
    queried: Queried (account ID, region, resource type) tuples
    unbuildable: Target IDs and reasons for missing required dimensions
    observed_on: Mapping from target IDs to measured resource Node.id
    incomplete: Targets whose requested metric results are absent from
        the API
    warnings: Query warnings

    observe.build_observation raises verdicts from this object alone.

    planned holds every target id asked about. It is the only way to tell
    "a type without metrics" from "asked but missing from the response (a
    development defect)"; looking at readings alone, both are the same empty
    dict. failures has no entry for successful cells (their default is ok).
    queried lists cells where queries were sent; it must be told apart from
    types without metrics to count "0 datapoint defects". unbuildable is not
    "no metrics" but a development defect, so the observation keeps it as
    partial with a reason (skipping it silently would be indistinguishable
    from "no flow"). observed_on maps a target to where the metric was really
    measured (different target = grade B); absent means measured directly.

    incomplete holds targets where some sent query did not come back. Since
    targets have several metrics (ADR 0008 D2), when one series is missing
    the rest still make a verdict and verdict() does not return None, so a
    verdict with partial evidence would pass silently. This set keeps the
    promise in the _MISSING_RESULT comment that a missing result must not
    silently become "no metrics".
    """

    enabled: bool
    window_seconds: int | None
    readings: dict[tuple[str, str], Reading]
    planned: frozenset[str]
    failures: dict[tuple[str, str, str], tuple[str, Reason]]
    queried: frozenset[tuple[str, str, str]]
    unbuildable: dict[str, str]
    observed_on: dict[str, str]
    incomplete: frozenset[str] = frozenset()
    warnings: tuple[str, ...] = ()

    @classmethod
    def off(cls) -> MetricLayer:
        """Layer 2 not enabled. This means "not turned on", not "blocked"
        (coverage skipped).
        """
        return cls(
            enabled=False,
            window_seconds=None,
            readings={},
            planned=frozenset(),
            failures={},
            queried=frozenset(),
            unbuildable={},
            observed_on={},
        )

    def cell(self, account_id: str, region: str, resource_type: str) -> tuple[str, Any]:
        """Layer-2 coverage (status, reason) of that cell. The three cases
        (skipped, failed, ok) split here.
        """
        if not self.enabled:
            return "skipped", None
        failed = self.failures.get((account_id, region, resource_type))
        if failed is not None:
            return failed[0], failed[1].to_dict()
        return "ok", None

    def readings_for(self, target_id: str) -> dict[str, Reading]:
        return {
            metric: reading
            for (tid, metric), reading in self.readings.items()
            if tid == target_id
        }

    def verdict(self, target_id: str) -> Verdict | None:
        """Verdict material for that target. None when no query was sent
        (a type without metrics).
        """
        readings = self.readings_for(target_id)
        if not readings:
            return None
        return _fold(readings, complete=target_id not in self.incomplete)

    def answered(self) -> frozenset[str]:
        """Target ids for which metrics gave an answer. The layer-2
        item_count of coverage counts these.
        """
        return frozenset(
            tid for (tid, _metric), r in self.readings.items() if r.measured
        )


def probe_for(node: Any) -> Probe | None:
    """How to read that node in layer 2. None means this type or shape has
    no metrics.
    """
    attributes = node.attributes or {}
    if node.type == "load_balancer":
        return NODE_PROBES.get(f"load_balancer:{_lb_kind(node)}")
    if node.type == "vpc_endpoint":
        if str(attributes.get("endpoint_type") or "").casefold() != _INTERFACE:
            # Gateway endpoints have no metrics (O7).
            return None
        return _endpoint_probe(node, "vpc_endpoint")
    return NODE_PROBES.get(node.type)


def _endpoint_probe(endpoint: Any, key: str) -> Probe:
    """Probe for an endpoint node or its subnet segment. Only the accepted
    variant reads an empty response as "measured and 0".

    When the state is not available (pending acceptance, creating, rejected,
    failed, no value), the default variant is used: an empty response is
    unconfirmed with a "cannot tell apart" reason and no segment row. The
    comparison uses casefold because service files keep AWS values as they
    are (same as observe._rule).
    """
    state = str((endpoint.attributes or {}).get("state") or "").casefold()
    if state == _ENDPOINT_ACCEPTED:
        return ACCEPTED_ENDPOINT_PROBES[key]
    return NODE_PROBES[key] if key in NODE_PROBES else EDGE_PROBES[key]


def _lb_kind(node: Any) -> str:
    return str((node.attributes or {}).get("load_balancer_type") or "").casefold()


def _lb_dimension(node: Any) -> str | None:
    """Not the ARN but app/<name>/<hash> or net/<name>/<hash> (O7-1)."""
    arn = node.arn or ""
    marker = ":loadbalancer/"
    index = arn.find(marker)
    if index < 0:
        return None
    return arn[index + len(marker) :] or None


def _vpc_of(node: Any) -> str | None:
    """VPC Id of an endpoint. The structure collector holds it only as the
    parent node id.
    """
    parent = node.parent_id or ""
    return parent.rsplit("/", 1)[-1] if parent.startswith("vpc/") else None


def _endpoint_values(node: Any) -> tuple[str | None, ...]:
    attributes = node.attributes or {}
    return (
        _vpc_of(node),
        node.native_id,
        attributes.get("endpoint_type"),
        attributes.get("service_name"),
    )


def dimension_values(node: Any, probe: Probe) -> tuple[str, ...] | None:
    """Return a node's dimension values in Probe.dimensions order.

    Return None for an unsupported type or missing required dimension.

    Values come from layer-1 responses. Never query with an empty value
    silently: an empty value returns dp=0 with Complete, exactly O7-1
    pitfall 1, which is byte-identical to "no flow". When values cannot be
    built, say so, so a person calls in development.
    """
    attributes = node.attributes or {}
    if node.type == "nat_gateway" or node.type == "transit_gateway":
        values: tuple[str | None, ...] = (node.native_id,)
    elif node.type == "transit_gateway_attachment":
        values = (attributes.get("transit_gateway_id"), node.native_id)
    elif node.type == "vpc_endpoint":
        values = _endpoint_values(node)
    elif node.type == "load_balancer":
        values = (_lb_dimension(node),)
    else:
        return None
    return _checked(values, probe)


def _checked(values: tuple[Any, ...], probe: Probe) -> tuple[str, ...] | None:
    if len(values) != len(probe.dimensions) or any(not v for v in values):
        return None
    return tuple(str(v) for v in values)


def edge_probe_for(edge: Any, nodes: dict[str, Any]) -> Probe | None:
    """How to read that segment in layer 2. The qualification is ADR 0008
    D8-1: a dimension combination that identifies the segment.
    """
    if edge.type == "attachment":
        source = nodes.get(edge.source)
        if source is None or source.type != "transit_gateway_attachment":
            return None
        return EDGE_PROBES["attachment"]
    if edge.type == "endpoint_connection":
        source = nodes.get(edge.source)
        if source is None or probe_for(source) is None:
            # Gateway endpoint = no metrics.
            return None
        return _endpoint_probe(source, "endpoint_connection")
    if edge.type == "load_balancer_placement":
        source = nodes.get(edge.source)
        if source is None or source.type != "load_balancer":
            return None
        return EDGE_PROBES.get(f"load_balancer_placement:{_lb_kind(source)}")
    return None


def edge_dimension_values(
    edge: Any, nodes: dict[str, Any], probe: Probe
) -> tuple[str, ...] | None:
    """Return metric dimension values from an edge's source and target.

    Return None for an unsupported relationship or missing required
    value.

    Values are built from both end nodes; any empty value gives None for
    the same reason as dimension_values.
    """
    source = nodes.get(edge.source)
    target = nodes.get(edge.target)
    if source is None:
        return None
    if edge.type == "attachment":
        own = (source.attributes or {}).get("transit_gateway_id")
        values: tuple[Any, ...] = (
            target.native_id if _far_side(edge, nodes) else own,
            source.native_id,
        )
    elif edge.type == "endpoint_connection":
        values = (*_endpoint_values(source), target.native_id if target else None)
    elif edge.type == "load_balancer_placement":
        zone = (target.attributes or {}).get("availability_zone") if target else None
        values = (_lb_dimension(source), zone)
    else:
        return None
    return _checked(values, probe)


def lands_on_another_tgw(
    edge_type: str, own_tgw: Any, target_type: Any, target_native: Any
) -> bool:
    """Whether an attachment line lands on a TGW other than the attachment
    own TGW, that is, the far-side line of a merged peering.

    That line came from the far-side view (the response of the other
    account and region), and the merge moved only its start onto the
    winning card (collect._merge_views). The metrics of that segment are
    published on the far-side TGW. Querying with the place and TGW of the
    starting card would fetch the value of our own segment, paint it as
    measured directly, and never show packets the far side dropped (#31
    review item 1, 2026-09-28). So the place (account and region) and the
    TGW dimension of this line come from the arriving TGW. The place table
    in observe uses this function too; if the two diverge, far-side
    failures are looked up in the wrong cell and the result is "blocked but
    quiet".
    """
    return (
        edge_type == "attachment"
        and target_type == "transit_gateway"
        and bool(own_tgw)
        and target_native != own_tgw
    )


def _far_side(edge: Any, nodes: dict[str, Any]) -> bool:
    source = nodes.get(edge.source)
    target = nodes.get(edge.target)
    if source is None or target is None:
        return False
    own = (source.attributes or {}).get("transit_gateway_id")
    return lands_on_another_tgw(edge.type, own, target.type, target.native_id)


def _resource_of_edge(edge: Any, nodes: dict[str, Any]) -> str | None:
    """Coverage cell of an edge = the type of the response that created the
    edge (ADR 0006 O10) = the type of the source node.

    For all three edges here, the source is the resource that created the
    edge (attachment, endpoint, LB).
    """
    source = nodes.get(edge.source)
    return source.type if source is not None else None


def plan(snapshot: Snapshot) -> tuple[list[MetricQuery], list[tuple[str, str]]]:
    """Return planned metric queries and targets missing required
    dimensions.

    snapshot: Collected resources and relationships to observe

    Return (MetricQuery list, list of target IDs and missing-value
    reasons).

    Both nodes and edges are walked. The old version walked only nodes, and
    so of 445 rows on a real account, 0 edge rows had layer-2 evidence
    (ADR 0008 context table). Lines had no path to receive layer 2 at all,
    and the renderer filled the gap with end-to-end inference.

    The order is fixed as the node group, then the edge group, each by
    target_id (invariant 2). Mapping response ids does not depend on this
    order but on the result of _expand() folding and re-sorting the series.
    """
    queries: list[MetricQuery] = []
    unbuildable: list[tuple[str, str]] = []
    nodes = {n.id: n for n in snapshot.nodes}

    for node in sorted(snapshot.nodes, key=lambda n: n.id):
        probe = probe_for(node)
        if probe is None or node.region is None:
            continue
        values = dimension_values(node, probe)
        if values is None:
            unbuildable.append((node.id, _unbuildable_why(probe)))
            continue
        queries.append(
            MetricQuery(
                target_id=node.id,
                target_kind="node",
                account_id=node.account_id,
                region=node.region,
                resource_type=node.type,
                probe=probe,
                values=values,
            )
        )

    for edge in sorted(snapshot.edges, key=lambda e: e.id):
        probe = edge_probe_for(edge, nodes)
        if probe is None:
            continue
        # Place = where the metrics of that line are published. Usually the
        # starting card; only the far-side line of a merged peering uses the
        # arriving TGW.
        at = nodes.get(edge.target if _far_side(edge, nodes) else edge.source)
        resource_type = _resource_of_edge(edge, nodes)
        if at is None or at.region is None or resource_type is None:
            continue
        values = edge_dimension_values(edge, nodes, probe)
        if values is None:
            unbuildable.append((edge.id, _unbuildable_why(probe)))
            continue
        queries.append(
            MetricQuery(
                target_id=edge.id,
                target_kind="edge",
                account_id=at.account_id,
                region=at.region,
                resource_type=resource_type,
                probe=probe,
                values=values,
                observed_on=_deduced_from(edge, nodes),
            )
        )
    return queries, unbuildable


def _deduced_from(edge: Any, nodes: dict[str, Any]) -> str | None:
    """The id of the target actually measured when this segment is grade B
    (deduced); None for grade A (measured directly).

    An attachment has two lines: attachment to TGW and attachment to VPC.
    The metric dimensions (TransitGateway + TransitGatewayAttachment) name
    the first line, so that one is A. The second is the deduction that
    bytes through the attachment crossed that VPC boundary (ADR 0008 D4
    family), and that fact must be written into the data so the renderer
    can say it with a badge (invariant 3). Copying the same value onto two
    lines without any marker is what the old end-to-end inference did.
    """
    target = nodes.get(edge.target)
    if edge.type == "attachment" and target is not None and target.type == "vpc":
        return edge.source
    return None


def _unbuildable_why(probe: Probe) -> str:
    return (
        f"2층 차원({' · '.join(probe.dimensions)})을 1층 응답에서 만들 수 없습니다 "
        "— 구조 수집기가 그 값을 담지 않았습니다(개발)"
    )


def _stamp(value: Any) -> datetime | None:
    """Timestamps element to UTC. boto3 gives datetime; recorded responses
    may hold strings.

    Unreadable values give None: raising would kill the verdict as well
    (this time is not verdict material; invariant 4). A time without a time
    zone is also None: assuming UTC would shift a local time by 9 hours.
    """
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if moment.tzinfo is None:
        return None
    return moment.astimezone(timezone.utc)


def _nonzero_span(
    numbers: list[float], timestamps: list[Any] | None
) -> tuple[str | None, str | None]:
    """(Earliest, latest) time of nonzero points. Does not rely on sort
    direction; it takes the minimum and maximum.
    """
    if timestamps is None or len(timestamps) != len(numbers):
        # When they do not pair, it is unknown which value belongs to which
        # minute, so pick nothing and leave both empty.
        return None, None
    stamped = [_stamp(t) for t, v in zip(timestamps, numbers, strict=True) if v != 0]
    moments = [m for m in stamped if m is not None]
    if not moments or len(moments) != len(stamped):
        return None, None
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return min(moments).strftime(fmt), max(moments).strftime(fmt)


def read_series(
    values: list[Any], ref: MetricRef, timestamps: list[Any] | None = None
) -> Reading:
    """Aggregate metric data points over the interval using MetricRef
    rules.

    values: Metric values returned by the API
    ref: Statistics, aggregation, and traffic evaluation role
    timestamps: Observation times corresponding to values

    An empty input gives Reading.value=None. read_metrics() uses query
    completion and MetricRef.empty_is_zero to decide whether to use
    zero.

    The whole window is folded with ref.aggregate (ADR 0008 D6). CloudWatch
    returns nothing at all for buckets without samples, so the array length
    is "how many buckets were measured" and an empty array is "not
    measured". Folding the window means sort direction does not matter (the
    old version read Values[0] and depended on ScanBy).

    timestamps pairs with Values in the same length and order (Timestamps
    of GetMetricData). It is not used for the verdict; only the first and
    last nonzero minutes are taken from it (the minute flow actually stopped
    or started, for history).
    """
    numbers = [float(v) for v in values]
    first_at, last_at = _nonzero_span(numbers, timestamps)
    if not numbers:
        folded: float | None = None
    elif ref.aggregate == AGG_SUM:
        folded = sum(numbers)
    elif ref.aggregate == AGG_MIN:
        folded = min(numbers)
    else:
        folded = max(numbers)
    return Reading(
        metric=ref.name,
        role=ref.role,
        aggregate=ref.aggregate,
        points=len(numbers),
        nonzero=sum(1 for v in numbers if v != 0),
        value=folded,
        reporting=ref.reporting,
        blocking=ref.blocking,
        first_nonzero_at=first_at,
        last_nonzero_at=last_at,
        arrival_only=ref.arrival_only,
    )


def _window(at: str) -> tuple[datetime, datetime]:
    end = datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone(timezone.utc)
    return end - timedelta(seconds=WINDOW_SECONDS), end


@dataclass(frozen=True, slots=True)
class _Slot:
    """One GetMetricData query = one series. targets lists every target
    this series answers for.
    """

    namespace: str
    ref: MetricRef
    dimensions: tuple[tuple[str, str], ...]
    targets: tuple[MetricQuery, ...]

    def as_dimensions(self) -> list[dict[str, str]]:
        return [{"Name": name, "Value": value} for name, value in self.dimensions]


def _expand(queries: list[MetricQuery]) -> list[_Slot]:
    """Expand into target x metric, but buy each series only once.

    Billing counts requested metrics (0.01 USD per 1,000), so sending the
    same (namespace, metric, statistic, dimensions) twice pays twice. For an
    attachment one series answers three targets (the attachment node, the
    TGW to attachment line, the attachment to VPC line); without folding,
    each attachment would buy 12 instead of 4.

    Only requests are folded; verdicts stay per target. Targets pointing at
    the same series get the same Reading, and one of them (attachment to
    VPC) is marked deduced through observed_on. Merging targets here would
    erase that distinction.
    """
    grouped: dict[tuple[Any, ...], list[MetricQuery]] = {}
    for query in queries:
        for ref in query.probe.metrics:
            key = (
                query.probe.namespace,
                ref,
                tuple(zip(query.probe.dimensions, query.values, strict=True)),
            )
            grouped.setdefault(key, []).append(query)
    # Sorting provides determinism (invariant 2): query order goes into the
    # response ids.
    return [
        _Slot(namespace, ref, dimensions, tuple(targets))
        for (namespace, ref, dimensions), targets in sorted(
            grouped.items(), key=lambda item: (item[0][0], item[0][1].name, item[0][2])
        )
    ]


def _batches(slots: list[_Slot]) -> list[list[_Slot]]:
    return [
        slots[i : i + QUERIES_PER_CALL] for i in range(0, len(slots), QUERIES_PER_CALL)
    ]


PHASE_METRICS = "metrics"


def _need(deadline: Deadline | None) -> float:
    return 0.0 if deadline is None else deadline.needs.call_s


def _cut_cells(
    failures: dict[tuple[str, str, str], tuple[str, Reason]],
    account_id: str,
    region: str,
    slots: list[_Slot],
) -> None:
    """Cells after the cut point. Cells that already carry another reason (denial, etc.) are left
    as they are (those cells were read and failed; determinism)."""
    for cell in sorted(
        {(account_id, region, q.resource_type) for slot in slots for q in slot.targets}
    ):
        failures.setdefault(cell, ("error", DEADLINE_REASON))


def read_metrics(
    snapshot: Snapshot,
    client_factory: Any,
    *,
    at: str,
    deadline: Deadline | None = None,
) -> MetricLayer:
    """Return CloudWatch query results and failures in a MetricLayer.

    snapshot: Collected targets and metric dimension values
    client_factory: Function that creates CloudWatch clients by
        account/region
    at: End time of the metric query interval

    Use the returned status and failures to build observation JSON
    coverage. Only client_factory(account_id, region, "cloudwatch") is used.

    Failures come per (account, region). `GetMetricData` asks for several types in one call, so
    without permission every type in that call fails together. That is what "layer 2 fails as a
    layer" actually looks like (pairs with the comment in `observe._describe_by_type`).

    `deadline` = time safety net (ADR 0011 D12, plan §6.4); one batch (one call) is the unit. If
    there is not enough time before a batch starts, every cell from that batch to the end goes to
    `failures` as `error` + `timeout`/`nettopo:deadline` (same shape as the existing failure
    path). The same applies if the backstop (`DeadlineReached`) fires inside a call: that batch
    counts as "not done" (nothing was received).
    """
    queries, unbuildable = plan(snapshot)
    start, end = _window(at)
    readings: dict[tuple[str, str], Reading] = {}
    failures: dict[tuple[str, str, str], tuple[str, Reason]] = {}
    queried = {(q.account_id, q.region, q.resource_type) for q in queries}
    observed_on = {
        q.target_id: q.observed_on for q in queries if q.observed_on is not None
    }
    warnings = [f"{target}: {why}" for target, why in unbuildable]
    incomplete: set[str] = set()

    by_place: dict[tuple[str, str], list[MetricQuery]] = {}
    for query in queries:
        by_place.setdefault((query.account_id, query.region), []).append(query)

    unit = 0
    for (account_id, region), group in sorted(by_place.items()):
        slots = _expand(group)
        if deadline is not None and deadline.stopped:
            # Latch: once cut earlier, do not even create a client for this place
            # (cross-account would call AssumeRole)
            _cut_cells(failures, account_id, region, slots)
            continue
        try:
            client = client_factory(account_id, region, "cloudwatch")
        except Exception as exc:  # noqa: BLE001
            # Record per-target failures for accounts and regions
            # without a client. A credential failure also means the layer
            # died. The failed API here is not GetMetricData: this place
            # calls the cross-account entry (sts:AssumeRole) or credential
            # resolution, and recording it as cloudwatch:GetMetricData sends
            # people to a different policy in a different account. Measured
            # 2026-09-24 (hub to member, real accounts): even after deploying
            # the member role with GetMetricData, the screen still said
            # "unconfirmed, cloudwatch:GetMetricData". The real cause was
            # that the hub layer-2 credentials lacked sts:AssumeRole, so no
            # change to the target account policy changed the screen.
            # Layer 1 had already closed this trap (same place in
            # collect.py, measured 2026-09-14); only layer 2 was still open.
            operation = getattr(exc, "operation_name", None)
            api = f"sts:{operation}" if operation else "nettopo:client_factory"
            status, reason = classify(exc, api)
            for cell in {(account_id, region, q.resource_type) for q in group}:
                failures[cell] = (status, reason)
            continue
        batches = _batches(slots)
        for position, batch in enumerate(batches):
            if not open_step(deadline, PHASE_METRICS, unit, _need(deadline)):
                _cut_cells(
                    failures, account_id, region, slots[position * QUERIES_PER_CALL :]
                )
                break
            unit += 1
            ids = {f"m{index}": slot for index, slot in enumerate(batch)}
            try:
                response = client.get_metric_data(
                    MetricDataQueries=[
                        {
                            "Id": key,
                            "MetricStat": {
                                "Metric": {
                                    "Namespace": slot.namespace,
                                    "MetricName": slot.ref.name,
                                    "Dimensions": slot.as_dimensions(),
                                },
                                "Period": PERIOD_SECONDS,
                                "Stat": slot.ref.statistic,
                            },
                            "ReturnData": True,
                        }
                        for key, slot in ids.items()
                    ],
                    StartTime=start,
                    EndTime=end,
                    # The verdict folds the whole window, so it does not rely
                    # on order. It is still fixed: getting the same response
                    # in the same order makes determinism debugging easier
                    # (invariant 2).
                    ScanBy="TimestampDescending",
                )
            except DeadlineReached:
                if deadline is None:
                    raise
                # The backstop fired inside the call. This batch to the end is "out of time"
                # (nothing was received, so there is no half-done result either).
                deadline.cut(PHASE_METRICS, unit - 1)
                _cut_cells(
                    failures, account_id, region, slots[position * QUERIES_PER_CALL :]
                )
                break
            except Exception as exc:  # noqa: BLE001 — ClientError and BotoCoreError both
                status, reason = classify(exc, METRIC_API)
                # Record failures for the targets of this request in MetricLayer.failures.
                for cell in {
                    (account_id, region, q.resource_type)
                    for slot in batch
                    for q in slot.targets
                }:
                    failures[cell] = (status, reason)
                continue
            returned: set[str] = set()
            for result in response.get("MetricDataResults") or []:
                key = str(result.get("Id"))
                slot = ids.get(key)
                if slot is None:
                    continue
                returned.add(key)
                reading = read_series(
                    list(result.get("Values") or []),
                    slot.ref,
                    list(result.get("Timestamps") or []),
                )
                if (
                    slot.ref.empty_is_zero
                    and reading.points == 0
                    and result.get("StatusCode") == "Complete"
                ):
                    # Successful empty response = measured and 0 (empty
                    # response table). Only for Complete: the empty array of
                    # Forbidden or InternalError means unreadable, and writing
                    # 0 would turn a denial into "no flow".
                    reading = replace(reading, value=0.0, zero_filled=True)
                # One series answers several targets (see _expand), so the same
                # Reading is written for each target. Writing only one would
                # leave the rest as "asked but missing from the response" (a
                # development defect).
                for query in slot.targets:
                    readings[(query.target_id, slot.ref.name)] = reading
            # Queries sent but not returned. Since targets have several
            # metrics, when one series is missing the verdict stands on the
            # remaining ones and verdict() does not return None: evidence
            # silently thins and the screen looks the same. So each target is
            # marked and the reason is raised on its row.
            for key, slot in ids.items():
                if key in returned:
                    continue
                for query in slot.targets:
                    incomplete.add(query.target_id)
                    warnings.append(
                        f"{query.target_id}: {slot.ref.name} 쿼리를 보냈지만 응답에 없다(개발)"
                    )

    # O7-1 pitfalls 1 and 3: wrong dimensions return an empty result, not an
    # error. When there are targets but no query received a single point,
    # "everything is quiet" and "the dimensions are wrong" are byte-identical.
    # Passing it as the former would make this layer a check that cannot
    # fail, so it is treated as a defect.
    targets = {tid for tid, _metric in readings}
    # Count only points actually received. Counting series read as "empty =
    # 0" (zero_filled) as answers would let a single ALB silence this defect
    # report on a day when every dimension is wrong.
    answered = {tid for (tid, _metric), r in readings.items() if r.points > 0}
    if targets and not answered:
        reason = Reason(
            code="api_error",
            api=METRIC_API,
            message=(
                f"2층 대상 {len(targets)}개 전부 지점 0개다 — 차원 이름·값이 틀렸을 때와 "
                "「정말 아무 흐름도 없다」가 같은 응답으로 온다(ADR 0006 §O7-1 함정 1+3). "
                "결함으로 본다"
            ),
        )
        for cell in queried:
            failures.setdefault(cell, ("error", reason))
        warnings.append(
            f"2층 대상 {len(targets)}개 전부 지점 0개 — 차원 상수를 확인하라(§O7-1)"
        )

    return MetricLayer(
        enabled=True,
        window_seconds=WINDOW_SECONDS,
        readings=readings,
        planned=frozenset(q.target_id for q in queries),
        failures=failures,
        queried=frozenset(queried),
        unbuildable=dict(unbuildable),
        observed_on=observed_on,
        incomplete=frozenset(incomplete),
        warnings=tuple(warnings),
    )
