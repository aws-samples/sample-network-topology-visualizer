"""Collect resources in scope and build Node and Edge objects.

Gather results across accounts and regions before resolving parents and
relationships. Record listing failures and item_count=None in
Snapshot.coverage. A successful empty listing has item_count=0.

Supported scope: the first-tier resource types plus Direct Connect and the
later batches (docs/product-architecture.md section 11, ADR 0010). What becomes
a parent (parent_id), what becomes an edge, and which account owns a shared
resource are defined in docs/adr/0002-resource-and-edge-model.md. Change that
document first before changing the rules.

Invariant 4 is the subject of this file. Walking dozens of accounts and
regions always hits AccessDenied, throttling and unsupported regions. A
failure neither raises and kills the whole run nor gets swallowed as an empty
result; it is recorded in coverage[] with a reason. item_count is None on
failure, because 0 is a different fact ("there were none").

Work runs in three passes, because edges and parents can point at nodes in
other accounts or regions (RAM-shared TGWs, cross-region peering), so they
cannot be settled while walking a single region:

1. _fetch walks the scope product and gathers raw API responses and coverage.
2. Builders turn each response into a _NodeDraft (node + parent candidate
   chain + edge candidates).
3. Resolution runs once the full node id set is known: pick parents and find
   edge targets by native id. Targets that cannot be found are not dropped;
   they are kept in attributes.unresolved_refs of the source node (ADR 0002
   section 5).

ReadOnlyViolation is not caught here. A guard violation is a bug, not a
partial failure.
A response missing a required key raises as is (item["VpcId"]). Recording a
broken API contract as a partial failure would hide the cause; invariant 4 is
about failed calls only.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from . import (
    __version__,
    account_name,
    endpoint_providers,
    lb_targets,
    origins,
    relations,
)
from .deadline import DEADLINE_REASON, Deadline, open_step
from .model import CoverageEntry, Edge, Node, Reason, Scope, Snapshot, node_id

# The seam 2 primitives live in services/base.py. A service module importing
# the collector itself would be circular (collect -> services.elb -> collect).
from .services import REGISTRY, base

# The collector keeps its old private names. Renaming them would break about ten
# harness break anchors at once. Service modules use the public names of base
# directly without aliases; those names are the contract.
ClientFactory = base.ClientFactory
_Ctx = base.Ctx
_EdgeDraft = base.EdgeDraft
_Fetched = base.Fetched
_NodeDraft = base.NodeDraft
_Spec = base.Spec
_classify = base.classify
_pages = base.pages

__all__ = ["SUPPORTED_RESOURCE_TYPES", "ClientFactory", "collect", "utc_now"]

SUPPORTED_RESOURCE_TYPES = (
    "vpc",
    "subnet",
    "route_table",
    "internet_gateway",
    "nat_gateway",
    "transit_gateway",
    "transit_gateway_attachment",
    "vpc_peering_connection",
    "vpc_endpoint",
    "security_group",
    "network_acl",
    "load_balancer",
    "direct_connect_connection",
    "direct_connect_virtual_interface",
    "direct_connect_gateway",
    "ec2_instance",
    "auto_scaling_group",
    "eks_cluster",
    "network_firewall",
    "cloudfront",
    "transit_gateway_route_table",
    "rds_db_instance",
    "ecs_service",
    "sagemaker_notebook_instance",
    "sagemaker_domain",
    "sagemaker_endpoint",
    "ec2_instance_connect_endpoint",
    "vpn_gateway",
    "customer_gateway",
    "vpn_connection",
    "lambda_function",
    "route53_hosted_zone",
    "elasticache_cluster",
    "rds_db_cluster",
    "opensearch_domain",
    "msk_cluster",
    # 2.10.0 (ADR 0002 section 12): Elastic IP, API Gateway (REST and
    # HTTP/WebSocket), RDS proxy, Global Accelerator (global, us-west-2).
    "elastic_ip",
    "api_gateway",
    "api_gateway_v2",
    "rds_db_proxy",
    "global_accelerator",
    # 2.11.0 (ADR 0002 section 13): Cloud WAN core network (global,
    # networkmanager in us-west-2), VPC Lattice service networks and services.
    "core_network",
    "lattice_service_network",
    "lattice_service",
    # 2.12.0 (ADR 0014): WAF web ACL, regional scope and CloudFront scope
    # (global, wafv2 pinned to us-east-1).
    "waf_web_acl",
    "waf_web_acl_global",
)


# Service modules own every list call and builder (seam 2). The two names left
# in the collector are only projections of the registry. Do not list types here
# directly: that breaks "one file = one type" and makes the three-step procedure
# in services/__init__.py false.
_SPECS: dict[str, _Spec] = {rt: service.spec for rt, service in REGISTRY.items()}

# Collection order is fixed regardless of request order: types that can be a
# parent come first (VPC -> subnet -> the rest). Parent resolution happens in
# pass 3 and does not depend on order, but a fixed order is what makes "keep the
# first shared resource seen" deterministic (ADR 0002 section 2).
_COLLECT_ORDER = SUPPORTED_RESOURCE_TYPES

# Number of list calls run concurrently inside one (account, region) pair.
#
# Why concurrent: the monitoring view draws many accounts and regions on one
# screen (confirmed 2026-09-24), so state must cover every cell of that screen.
# A screen that saw only part of it is not the product; the requirement is to
# ask everything at once rather than shrink the scope. Measured (ADR 0004 D2-4):
# the cost per pair was the sequential describe round trips themselves (about
# 0.48 s each, about 5.7 s per pair), and only vpc and load_balancer are slow.
#
# How far it drops: an earlier prediction of about 1.1 s per pair was wrong
# (ADR 0004 D2-5). Measured 2.55 s per pair for tier 1 (3.83 s for tiers 1+2),
# for two reasons: (1) the describe calls of one pair share a single ec2
# client, and the default botocore connection pool is 10, so concurrency does
# not reach the number of types; (2) step 1 below (session and client creation,
# plus sts:AssumeRole for cross-account) stays serial per pair. So 30 accounts x
# 1 region (30 pairs) fits in 120 s, but x 3 regions (90 pairs) takes about
# 350 s and exceeds the 240 s budget. The next target was running pairs
# concurrently, not tier 2 (even with tier 2 at zero, 90 pairs take 234 s, a
# 2.5 percent margin).
#
# This number is the only knob traded against throttling. Raising it increases
# RequestLimitExceeded in target accounts, and those cells show as "could not
# verify" (invariant 4: the run does not die). 12 equals the first-tier type
# count, the minimum that asks for every cell of a screen at once; actual
# concurrency is also capped by the number of types (min).
_FETCH_CONCURRENCY = 12

# Number of (account, region) pairs run concurrently. This was the next target
# named by D2-5, and it multiplies with the per-type concurrency above (max
# in-flight list calls = 8 x 12 = 96).
#
# Why: with only per-type concurrency, the measured cost per pair was 2.55 s
# (tier 1), so 90 pairs take 234 s against the 240 s Lambda timeout (ADR 0004
# D2-1 condition 3), a 2.5 percent margin. Making tier 2 free does not create
# budget, because the remaining serial section is the pair itself (session and
# client creation per pair, plus 11 describes sharing one ec2 client with a
# pool of 10).
#
# Why 8: concurrent pairs each use their own client, so the pool ceiling of 10
# grows with the pair count (per-type concurrency actually approaches 12).
# 8 x 12 = 96 is fine as a thread count, and throttling buckets are per account
# and region, so different pairs rarely hit the same bucket. Measure
# RequestLimitExceeded before raising it; extra denials show as "could not
# verify".
#
# After measuring (ADR 0004 D2-6), raising this is not the next target either.
# Cost per pair split into 0.70 s for the own account versus 2.28 s for other
# accounts. The difference is sts:AssumeRole running serially inside the lock of
# cli._SessionCache (the session key was (account, region), so once per pair).
# Raising this to 16 leaves that queue as is; reduce sessions to one per account
# first.
_PAIR_CONCURRENCY = 8


def utc_now() -> str:
    """RFC3339 (seconds, UTC). A wall-clock exception to invariant 2 (the other one is
    the cut point of the time safety net, `deadline.py`)."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# Phase names of the cut point (logs and `--stats-out`; not written into the document)
PHASE_COLLECT = "collect"
PHASE_LOOKUP = "eni_lookup"


def _need(deadline: Deadline | None, unit: str) -> float:
    if deadline is None:
        return 0.0
    return deadline.needs.pair_chunk_s if unit == "pair" else deadline.needs.lookup_s


def collect(
    scope: Scope,
    client_factory: ClientFactory,
    *,
    tool_version: str = __version__,
    clock: Callable[[], str] = utc_now,
    with_state: bool = False,
    structure_lambdas: tuple[lb_targets.KnownLambda, ...] = (),
    account_names: bool = False,
    deadline: Deadline | None = None,
) -> Snapshot:
    """Return resources, relationships, and collection status for a
    Scope.

    Return a Snapshot.

    `with_state`: put the value of the state probe (`Service.state`) into the node
    attribute `state`. **State stage only.** Warning: do not enable it for
    structure collection. Probe values (RDS `DBInstanceStatus` and so on) change
    from moment to moment and would shake the bytes of the structure document
    (invariant 2); that is why the service files deliberately leave them out of
    the structure attributes.

    `structure_lambdas`: the VPC Lambda functions the structure document read
    (`lb_targets.structure_lambdas`, #152, ADR 0006 decision 15). The state stage
    uses them to redraw the LB -> VPC Lambda (shared ENI) edge with the same id as
    the structure. Warning: state stage only. Passing them to structure
    collection would make the structure document depend on the previous structure
    document (invariant 2). Not used when this run collects `lambda_function`
    (what was just read wins).

    `account_names`: one `account:GetAccountInformation` call per account ->
    account node `name` (user decision 2026-10-28, `account_name.py`). Only the
    structure collection (`cli collect`) enables it; the 5-minute observation does
    not draw names. A denial is not `partial` or `coverage` but the account node
    attribute `name_unread`.

    `deadline`: the time safety net (state stage only, ADR 0011 D12, plan §6.4).
    The unit is one pair chunk or one ENI owner lookup. If the needed time is not
    left before a unit starts, the remaining pairs' (account, region, type) get
    `error` + `timeout`/`nettopo:deadline`, and a remaining lookup takes that
    lookup's "unread" path with the same reason (LB and route table `partial`).
    Warning: the backstop (`DeadlineReached`) is not caught here. The pair chunk
    runs in a thread pool, so it only surfaces after the pool waits for its
    workers (see the `deadline.DeadlineReached` header). Structure collection
    (`cli collect`) receives no deadline, so nothing changes there.
    """
    if structure_lambdas and not with_state:
        raise ValueError("structure_lambdas 는 상태 단(with_state=True) 전용이다")
    unknown = [t for t in scope.resource_types if t not in _SPECS]
    if unknown:
        # Recording "not implemented yet" as skipped in coverage would be
        # indistinguishable from a type the user excluded.
        raise ValueError(
            f"아직 수집할 수 없는 리소스 종류: {', '.join(sorted(unknown))}"
        )

    requested = tuple(t for t in _COLLECT_ORDER if t in scope.resource_types)
    scope_accounts = frozenset(scope.account_ids)
    scope_regions = frozenset(scope.regions)

    containers: list[Node] = []
    drafts: list[_NodeDraft] = []
    coverage: list[CoverageEntry] = []
    failures: dict[tuple[str, str, str], Reason] = {}

    # Container nodes (account, region) need no calls, so they are built first in
    # scope order. However the pairs below complete, this list stays stable
    # (invariant 2).
    pairs: list[_Ctx] = []
    for account_id in scope.account_ids:
        containers.append(
            Node(
                id=node_id("account", account_id),
                type="account",
                account_id=account_id,
                region=None,
            )
        )
        for region in scope.regions:
            containers.append(
                Node(
                    id=node_id("region", account_id, region),
                    type="region",
                    account_id=account_id,
                    region=region,
                    name=region,
                    parent_id=node_id("account", account_id),
                )
            )
            pairs.append(
                _Ctx(
                    account_id=account_id,
                    region=region,
                    scope_accounts=scope_accounts,
                    scope_regions=scope_regions,
                )
            )

    # Note: **running in chunks is for memory.** Launching every pair at once keeps the raw API
    # responses of all pairs alive at the same time: one 145-node pair is ~0.5 MB, so 510 pairs
    # are ~250 MB. The state stage runs in Lambda (ADR 0004 D2-1), where the memory limit is the
    # budget. Finishing one chunk **through assembly** before launching the next bounds the live
    # raw responses to `_PAIR_CONCURRENCY` pairs.
    # The only cost of breaking overlap at chunk boundaries is "each chunk waits for its slowest pair".
    chunks = _chunks(pairs, _PAIR_CONCURRENCY)
    for index, chunk in enumerate(chunks):
        if not open_step(deadline, PHASE_COLLECT, index, _need(deadline, "pair")):
            # Time safety net: from this chunk to the end is an "area that could not be checked"
            # (invariant 4; a silent empty graph is the worst outcome). Each cell gets a reason.
            for ctx in (c for rest in chunks[index:] for c in rest):
                for resource_type in requested:
                    coverage.append(
                        CoverageEntry(
                            ctx.account_id,
                            ctx.region,
                            resource_type,
                            "error",
                            DEADLINE_REASON,
                            None,
                        )
                    )
                    failures[(ctx.account_id, ctx.region, resource_type)] = (
                        DEADLINE_REASON
                    )
            break
        for ctx, (items, region_coverage, region_failures) in zip(
            chunk,
            _fetch_pairs(chunk, client_factory, requested),
            strict=True,
        ):
            # Assembly runs in request order (= scope order). Running in completion
            # order would let coverage rows and node order change with network
            # latency and break invariant 2 (same reason as step 3 of _fetch, at the
            # pair level).
            coverage.extend(region_coverage)
            failures.update(region_failures)
            for resource_type in requested:
                build = _BUILDERS[resource_type]
                for item in items.get(resource_type, ()):
                    draft = build(item.payload, ctx)
                    if draft is None:
                        continue
                    probe = _STATE_PROBES.get(resource_type) if with_state else None
                    if probe is not None:
                        value = probe(item.payload)
                        if value is not None:
                            draft.node = replace(
                                draft.node,
                                attributes={**draft.node.attributes, "state": value},
                            )
                    extra = _STATE_ATTRIBUTES.get(resource_type) if with_state else None
                    if extra is not None:
                        values = extra(item.payload)
                        if values:
                            draft.node = replace(
                                draft.node,
                                attributes={**draft.node.attributes, **values},
                            )
                    if item.reasons:
                        # A follow-up call failed for this resource. Keep the node
                        # and mark it as only partly read. Drawing it silently as a
                        # complete node would make people conclude "no listeners"
                        # (invariant 4).
                        draft.node = replace(
                            draft.node,
                            partial=True,
                            partial_reasons=draft.node.partial_reasons + item.reasons,
                        )
                    drafts.append(draft)

    # ENIs of LB private-IP targets. Only after all pairs are done do we know "which collected VPC
    # that IP lives in" (see the `lb_targets.py` header).
    # Both lookups are units that call AWS (plan §6.4; found by an independent review). Without
    # enough time, the lookup's "unread" path gets the deadline reason.
    found = lb_targets.lookup(
        drafts,
        client_factory,
        cut=not open_step(deadline, PHASE_LOOKUP, 0, _need(deadline, "lookup")),
    )
    # Owners of route `eni-` targets (NAT instances, appliances; 2.8.0, P2-2). Asked after all
    # pairs for the same reason.
    routes = lb_targets.route_lookup(
        drafts,
        client_factory,
        cut=not open_step(deadline, PHASE_LOOKUP, 1, _need(deadline, "lookup")),
    )
    nodes, edges = _resolve(
        containers,
        drafts,
        failures,
        found=found,
        scope=scope,
        with_state=with_state,
        routes=routes,
        seeded=() if "lambda_function" in requested else structure_lambdas,
    )
    if account_names:
        nodes = account_name.apply(
            nodes, account_name.read(scope.account_ids, client_factory)
        )
    return Snapshot(
        collected_at=clock(),
        tool_version=tool_version,
        scope=scope,
        nodes=tuple(nodes),
        edges=tuple(edges),
        coverage=tuple(coverage),
    )


# ---------------------------------------------------------------- pass 1: calls

_Pair = tuple[
    dict[str, list[_Fetched]],
    list[CoverageEntry],
    dict[tuple[str, str, str], Reason],
]


def _chunks(pairs: list[_Ctx], size: int) -> list[list[_Ctx]]:
    return [pairs[i : i + size] for i in range(0, len(pairs), size)]


def _fetch_pairs(
    chunk: list[_Ctx],
    client_factory: ClientFactory,
    requested: Sequence[str],
) -> list[_Pair]:
    """Collect account-region pairs in parallel and return results in
    order.

    Results come back in the order given, not the order received. Using
    pool.map is the contract: switching to as_completed would make assembly
    see completion order and break invariant 2. Determinism must not depend on
    who finished first.

    Exceptions are not swallowed. ReadOnlyViolation (invariant 1) and response
    contract violations are not caught inside _fetch, so list() re-raises them.
    They are bugs, not partial failures.
    """
    if len(chunk) == 1:
        # One pair means no thread. This is the most common shape for the local
        # CLI, and a stack trace that does not cross a thread boundary is easier
        # to debug.
        return [_fetch(chunk[0], client_factory, requested)]

    def one_pair(ctx: _Ctx) -> _Pair:
        return _fetch(ctx, client_factory, requested)

    with ThreadPoolExecutor(
        max_workers=len(chunk), thread_name_prefix="nettopo-pair"
    ) as pool:
        return list(pool.map(one_pair, chunk))


def _client_key(ctx: _Ctx, resource_type: str) -> tuple[str, str]:
    """Return the key of the client for the list call of this type.

    The key is (boto3 service, region): the region of Spec.region when set,
    otherwise the collection region.
    """
    spec = _SPECS[resource_type]
    return spec.service, spec.region or ctx.region


def _fetch(
    ctx: _Ctx,
    client_factory: ClientFactory,
    requested: Sequence[str],
) -> tuple[
    dict[str, list[_Fetched]],
    list[CoverageEntry],
    dict[tuple[str, str, str], Reason],
]:
    items: dict[str, list[_Fetched]] = {}
    coverage: list[CoverageEntry] = []
    failures: dict[tuple[str, str, str], Reason] = {}
    clients: dict[str, Any] = {}
    # Remembered per service. Letting an elbv2 entry failure mark ec2 resources
    # as denied would be a misdiagnosis.
    client_failures: dict[str, tuple[str, Reason]] = {}

    def fail(resource_type: str, status: str, reason: Reason) -> None:
        coverage.append(
            CoverageEntry(
                ctx.account_id, ctx.region, resource_type, status, reason, None
            )
        )
        failures[(ctx.account_id, ctx.region, resource_type)] = reason

    # Step 1: clients are created sequentially. botocore client creation is not
    # thread safe, and on the cross-account path this is where sts:AssumeRole is
    # called (cli._SessionCache.client). There are few distinct services, so this
    # step is a handful of round trips and gains nothing from parallelism. Clients
    # for follow-up calls into other services (Service.peer_enrich, for example
    # RDS -> EC2 ENI) are created here too.
    # A service pinned to a region (Spec.region, for example Global Accelerator in
    # us-west-2) is created in that region regardless of the collection region.
    # The client key is (service, region) since 2.12.0 (WAF): wafv2 is called in
    # two regions, us-east-1 for CloudFront-scope web ACLs (waf_web_acl_global)
    # and the collection region for regional web ACLs and the ALB web ACL
    # follow-up. Keying by service name alone would let one region overwrite the
    # other and ask us-east-1 about an ALB in ap-northeast-2 (test_waf.py checks
    # this).
    wanted = [_client_key(ctx, rt) for rt in requested]
    for resource_type in requested:
        service = REGISTRY.get(resource_type)
        if service is not None:
            wanted.extend((peer, ctx.region) for peer, _ in service.peer_enrich)
    for key in wanted:
        if key in clients or key in client_failures:
            continue
        boto_service, client_region = key
        try:
            clients[key] = client_factory(ctx.account_id, client_region, boto_service)
        except (ClientError, BotoCoreError) as exc:
            # Failing to even create a client (credentials, cross-account entry) is a
            # partial failure too. The failed API name comes from the exception: the
            # factory calls sts:AssumeRole, and a fixed string would make users
            # conclude that EC2 permissions are missing (measured 2026-09-14).
            # Remembered per service: an elbv2 entry failure must not mark ec2
            # resources as denied.
            operation = getattr(exc, "operation_name", None)
            api = f"sts:{operation}" if operation else "nettopo:client_factory"
            client_failures[key] = _classify(exc, api)

    def one(
        resource_type: str,
    ) -> tuple[list[_Fetched], int, tuple[str, Reason] | None]:
        """Run the list call (and follow-up calls) for one type.

        Runs in a thread and touches no shared state. Not writing coverage or
        failures here is the key point: appending from threads would record
        completion order and break invariant 2 (same input, same bytes). Only
        results are returned; step 3 assembles them in request order.
        """
        spec = _SPECS[resource_type]
        client = clients[_client_key(ctx, resource_type)]
        try:
            got = _pages(client, spec.method, spec.result_key, **dict(spec.params))
        except (ClientError, BotoCoreError) as exc:
            return [], 0, _classify(exc, spec.api)
        fetched = [_Fetched(payload) for payload in got]
        service = REGISTRY.get(resource_type)
        if service is not None and service.enrich is not None:
            # Follow-up calls (ELB listeners and target groups). Failures come back
            # as per-item reasons, not exceptions; coverage keeps saying the list
            # call succeeded (the item count also follows the list call).
            try:
                fetched = service.enrich(client, fetched)
            except base.ListingFailed as exc:
                # A type whose nodes are first learned from the follow-up call (ECS
                # services). Drawing only some of them would read as "none", so the
                # whole type is recorded as failed (see the ListingFailed header).
                return [], 0, (exc.status, exc.reason)
        for peer, join in service.peer_enrich if service is not None else ():
            # Narrow using another service (RDS -> EC2 ENI, LB -> wafv2, LB -> ec2
            # endpoint services). If entry into that service failed, the reason is
            # passed instead of a client: items stay and only get the reason
            # (invariant 4).
            failed = client_failures.get((peer, ctx.region))
            fetched = join(
                clients.get((peer, ctx.region)), fetched, failed[1] if failed else None
            )
        return fetched, len(got), None

    # Step 2: list calls run concurrently. A botocore client is thread safe for
    # calls once created, and the invariant 1 guard hook is attached to the
    # client, so it applies from any thread (awsguard.py). Services whose entry
    # failed are not called.
    todo = [rt for rt in requested if _client_key(ctx, rt) not in client_failures]
    done: dict[str, tuple[list[_Fetched], int, tuple[str, Reason] | None]] = {}
    if todo:
        with ThreadPoolExecutor(
            max_workers=min(len(todo), _FETCH_CONCURRENCY),
            thread_name_prefix="nettopo-fetch",
        ) as pool:
            done = dict(zip(todo, pool.map(one, todo), strict=True))

    # Step 3: assembly runs again in request order. This fixes the row order of
    # coverage, which must be byte identical to a sequential implementation
    # (test_determinism).
    for resource_type in requested:
        failure = client_failures.get(_client_key(ctx, resource_type))
        if failure is not None:
            fail(resource_type, failure[0], failure[1])
            continue
        fetched, count, failed = done[resource_type]
        if failed is not None:
            fail(resource_type, failed[0], failed[1])
            continue
        items[resource_type] = fetched
        coverage.append(
            CoverageEntry(ctx.account_id, ctx.region, resource_type, "ok", None, count)
        )
    return items, coverage, failures


# ---------------------------------------------------------------- pass 2: builders
#
# Every builder lives in a service module (services/<type>.py, seam 2). The
# collector only projects the registry. Writing a function into this dict
# directly breaks the rule "one file = one type".
_BUILDERS: dict[str, Callable[[dict[str, Any], _Ctx], _NodeDraft | None]] = {
    rt: service.build for rt, service in REGISTRY.items()
}
_STATE_PROBES: dict[str, Callable[[dict[str, Any]], str | None]] = {
    rt: service.state for rt, service in REGISTRY.items() if service.state is not None
}
_STATE_ATTRIBUTES: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    rt: service.state_attributes
    for rt, service in REGISTRY.items()
    if service.state_attributes is not None
}


# ---------------------------------------------------------------- pass 3: resolution


def _edge_id(edge_type: str, source: str, target: str, disc: str | None) -> str:
    """Build a string for Edge.id.

    Pattern: <type>|<source>|<target>[|<disc>]
    Node ids use "/" but never "|", so "|" as the separator keeps the id
    unique without parsing.
    """
    parts = [edge_type, source, target]
    if disc:
        parts.append(disc)
    return "|".join(parts)


def _resolve(
    containers: list[Node],
    drafts: list[_NodeDraft],
    failures: dict[tuple[str, str, str], Reason],
    *,
    found: lb_targets.Lookup | None = None,
    scope: Scope | None = None,
    with_state: bool = False,
    routes: lb_targets.RouteLookup | None = None,
    seeded: tuple[lb_targets.KnownLambda, ...] = (),
) -> tuple[list[Node], list[Edge]]:
    ids: set[str] = {n.id for n in containers}
    # One AWS resource seen from two sides is one node. Usually the canonical
    # rules (ADR 0002 sections 2 and 2-1) give both sides the same node id, so
    # grouping by id is enough (keep the first seen; scope traversal order is
    # fixed, so this stays deterministic).
    # Exception: responses a builder flags as shared_native (section 2-2). A TGW
    # peering attachment response lacks the peer region, so the canonical region
    # cannot be computed and the ids diverge. Only then group by native id and
    # merge the views. Keeping only the first and dropping the rest would also
    # drop the edges of the losing view, and the line to the far TGW would vanish
    # (measured 2026-09-26: the sole cause of one missing line and two duplicates
    # on a real account).
    groups: dict[tuple[str, str], list[_NodeDraft]] = {}
    order: list[tuple[str, str]] = []
    for draft in drafts:
        if draft.node.id in ids:
            # A resource node whose id collides with a container (account, region)
            # id violates the contract, so it is dropped.
            continue
        key = (
            (draft.node.type, draft.node.native_id)
            if draft.shared_native and draft.node.native_id
            else (draft.node.type, draft.node.id)
        )
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(draft)

    kept: list[_NodeDraft] = [
        _merge_views(groups[key]) if groups[key][0].shared_native else groups[key][0]
        for key in order
    ]
    ids.update(d.node.id for d in kept)

    by_native: dict[str, str] = {}
    # The DNS name index is a separate dict (EdgeDraft.by_dns). The keep-first-seen
    # rule is the same.
    by_dns: dict[str, str] = {}
    for draft in kept:
        native = draft.node.native_id
        if native and native not in by_native:
            by_native[native] = draft.node.id
        dns = draft.node.attributes.get("dns_name")
        if isinstance(dns, str) and dns:
            by_dns.setdefault(base.dns_key(dns), draft.node.id)
        # CloudFront distribution domains (2.8.0): a Route 53 alias record that
        # points at a distribution is looked up in the same index.
        if draft.node.type == "cloudfront":
            cf = draft.node.attributes.get("domain_name")
            if isinstance(cf, str) and cf:
                by_dns.setdefault(base.dns_key(cf), draft.node.id)

    # LB -> targets (ADR 0002 section 8). Joined only after every target node id is
    # settled; Lambda and external IP nodes are built here.
    joined = (
        lb_targets.join(
            kept, ids, by_native, found, scope, with_state=with_state, seeded=seeded
        )
        if found is not None and scope is not None
        else None
    )
    nodes: list[Node] = list(containers)
    edge_drafts: list[_EdgeDraft] = []
    for draft in kept:
        nodes.append(_with_parent(draft, ids, failures))
        edge_drafts.extend(draft.edges)
    if joined is not None:
        ids.update(d.node.id for d in joined.nodes)
        nodes.extend(_with_parent(d, ids, failures) for d in joined.nodes)

    # Route -> ENI owner (2.8.0): connect eni- targets to their owner node. The ENI
    # is appended to the edge id (disc) so two ENIs of the same owner do not
    # collapse into one edge and lose their destination, and attribute via_eni
    # records which ENI the route goes through. Routes that cannot be connected get
    # a reason on their table.
    route_why: dict[str, set[str]] = {}
    if routes is not None and routes.asked:
        owners, route_why = lb_targets.route_owners(kept, ids, by_native, routes)
        if owners:
            edge_drafts = [
                replace(
                    d,
                    disc=d.target_native,
                    attributes={**d.attributes, "via_eni": d.target_native},
                )
                if d.type == "route" and d.target_native in owners
                else d
                for d in edge_drafts
            ]
            by_native = {**by_native, **owners}
    # 2.10.0 (ADR 0002 section 12-2): Elastic IP owners (instance or ENI owner).
    # Global Accelerator EIP endpoints (section 12-5) connect to that owner: an EIP
    # is a row in the info panel of its owner, not a card, so it cannot be the end
    # of a line.
    eips = relations.eip_owners(kept, ids, by_native)
    why: dict[tuple[str, str], set[str]] = {}
    unresolved_pre: dict[str, set[str]] = {}
    edge_drafts = _via_eip(edge_drafts, eips, ids, why, unresolved_pre)
    edges, unresolved = _resolve_edges(edge_drafts, by_native, by_dns, ids, why)
    for source, refs in unresolved_pre.items():
        unresolved.setdefault(source, set()).update(refs)
    edges.extend(eips.edges)
    # CloudFront origins: S3 (derived node) and custom domain -> Route 53 alias ->
    # LB (2.8.0, origins.py).
    cf = origins.join(kept, ids, by_dns, {e.id for e in edges})
    if cf.nodes:
        ids.update(d.node.id for d in cf.nodes)
        nodes.extend(_with_parent(d, ids, failures) for d in cf.nodes)
    edges.extend(cf.edges)
    if joined is not None:
        edges.extend(joined.edges)
        for source, natives in joined.unresolved.items():
            unresolved.setdefault(source, set()).update(natives)
        if joined.reasons:
            nodes = [_with_target_reasons(n, joined.reasons.get(n.id)) for n in nodes]
    # GWLB endpoint -> the LB that provides its service (2.8.0, ADR 0002 section 9).
    # Joined by service name once every node id is settled.
    provided = endpoint_providers.join(kept, ids)
    edges.extend(provided.edges)
    # WAF web ACL -> ALB and CloudFront (2.12.0, ADR 0014), joined from attributes
    # on the target side. API Gateway lines are built by the web ACL builder.
    edges.extend(relations.waf_protections(kept, ids))
    for source, names in provided.unresolved.items():
        unresolved.setdefault(source, set()).update(names)
    if route_why:
        nodes = [
            replace(
                n,
                attributes={
                    **n.attributes,
                    lb_targets.ROUTE_ENI_ATTR: sorted(route_why[n.id]),
                },
            )
            if n.id in route_why
            else n
            for n in nodes
        ]
    # Auto Scaling group of each instance (2.8.0): lets the view fold LB -> instance
    # lines into an ASG line (lb_targets.memberships).
    members = lb_targets.memberships(kept, ids)
    if members:
        nodes = [_with_asg(n, members.get(n.id)) for n in nodes]
    if unresolved:
        nodes = [_with_unresolved(n, unresolved.get(n.id)) for n in nodes]
    if eips.why or why:
        nodes = [_with_why(n, eips.why.get(n.id), why) for n in nodes]
    return nodes, edges


def _via_eip(
    drafts: list[_EdgeDraft],
    eips: relations.EipOwners,
    ids: set[str],
    why: dict[tuple[str, str], set[str]],
    unresolved: dict[str, set[str]],
) -> list[_EdgeDraft]:
    """Move edge drafts that end at an Elastic IP node to the owner of that EIP.

    This covers Global Accelerator EIP endpoints. If the EIP was collected but
    has no owner (not associated, or owner not found), the draft is dropped and
    a reason line "<ref> eip_no_owner" is left, which keeps it apart from "not
    collected". If the EIP was not collected, the draft is kept as is and pass 3
    records it as not_collected.
    """
    out: list[_EdgeDraft] = []
    for d in drafts:
        if not (d.by_id and d.target_native.startswith("elastic_ip/")):
            out.append(d)
            continue
        owner = eips.owner.get(d.target_native)
        alloc = d.target_native.rsplit("/", 1)[-1]
        if owner:
            out.append(
                replace(
                    d,
                    target_native=owner,
                    attributes={**d.attributes, "via_eip": alloc},
                )
            )
        elif d.target_native in ids:
            unresolved.setdefault(d.source, set()).add(d.ref or alloc)
            if d.why_attr:
                why.setdefault((d.source, d.why_attr), set()).add(
                    f"{d.ref or alloc} eip_no_owner"
                )
        else:
            out.append(d)
    return out


def _with_why(
    node: Node, eip_line: str | None, why: dict[tuple[str, str], set[str]]
) -> Node:
    """Merge reason lines.

    Lines the builder set (out of scope and so on) are merged with lines pass 3
    found (not collected), sorted and without duplicates.
    """
    attrs = dict(node.attributes)
    changed = False
    if eip_line:
        attrs[relations.EIP_WHY_ATTR] = eip_line
        changed = True
    for (source, attr), lines in why.items():
        if source != node.id:
            continue
        attrs[attr] = sorted(set(attrs.get(attr) or []) | lines)
        changed = True
    return replace(node, attributes=attrs) if changed else node


def _with_asg(node: Node, asg: str | None) -> Node:
    """Set the id of the ASG node that currently owns this instance (2.8.0).

    The ASG node itself carries no instance list (see the
    auto_scaling_group.py header).
    """
    if not asg:
        return node
    return replace(node, attributes={**node.attributes, "auto_scaling_group_id": asg})


def _with_target_reasons(node: Node, lines: set[str] | None) -> Node:
    """Set reasons for LB targets that could not be connected.

    Lines are "<target id> <reason>", sorted. The view uses them to say which
    target belongs to a service that is not collected.
    """
    if not lines:
        return node
    return replace(
        node, attributes={**node.attributes, "unresolved_targets": sorted(lines)}
    )


def _merge_views(views: list[_NodeDraft]) -> _NodeDraft:
    """Merge attributes and relationships for resources seen across
    scopes.

    Several views of the same resource become one node (ADR 0002 section 2-2).
    A single view is returned untouched.

    The winner is the smallest (account, region), not the first seen. Picking
    the first seen would move the card to another lane just because the order
    of accounts or regions in scope changed: same AWS state, different output.
    Edges of the losing views are moved onto the winner. TGW peering draws a
    line from each view to its own TGW, so dropping a losing view would lose the
    line to the far TGW (that was the original symptom). The fact that is kept
    is attributes.merged_from = the other (account, region) pairs that saw this
    resource.
    """
    if len(views) == 1:
        return views[0]
    ordered = sorted(views, key=lambda d: (d.node.account_id, d.node.region or ""))
    win, *losers = ordered
    attributes: dict[str, Any] = dict(win.node.attributes)
    tags: dict[str, str] = dict(win.node.tags)
    reasons: list[Reason] = list(win.node.partial_reasons)
    for other in losers:
        for key, value in other.node.attributes.items():
            attributes.setdefault(key, value)
        for key, value in other.node.tags.items():
            if key == "Name":
                continue  # Name tag only from the winning account (see name below)
            tags.setdefault(key, value)
        for reason in other.node.partial_reasons:
            if reason not in reasons:
                reasons.append(reason)
    # Only other coordinates, each once. Two views from the same (account, region)
    # would otherwise list the own coordinate of the winner.
    home = (win.node.account_id, win.node.region)
    attributes["merged_from"] = sorted(
        {
            f"{d.node.account_id}/{d.node.region}"
            for d in losers
            if (d.node.account_id, d.node.region) != home
        }
    )
    seen: set[tuple[str, str, str | None, str | None]] = set()
    edges: list[_EdgeDraft] = []
    for view in ordered:
        for edge in view.edges:
            key = (edge.type, edge.target_native, edge.target_type, edge.disc)
            if key in seen:
                continue
            seen.add(key)
            edges.append(replace(edge, source=win.node.id))
    return replace(
        win,
        node=replace(
            win.node,
            # Name = only the Name tag of the winning account (user decision
            # 2026-10-25, same as the console). Peering attachment Name tags are set
            # per account. Borrowing the name of the other account when the winner
            # has none would show a name on our screen while the console of the
            # winning account shows "-" (observed on the dev accounts).
            name=win.node.name,
            attributes=attributes,
            tags=tags,
            partial=any(d.node.partial for d in ordered),
            partial_reasons=tuple(reasons),
        ),
        edges=edges,
    )


def _with_parent(
    draft: _NodeDraft,
    ids: set[str],
    failures: dict[tuple[str, str, str], Reason],
) -> Node:
    node = draft.node
    for index, candidate in enumerate(draft.parents):
        if candidate not in ids:
            continue
        if index == 0:
            return node
        # A candidate was skipped. If a skipped candidate is unknown because its
        # collection failed, record the reason; the renderer uses it to show the
        # node as incomplete (invariant 4).
        for skipped in draft.parent_types[:index]:
            reason = failures.get((draft.account_id, draft.region, skipped))
            if reason is not None:
                return replace(
                    node,
                    parent_id=candidate,
                    partial=True,
                    partial_reasons=node.partial_reasons + (reason,),
                )
        return replace(node, parent_id=candidate)
    # The last candidate in the chain is always the region node, which always
    # exists.
    raise AssertionError(f"부모 후보가 모두 없다: {node.id} ← {draft.parents}")


def _with_unresolved(node: Node, natives: set[str] | None) -> Node:
    if not natives:
        return node
    return replace(
        node,
        attributes={**node.attributes, "unresolved_refs": sorted(natives)},
    )


def _resolve_edges(
    drafts: list[_EdgeDraft],
    by_native: dict[str, str],
    by_dns: dict[str, str],
    ids: set[str],
    why_out: dict[tuple[str, str], set[str]] | None = None,
) -> tuple[list[Edge], dict[str, set[str]]]:
    edges: dict[str, Edge] = {}
    unresolved: dict[str, set[str]] = {}
    # (source node id, attribute name) -> reason lines (EdgeDraft.why_attr).
    # Dropped when nobody receives them.
    why: dict[tuple[str, str], set[str]] = {} if why_out is None else why_out
    for draft in drafts:
        if not draft.live:
            # Attachments and peerings in a dead state draw no line (ADR 0002
            # section 3).
            continue
        if draft.by_id:
            # The builder built the node id itself (ARN, same pair). Connect only
            # when that id exists in this snapshot.
            target = draft.target_native if draft.target_native in ids else None
        else:
            target = (by_dns if draft.by_dns else by_native).get(draft.target_native)
        if target is None or (
            draft.target_type is not None
            and not target.startswith(f"{draft.target_type}/")
        ):
            # Do not create an edge with a broken reference, but do not drop it
            # silently either (ADR 0002 section 5).
            unresolved.setdefault(draft.source, set()).add(
                draft.ref or draft.target_native
            )
            if draft.why_attr:
                why.setdefault((draft.source, draft.why_attr), set()).add(
                    f"{draft.ref or draft.target_native} not_collected"
                )
            continue
        if draft.source not in ids:  # defensive: a nodeless edge breaks the contract
            continue
        edge_id = _edge_id(draft.type, draft.source, target, draft.disc)
        if edge_id in edges:
            continue
        edges[edge_id] = Edge(
            id=edge_id,
            type=draft.type,
            source=draft.source,
            target=target,
            directed=draft.directed,
            attributes=dict(draft.attributes),
        )
    return list(edges.values()), unresolved
