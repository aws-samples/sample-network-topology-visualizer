"""Define shared data structures and helpers for service collectors.

pages() combines paginated API results into one list. classify()
classifies
query errors and stores the failure code, API, and message in Reason.
Use NodeDraft and EdgeDraft to resolve parents and targets after
collection.

docs/contract-seams.md (seam 2) sets the rule one service = one file. If a
service file imported the draft types from the collector body (collect.py),
the imports would be circular (collect -> services.elb -> collect). So what
service files need was moved down here: calls (Spec, pages, classify),
coordinate rules (Ctx) and drafts (NodeDraft, EdgeDraft, draft).

The names here are a contract used by service files. Changing one means
every author fixes their own files. collect.py imports them under its older
private names (_Ctx and so on) as aliases, keeping the diff of the body at
zero.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from botocore.exceptions import ClientError, NoCredentialsError

from ..model import Node, Reason, node_id
from ..redact import mask_sessions

# (account_id, region, service) -> boto3 client. Creating clients is the job of
# awsguard; collection code only gets them through the factory, which is also
# why tests can plug in fake clients.
ClientFactory = Callable[[str, str, str], Any]


@dataclass(frozen=True, slots=True)
class Spec:
    """Define a resource listing API and the path to its result list.

    service: boto3 service name (for example, ec2)
    method: boto3 client method name (for example, describe_vpcs)
    result_key: Result list key path (for example, Vpcs)
    api: API name for Reason.api on failure (for example,
        ec2:DescribeVpcs)
    params: Request parameter names and values for the listing API
    region: Client region for APIs with a single global endpoint
    """

    # params are sorted (name, value) pairs always passed to the list call.
    # ElastiCache needs ShowCacheNodeInfo=True so that nodes (and so AZs) are
    # in the response; without it the placement of a multi-AZ Memcached
    # cluster is unknown (elasticache_cluster.py). Empty by default.
    # region pins the client to one region (schema 2.10.0) for global
    # services whose API lives on a single regional endpoint regardless of
    # the collection region. The Global Accelerator API exists only in
    # us-west-2 (AWS docs). Building the client with the collection region
    # (ctx.region) would make every accelerator fail to connect for a
    # customer who picked only ap-northeast-2. None = the collection region
    # (all others). collect._fetch reads it when creating the client.

    service: str
    method: str
    result_key: str
    api: str
    params: tuple[tuple[str, Any], ...] = ()
    region: str | None = None


@dataclass(frozen=True, slots=True)
class Fetched:
    """Store an API response with failures from additional queries.

    payload: Listed item's API response and additional query results
    reasons: Additional query failures (empty tuple if none)

    This is the container for services that do not finish with one list
    call, like ELB (listeners and target groups are separate APIs). A denied
    follow-up call raises no exception: the node stays and carries reasons,
    and collect() marks that node partial (invariant 4). Dropping the reason
    would draw "no listeners" and "could not read listeners" the same.
    """

    payload: dict[str, Any]
    reasons: tuple[Reason, ...] = ()


# Follow-up call: takes the client and the list result and returns a list (do
# not drop items). The length may change: EC2 expands reservations into
# instances, and ECS expands clusters into their services.
Enrich = Callable[[Any, list[Fetched]], list[Fetched]]


class ListingFailed(Exception):
    """A follow-up listing failed, leaving the resource set unknown.

    When the detail of one item is denied, that item gets a reason
    (Fetched.reasons). But for kinds like ECS, where the first list is the
    parent (cluster) and the items that become nodes (services) are first
    learned from a follow-up call, a denied call leaves no item to attach a
    reason to. Silently skipping that cluster would draw "no services"
    (invariant 4: drawing something as absent when it exists is the worst
    case). So enrich raises this and collect.one() records the whole kind
    exactly like a failed list call.
    """

    def __init__(self, exc: Exception, api: str) -> None:
        """Classify the query error and store its status and reason."""
        super().__init__(str(exc))
        self.status, self.reason = classify(exc, api)


@dataclass(frozen=True, slots=True)
class Service:
    """Define listing, node-building, enrichment, and state functions.

    spec: Listing API and result list key path
    build: Function that builds NodeDraft from payload and Ctx (omit if
        None)
    enrich: Function that enriches Fetched items with same-service
        queries
    state: Function that reads current state from payload
    state_attributes: Function that returns state-related payload
        attributes
    peer_enrich: Other service name paired with its Fetched enrichment
        function
    """

    # state is a state probe: it exposes, on the state side only, a value the
    # structure document deliberately leaves out (ADR 0006 O7, W2 to W3 rule
    # 1). It is called only with collect(with_state=True) and becomes the node
    # attribute state; structure collection (nettopo collect) does not call it,
    # so the structure document bytes do not change. If the value cannot be
    # read (partial node with a denied detail response), it returns None and
    # never invents one.
    # state_attributes (ADR 0006, W3 LB target state) reads state values (LB
    # target healthy/unhealthy counts) from the response that enrich already
    # stored and emits them as node attributes. Same door as state: only with
    # collect(with_state=True), so the structure bytes do not change (empty
    # dict when unreadable). A separate state-only call (the old state_enrich)
    # was removed on 2026-10-16: LB was its only user, and once registered
    # target counts went into the structure, DescribeTargetHealth became a
    # structure follow-up call. The same response is not asked twice.
    # peer_enrich narrows with the response of another service (RDS to EC2
    # ENI, canvas-principles section 17.12). ((boto3 service name, function),
    # ...) runs in the listed order (schema 2.8.0: LB = wafv2 web ACL, then ec2
    # endpoint services). The function gets (that client or None, items,
    # entry failure reason or None). If the client could not be created, None
    # plus the reason arrives; attach that reason to the items and return them
    # (do not drop items).

    spec: Spec
    build: Callable[[dict[str, Any], Ctx], NodeDraft | None]
    enrich: Enrich | None = None
    state: Callable[[dict[str, Any]], str | None] | None = None
    state_attributes: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    peer_enrich: tuple[
        tuple[str, Callable[[Any, list[Fetched], Reason | None], list[Fetched]]], ...
    ] = ()


STATUS_BY_ERROR_CODE: dict[str, tuple[str, str]] = {
    "AccessDenied": ("denied", "access_denied"),
    "AccessDeniedException": ("denied", "access_denied"),
    "UnauthorizedOperation": ("denied", "access_denied"),
    "Throttling": ("throttled", "throttled"),
    "ThrottlingException": ("throttled", "throttled"),
    "RequestLimitExceeded": ("throttled", "throttled"),
    "TooManyRequestsException": ("throttled", "throttled"),
    # EC2 returns AuthFailure for regions that are not opted in. Do not
    # misdiagnose it as a permission problem.
    "AuthFailure": ("unsupported", "unsupported_region"),
    "OptInRequired": ("unsupported", "unsupported_region"),
    "UnsupportedOperation": ("unsupported", "unsupported_region"),
    "InvalidClientTokenId": ("error", "credentials_unavailable"),
}

MESSAGE_LIMIT = 500

# Dead states: no edges are built for them (ADR 0002 section 3). Drawing a
# path that is gone as a line makes people think it is attached now. Nodes are
# different: transition and failure states where the resource still exists
# keep the node, and states saying the resource no longer exists drop the
# node via GONE_STATES below (section 3 revised 2026-10-14). State strings
# differ in case between services (TGW attachments use camelCase such as
# pendingAcceptance), so comparison is lowercase.
DEAD_STATES = frozenset(
    {
        "deleted",
        "deleting",
        "deleted-failed",
        "detached",
        "detaching",
        # DXGW association (ADR 0010): a disassociated link is not a relation.
        "disassociated",
        "disassociating",
        "expired",
        "failed",
        "failing",
        "rejected",
        "rejecting",
        "rollingback",
    }
)


# Gone states: collection does not make nodes for them (ADR 0002 section 3
# revised 2026-10-14, measured in QA). After a stack is deleted, AWS keeps
# returning NAT deleted, EC2 terminated and TGW family deleted for more than an
# hour. Kept as nodes, the screen would draw deleted resources for an hour,
# and the observation rules would read them as down, so history would record
# "[broken] healthy to unhealthy" instead of "removed" (on every Auto Scaling
# scale-in or stack teardown). The fact that it existed a moment ago is
# carried by resource_removed plus was in history (ADR 0006 #11), not by the
# structure document.
#
# DEAD_STATES (the edge-cutting set) is not reused: it contains states where
# the resource still exists, such as detached, failed and deleting. Such nodes
# must stay with their state so people can see broken or being torn down.
# This table lists, per kind, only the values where AWS says the resource no
# longer exists (lowercase comparison, same reason as alive()).
#   - Transition and failure states (deleting, shutting-down, stopped, failed,
#     rejecting, delete-in-progress and so on) are kept.
#   - rejected is a resource that never came to exist because it was not
#     accepted: peering, TGW attachments, endpoints, DX connections and VIFs
#     (docs/resource-catalog.md section 5.4: rejected for hosted connections
#     and VIFs = deleted before acceptance).
#   - Kinds not in the table (RDS, EKS, LB, subnet and so on) are removed from
#     the list by AWS right away; there is nothing to filter.
# Even when no node is built, coverage.item_count stays the item count of the
# list call (len(got) in collect.py).
GONE_STATES: dict[str, frozenset[str]] = {
    "ec2_instance": frozenset({"terminated"}),
    "nat_gateway": frozenset({"deleted"}),
    "transit_gateway": frozenset({"deleted"}),
    "transit_gateway_route_table": frozenset({"deleted"}),
    "transit_gateway_attachment": frozenset({"deleted", "rejected"}),
    "vpc_peering_connection": frozenset({"deleted", "rejected", "expired"}),
    "vpc_endpoint": frozenset({"deleted", "rejected", "expired"}),
    "vpn_connection": frozenset({"deleted"}),
    "vpn_gateway": frozenset({"deleted"}),
    "customer_gateway": frozenset({"deleted"}),
    "direct_connect_connection": frozenset({"deleted", "rejected"}),
    "direct_connect_virtual_interface": frozenset({"deleted", "rejected"}),
    "direct_connect_gateway": frozenset({"deleted"}),
    "ec2_instance_connect_endpoint": frozenset({"delete-complete"}),
    # A deleted ECS service stays in DescribeServices as INACTIVE for a while
    # (DRAINING = being torn down, kept).
    "ecs_service": frozenset({"inactive"}),
}


def gone(resource_type: str, state: Any) -> bool:
    """Return True if the resource state is excluded from collection.

    resource_type: Resource type
    state: Resource state from the API response

    GONE_STATES defines excluded states by type. Compare states without
    case
    sensitivity. Return False if state is absent or is not excluded.

    This is the ground for a builder to return None. Without a state value
    (partial response) the resource is not assumed gone; nothing is
    invented (invariant 4).
    """
    return str(state or "").lower() in GONE_STATES.get(resource_type, frozenset())


def classify(exc: Exception, api: str) -> tuple[str, Reason]:
    """Classify a query error and return collection status and a Reason.

    exc: Exception raised during the query
    api: Name of the failed query's API

    Classify ClientError using STATUS_BY_ERROR_CODE. Missing credentials
    give
    status error and Reason.code credentials_unavailable. Unclassified
    errors
    give status error and Reason.code api_error. Store the code, API
    name, and
    error message in Reason. Normalize whitespace, omit encoded
    authorization
    tokens, and limit the message to MESSAGE_LIMIT characters.
    """
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")
        status, reason_code = STATUS_BY_ERROR_CODE.get(code, ("error", "api_error"))
    elif isinstance(exc, NoCredentialsError):
        status, reason_code = "error", "credentials_unavailable"
    else:
        status, reason_code = "error", "api_error"
    # Note: mask human session names at the source (ADR 0006 O15 7, approved 2026-12-02); reasons in
    # the structure document are baked into HTML title tips. Mask BEFORE truncating (so no name
    # fragment survives in a cut-off tail). Keep the role name (it is where the fix goes).
    raw = _ENCODED.sub(r"\1(생략)", " ".join(str(exc).split()))
    message = mask_sessions(raw)[:MESSAGE_LIMIT]
    return status, Reason(code=reason_code, api=api, message=message)


# Some EC2 denials (DescribeVpcAttribute and others) append an encoded
# diagnostic string that differs on every call ("Encoded authorization failure
# message: <token>"). Collecting the same denial twice changed only the
# partial_reasons of the node and so the structure fingerprint. The token can
# only be read by a person through sts:DecodeAuthorizationMessage and is
# useless on screen, and keeping it makes the same input give a different
# output (invariant 2). So only the placeholder is kept.
_ENCODED = re.compile(r"(Encoded authorization failure message: )\S+")


# Token keys that APIs without a boto3 paginator put in their responses. The
# request parameter name equals the response key (Direct Connect uses
# nextToken, most other services NextToken, WAFv2 NextMarker; for ListWebACLs
# the request parameter is also NextMarker, botocore model measured
# 2026-10-23). APIs whose request parameter is Marker (CloudFront
# ListVpcOrigins) do not use this path; they loop by hand.
_TOKEN_KEYS = ("NextToken", "nextToken", "NextMarker")


def _manual_pages(
    client: Any, method: str, kwargs: dict[str, Any]
) -> Iterable[dict[str, Any]]:
    """Query API responses using page tokens and yield one page at a
    time.

    client: boto3 client for the query
    method: boto3 client method name
    kwargs: Request parameters for the API call

    Stop when the next token is absent or repeats.

    describe_connections and describe_virtual_interfaces return nextToken
    (up to 100 per page) but boto3 has no paginator for them
    (docs/resource-catalog.md section 5.5-11). Reading only the first page
    would silently drop connection 101 onward; a gap is drawn as absence,
    not failure, which is the worst case.
    """
    call = getattr(client, method)
    params = dict(kwargs)
    seen: set[str] = set()
    while True:
        page = call(**params)
        yield page
        token_key = next((k for k in _TOKEN_KEYS if page.get(k)), None)
        # Stop if the same token comes back. An API that also returns a marker
        # on the last page would otherwise loop forever (WAFv2 NextMarker guard).
        if token_key is None or str(page[token_key]) in seen:
            return
        seen.add(str(page[token_key]))
        params = {**kwargs, token_key: page[token_key]}


def dig(page: dict[str, Any], result_key: str) -> list[Any]:
    """Return the response list identified by result_key.

    page: One API response page
    result_key: Result list key path (for example,
        DistributionList.Items)

    Return an empty list for a missing key, a non-dict intermediate
    value, or
    a non-list final value.

    The key is split on dots to walk nested lists. Assuming flat keys only
    silently yields zero items: CloudFront ListDistributions items live in
    DistributionList.Items (the boto3 paginator result_key itself uses that
    dotted form), and page.get("DistributionList.Items") returns an empty
    list with no exception, so the account is drawn with no distributions.
    A gap looks like absence rather than failure, the worst case (invariant
    4). A flat key is a one-part path and goes through the same code.

    This function does not tell "could not read" from "none". That split is
    made by the caller (classify) and by coverage.
    """
    node: Any = page
    for part in result_key.split("."):
        if not isinstance(node, dict):
            return []
        node = node.get(part)
        if node is None:
            return []
    return list(node) if isinstance(node, list) else []


def pages(
    client: Any, method: str, result_key: str, **kwargs: Any
) -> list[dict[str, Any]]:
    """Combine paginated API query results into one list.

    client: boto3 client for the query
    method: boto3 client method name
    result_key: Result list key path within each response
    kwargs: Request parameters for the API call

    Use response page tokens when boto3 does not provide a paginator.

    Never page by hand at call sites: a gap is a silent defect. result_key
    may contain dots (see dig(), nested lists).
    """
    if client.can_paginate(method):
        pages: Iterable[dict[str, Any]] = client.get_paginator(method).paginate(
            **kwargs
        )
    else:
        pages = _manual_pages(client, method, kwargs)
    items: list[dict[str, Any]] = []
    for page in pages:
        items.extend(dig(page, result_key))
    return items


@dataclass(frozen=True, slots=True)
class Ctx:
    """Store query context and scope for resource account and region
    placement.

    account_id: AWS account ID used to query the API
    region: Region of the query
    scope_accounts: Account IDs included in the collection scope
    scope_regions: Regions included in the collection scope
    """

    account_id: str
    region: str
    scope_accounts: frozenset[str]
    scope_regions: frozenset[str]

    def attribute(
        self, item: dict[str, Any], key: str = "OwnerId"
    ) -> tuple[str, dict[str, Any]]:
        """Return the resource node's account ID and owner account
        attributes.

        item: API response item containing the owner account ID
        key: Response key for the owner account ID (default: OwnerId)

        Use the owner account if it is in scope; otherwise, use the
        querying
        account. Record an out-of-scope owner in owner_account_id when
        it differs
        from the querying account.

        ADR 0002 section 2. An in-scope owner makes shared resources merge
        into one node. An out-of-scope owner is only kept as an attribute
        so that accounts that were never inspected do not appear in the
        diagram.
        """
        raw = item.get(key)
        owner = str(raw) if raw else None
        if owner and owner in self.scope_accounts:
            return owner, {}
        if owner and owner != self.account_id:
            return self.account_id, {"owner_account_id": owner}
        return self.account_id, {}

    def region_node(self, account_id: str | None = None) -> str:
        """Return the region node's Node.id for an account and the query
        region.

        account_id: Account ID to use (self.account_id if omitted)
        """
        return node_id("region", account_id or self.account_id, self.region)

    def canonical_region(self, info: dict[str, Any], owner: str) -> str:
        """Return a region consistent with collection scope and resource
        ownership.

        info: API response containing Region and OwnerId
        owner: Account ID to use for the resource node

        Use the query region if the response region is absent or outside
        scope.
        Also use it when an explicit OwnerId differs from owner.

        ADR 0002 section 2-1. For a cross-region resource (peering) seen
        from both regions to merge into one node, the region axis also
        needs a canonical value. The default is the region the info points
        to, but the node is only placed inside a queried (account, region)
        pair:

        - If that region is out of scope, a region lane that was never
          queried would appear (with empty coverage).
        - If the account of that info differs from the canonical account,
          the canonical account cannot see the resource in that region. For
          example, a peering between a requester and an accepter in
          different accounts and regions only shows up in the accepter
          region response of the accepter account session. Using the
          requester region would place the node at (accepter account,
          requester region), a coordinate with no endpoint at all.
        """
        raw_region = info.get("Region")
        raw_owner = info.get("OwnerId")
        region = str(raw_region) if raw_region else None
        if region is None or region not in self.scope_regions:
            return self.region
        if raw_owner and str(raw_owner) != owner:
            return self.region
        return region


@dataclass(frozen=True, slots=True)
class EdgeDraft:
    """Store a relationship whose target has not yet been resolved to
    Node.id.

    type: Relationship type (for example, route or association)
    source: Source resource's Node.id
    target_native: Native ID, DNS name, or Node.id used to find the
        target
    target_type: Target resource type (skip type checks if None)
    directed: Whether the relationship points from source to target
    attributes: Values to include in Edge.attributes
    disc: Extra value distinguishing a resource pair's links (for
        example, ingress)
    live: Whether to use this relationship for linking (omit if False)
    by_dns: Whether to resolve the target by DNS name
    by_id: Whether to resolve by Node.id (takes precedence over by_dns)
    ref: Name to record for an unresolved target (target_native if
        absent)
    why_attr: Source Node.attributes key for the unresolved reason

    With by_dns=True, target_native is a DNS name (folded with dns_key())
    rather than a native id, and pass 3 looks it up in the dns_name
    attribute index (CloudFront origins give only DNS names, not LB names).
    The two indexes are never merged: LB names and DNS names in one
    namespace would shadow each other.
    With by_id=True (schema 2.10.0), target_native is the node id itself,
    built by the builder from an ARN or same-pair facts (API Gateway VPC
    link NLB ARN, RDS proxy targets, Global Accelerator endpoint ARN). The
    name index (by_native) keeps the first match and so would hide an LB or
    DB with the same name in another account or region; when the ARN states
    account and region, build the id from it.
    ref is the text kept in unresolved_refs on a miss; keeping the raw node
    id would make the screen read "load_balancer/...".
    why_attr, on a miss, adds a "<ref> not_collected" line to that attribute
    of the source node (same shape as unresolved_targets of LBs); no line
    when unset.
    """

    type: str
    source: str
    target_native: str
    target_type: str | None
    directed: bool
    attributes: dict[str, Any]
    disc: str | None = None
    live: bool = True
    by_dns: bool = False
    by_id: bool = False
    ref: str | None = None
    why_attr: str | None = None


def dns_key(name: str) -> str:
    """Normalize a DNS name for comparison.

    name: DNS name to compare

    Strip surrounding whitespace and the trailing dot, convert to
    lowercase,
    and remove a leading dualstack. prefix.

    All three are different text for the same LB: DNS is case-insensitive,
    the trailing dot is FQDN notation, and dualstack.<LB DNS> is the
    IPv4+IPv6 name of the same LB (the CloudFront console offers that form
    in its origin list). Without folding, the same LB would be drawn as a
    load balancer that was not collected.
    """
    key = name.strip().lower().rstrip(".")
    return key.removeprefix("dualstack.")


@dataclass(frozen=True, slots=True)
class TargetRef:
    """Store a registered load balancer target and its health for
    observation.

    target_group: Target group name
    target_group_arn: Target group ARN
    target_type: Registered type (for example, instance, ip, lambda, or
        alb)
    target_id: Native target ID (for example, EC2 ID, IP address, or
        Lambda ARN)
    port: Target port (fall back to the group port, except for Lambda)
    zone: Registration AvailabilityZone (for example, ap-northeast-2a or
        all)
    health: Target health state (None if unknown)
    health_reason: TargetHealth.Reason code from the API response

    Not stored in the structure as is: this is a private draft field
    (NodeDraft.lb_targets), not a node attribute. Pass 3 target linking
    (nettopo.lb_targets) binds these into one load_balancer_target edge per
    target node (ADR 0002 section 8, ADR 0007 decision 6 revised). health
    and health_reason are used only on the state side
    (collect(with_state=True)); health in the structure document would make
    every collection a structure change (invariant 2). health_reason tells
    whether unavailable means health check disabled.
    target_type is the AWS TargetType as is, lowercased. For IP targets a
    zone of all means the target is outside the LB VPC.
    """

    target_group: str
    target_group_arn: str
    target_type: str
    target_id: str
    port: int | None
    zone: str | None
    health: str | None = None
    health_reason: str | None = None


# The five "neither healthy nor unhealthy" branches of LB target health
# (observation 1.15.0 targets) as (state attribute key, observation key). The
# LB node (load_balancer.state_attributes) and the LB to target line
# (nettopo/lb_targets.py) count with the same table, and observe.py copies
# them into observation targets with it. Not used for verdicts: down still
# looks only at healthy and unhealthy.
TARGET_HEALTH_DETAIL: tuple[tuple[str, str], ...] = (
    ("health_check_off_target_count", "health_check_off"),
    ("initial_target_count", "initial"),
    ("draining_target_count", "draining"),
    ("unused_target_count", "unused"),
    ("other_unavailable_target_count", "other_unavailable"),
)
# unavailable plus this Reason = the health check of the target group is turned
# off (the default for Lambda target groups, AWS ELB TargetHealth.Reason).
HEALTH_CHECK_DISABLED = "Target.HealthCheckDisabled"
_DETAIL_BY_STATE = {
    "initial": "initial_target_count",
    "draining": "draining_target_count",
    "unused": "unused_target_count",
}


def health_detail(state: str | None, reason: str | None) -> str | None:
    """Return the count category for a load balancer target's health
    state.

    state: Target health state (for example, initial or unavailable)
    reason: TargetHealth.Reason code from the API response

    Distinguish unavailable using Target.HealthCheckDisabled. Return
    None if
    no count category applies.

    healthy and unhealthy are counted separately, and states not in the
    table (unhealthy.draining and so on) go into no branch: the screen
    reports the difference from total as "other", and an unknown state is
    never forced into a known branch.
    """
    if state == "unavailable":
        return (
            "health_check_off_target_count"
            if reason == HEALTH_CHECK_DISABLED
            else "other_unavailable_target_count"
        )
    return _DETAIL_BY_STATE.get(state or "")


@dataclass(frozen=True, slots=True)
class TargetGroupRef:
    """Store target group configuration regardless of target
    registration.

    name: Target group name
    arn: Target group ARN
    target_type: Registered target type (for example, instance or ip)
    port: Target group port (None if absent)
    cluster: EKS cluster name from the group's elbv2.k8s.aws/cluster tag

    Exists even with zero registered targets (DescribeTargetGroups, schema
    2.8.0). Not stored in the structure as is (private field, like
    TargetRef). Pass 3 uses it to link the LB to resources that hold this
    group as their own (ECS service target_group_arns, Auto Scaling group
    target_group_arns) regardless of the registered count: a service scaled
    to 0 with no registrations is still configured behind this LB
    (nettopo/lb_targets.py).
    cluster is the tag set by the AWS Load Balancer Controller (schema
    2.8.0). None when the tag is absent or could not be read; the LB draft
    then carries a reason, and the partial flag of the LB tells "no tag"
    from "could not read".
    """

    name: str
    arn: str
    target_type: str
    port: int | None
    cluster: str | None = None


@dataclass(slots=True)
class NodeDraft:
    """Store a resource node whose parent and links need collection-wide
    data.

    node: Resource node whose parent and links to resolve
    account_id: Account ID used to query this resource
    region: Region of the resource query
    parents: Candidate parent Node.id values in priority order
    parent_types: Resource types corresponding to parents
    edges: Relationships whose targets are not yet resolved to Node.id
    lb_targets: Registered load balancer targets and their health
    lb_groups: Load balancer target group configuration
    asg_members: Set of EC2 instance IDs in the Auto Scaling group
    shared_native: Whether to merge views with the same type and native
        ID
    private: Temporary data for later processing (for example, EIP owner
        ENIs)

    account_id is the queried account (the key for finding parent failure
    reasons). parent_types says, per parent candidate, which collection
    failed when it is missing. lb_targets and lb_groups are empty for
    everything except LBs; pass 3 finds target nodes and binds them into
    edges. asg_members holds the current instance IDs of an ASG (schema
    2.8.0). They are not stored on the ASG node because they change all the
    time (see the auto_scaling_group.py docstring); pass 3 only uses them to
    set auto_scaling_group_id on those instance nodes. Empty for everything
    except ASGs.
    shared_native lets the builder declare that this response is one of
    several views of a single resource from different (account, region)
    pairs (ADR 0002 section 2-2). When set, collect groups views by native
    id instead of node id and merges them. If the canonical rules (sections
    2 and 2-1) can make both ids equal, use those instead; this is only for
    responses that lack the coordinates of the other side, so no canonical
    id can be computed.
    private carries inputs for pass 3 linking that are not stored in the
    structure (schema 2.10.0): facts like the ENI response of an Elastic
    IP (ENI description and requester are stable across collections but are
    not for the screen) passed to nettopo/relations.py. That file defines
    the keys.
    """

    node: Node
    account_id: str
    region: str
    parents: tuple[str, ...]
    parent_types: tuple[str, ...]
    edges: list[EdgeDraft] = field(default_factory=list)
    lb_targets: tuple[TargetRef, ...] = ()
    lb_groups: tuple[TargetGroupRef, ...] = ()
    asg_members: frozenset[str] = frozenset()
    shared_native: bool = False
    private: dict[str, Any] = field(default_factory=dict)


def alive(state: Any) -> bool:
    """Return True for states eligible for relationship and metric
    queries.

    state: Resource state to check

    DEAD_STATES defines excluded states. Absent and unknown states
    return True.
    """
    return str(state or "").lower() not in DEAD_STATES


def tags_of(
    item: dict[str, Any],
    field_name: str = "Tags",
    key_name: str = "Key",
    value_name: str = "Value",
) -> dict[str, str]:
    """Convert an API tag list to a key-value dictionary.

    Not named tags because builders use tags as a local variable. EC2 and
    ELB use Tags[].Key/Value and Direct Connect uses tags[].key/value; only
    the spelling differs, so one function covers both.

    item: API response item containing the tag list
    field_name: Tag list response key (for example, Tags or TagList)
    key_name: Tag name key (for example, Key)
    value_name: Tag value key (for example, Value)

    Exclude tags missing a key or value field. Return an empty dict if
    the tag
    list is absent.
    """
    return {
        t[key_name]: t[value_name]
        for t in item.get(field_name) or []
        if key_name in t and value_name in t
    }


def sorted_strs(values: Iterable[Any]) -> list[str]:
    """Convert values to strings, deduplicate them, and return a sorted
    list.

    values: Values to convert to strings

    Exclude falsy values such as None, False, 0, and the empty string.
    """
    return sorted({str(v) for v in values if v})


def draft(
    *,
    node: Node,
    ctx: Ctx,
    parents: tuple[str, ...],
    parent_types: tuple[str, ...],
    edges: list[EdgeDraft] | None = None,
    shared_native: bool = False,
    lb_targets: tuple[TargetRef, ...] = (),
    lb_groups: tuple[TargetGroupRef, ...] = (),
    asg_members: frozenset[str] = frozenset(),
    private: dict[str, Any] | None = None,
) -> NodeDraft:
    """Create a NodeDraft from a resource node and collection context.

    node: Collected resource node
    ctx: Query account, region, and collection scope
    parents: Candidate parent Node.id values in priority order (at least
        one)
    parent_types: Resource types corresponding to parents
    edges: Relationships with unresolved targets
    shared_native: Whether to merge later views with the same type and
        native ID
    lb_targets: Registered load balancer targets and their health
    lb_groups: Load balancer target group configuration
    asg_members: Set of EC2 instance IDs in the Auto Scaling group
    private: Temporary data for later processing (stored as a dict copy)

    Set Node.parent_id to the first entry in parents.
    """
    return NodeDraft(
        node=replace(node, parent_id=parents[0]),
        account_id=ctx.account_id,
        region=ctx.region,
        parents=parents,
        parent_types=parent_types,
        edges=edges or [],
        shared_native=shared_native,
        lb_targets=lb_targets,
        lb_groups=lb_groups,
        asg_members=asg_members,
        private=dict(private or {}),
    )
