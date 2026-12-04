"""Resolve load balancer targets and route ENI targets to resources.

Resolve private IP owners from ENIs in the target VPC and collected
resources. Omit unresolved relationships and return references and
reasons.
Use registrations for topology and target health for observations.

This builds the `load_balancer_target` edge (schema 2.7.0, ADR 0002 section 8,
ADR 0007 decision 6 revised). User decision 2026-10-20: every LB target is
drawn as a line per target kind; the identity of a target belongs to the
structure (register and deregister are structure changes); health belongs to
the state layer only. `collect.py` calls this file in two places:

1. `lookup()`, after pass 1 and before pass 3. For private IP targets
   (`TargetType = ip`) it asks `ec2:DescribeNetworkInterfaces` for the owner
   ENI in the (account, region) of the VPC where that IP lives (once per VPC,
   `vpc-id` + `addresses.private-ip-address` filters, 100 at a time). This
   cannot happen while one pair is being collected: an AZ `all` target (an IP
   outside the LB VPC) can sit in another account VPC behind peering or TGW,
   and that VPC CIDR is only known after every pair is done. A denial attaches
   a reason to the LB that asked for that IP (invariant 4).
2. `join()`, inside pass 3 (`_resolve`). Once all node ids are final, each
   target is resolved to a node and grouped into one edge per (LB, target
   node). This is the same rule as grouping routes per target (ADR 0002
   section 4): 30 ECS task IPs give one `ecs_service` line. Task IPs change on
   every deployment, so per-IP lines would make each deployment look like a
   structure change.

Resolution per target type (the table in
`docs/adr/0002-resource-and-edge-model.md` section 8 is canonical):

| TargetType | `Target.Id` | node it links to |
|---|---|---|
| `instance` | `i-...` | `ec2_instance` (instance ids do not collide across accounts, so the native index is used) |
| `alb` | ALB ARN | `load_balancer` (id built from the account, region and name in the ARN) |
| `lambda` | function ARN | `lambda_function`, a minimal node built by this file (name, account, region; only inside the collection scope) |
| `ip` | private IP | the ENI owner (order below); an AZ `all` IP that falls in no collected VPC becomes an `external_ip` node built here |

The resource that claims the group comes first (2.8.0, user decision
2026-10-20 P1-1, `_Index.claimer`): if exactly one ECS service lists the
target group in its `target_group_arns`, every registration in that group
goes to that one service line regardless of target type (task IPs, or
container instances for ECS on EC2 bridge mode). The line exists even with
zero registrations (the LB draft `lb_groups`, `target_count` 0).

Owner order for an IP (user direction 2026-10-20, earlier wins): (the group
claimer above) -> VPC endpoint (ENI type, `vpce-` in the description) -> RDS
(requester `amazon-rds`; a single DB in that VPC and AZ, or if several, their
cluster when they all belong to one cluster, 2.9.0) -> ElastiCache (2.9.0,
cluster id word in the description) -> OpenSearch (2.9.0, domain name word in
the description) -> MSK (2.9.0, broker ENI id, otherwise the cluster ARN word
in the description) -> EKS (VPC CNI tags, `Amazon EKS <name>`) -> EC2 (the
instance the ENI is attached to) -> another LB (description
`ELB app|net|gwy/<name>/...`) -> EIC and SageMaker (when the description
carries that resource id). If no owner is found, no node is invented: the
target id stays in the LB `unresolved_refs`, and `unresolved_targets` gets
"`<target id> <why>`" (why = `not_collected`, `not_in_scope`, `no_eni`,
`eni_unread`, `ambiguous`, or for a service we do not collect its service code
such as `elasticache` or `opensearch`, so the screen can say "target: 10.x
(ElastiCache, a service not collected)").

Determinism (invariant 2): independent of input order. Targets arrive sorted
by (group, ARN, id, port) (`load_balancer._ref_key`), edges and nodes are
emitted in id order, and list attributes are sorted. ENI responses are walked
in `NetworkInterfaceId` order.
Read only (invariant 1): the only API called is `DescribeNetworkInterfaces`,
through the same guarded client factory.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from .deadline import DEADLINE_REASON
from .model import Edge, Node, Reason, Scope, node_id, split_node_id
from .services.base import (
    TARGET_HEALTH_DETAIL,
    ClientFactory,
    NodeDraft,
    TargetRef,
    alive,
    classify,
    health_detail,
    pages,
)

ENI_API = "ec2:DescribeNetworkInterfaces"
EDGE_TYPE = "load_balancer_target"
# Number of filter values per call. AWS does not document a limit on filter
# values, so keep chunks small to avoid a "too many" rejection.
_IP_CHUNK = 100
# AZ `all` means "an IP outside the LB VPC" (ELB docs, `RegisterTargets`). Any
# other value is the name of an AZ inside the LB VPC.
_OUTSIDE = "all"
# Cluster tag on ENIs created by the VPC CNI, plus the EKS managed node ENI tags
# (earlier wins).
_EKS_TAGS = (
    "cluster.k8s.amazonaws.com/name",
    "eks:cluster-name",
    "aws:eks:cluster-name",
)
_ELB_DESC = re.compile(r"^ELB (?:app|net|gwy)/([^/]+)/")
_TOKEN = re.compile(r"\b((?:vpce|eice)-[0-9a-f]{8,})\b")
# Lambda function ENI description: `AWS Lambda VPC ENI-<function name>-<uuid>`.
# A function name can contain `-`, so the trailing uuid is stripped.
_LAMBDA_DESC = re.compile(
    r"^AWS Lambda VPC ENI-(.+)-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


@dataclass(frozen=True, slots=True)
class KnownLambda:
    """Store Lambda placements used to resolve ENI owners.

    node_id: Lambda resource's Node.id
    account_id: Lambda resource's account ID
    region: Lambda resource's region
    name: Function name
    arn: Function ARN
    subnet_ids: Subnet IDs configured on the function
    security_group_ids: Security group IDs configured on the function

    One VPC Lambda function the structure document already read (#152, ADR
    0006 decision 15). The state layer uses it to resolve shared ENI owners
    the same way the structure does.
    """

    node_id: str
    account_id: str
    region: str
    name: str
    arn: str | None
    subnet_ids: frozenset[str]
    security_group_ids: frozenset[str]


def structure_lambdas(topology: dict[str, Any]) -> tuple[KnownLambda, ...]:
    """Return Lambda placements from topology JSON for ENI owner
    resolution.

    VPC Lambda functions (`lambda_function` nodes with subnets) of the
    structure document, for the state layer only (#152, ADR 0006 decision 15).
    The state layer does not call `lambda:ListFunctions`
    (`observe.OBSERVED_RESOURCE_TYPES`; functions have no state for it to
    read). Without this, when an LB IP target is a VPC Lambda shared ENI the
    owner could not be resolved (`... lambda`), the LB -> function line was
    missing from the state layer, and that line had no state even with
    monitoring on. The structure document already carries the subnets and
    security groups of the same function, so the same rule as the structure
    (`_eni_owner`, the VPC Lambda step) resolves it, with zero AWS calls (the
    state layer already asks for the ENIs). Functions without subnets are
    excluded, matching the structure index (`_Index.lambdas`).
    """
    out: list[KnownLambda] = []
    for n in topology.get("nodes") or ():
        attrs = n.get("attributes") or {}
        subnets = attrs.get("subnet_ids") or []
        if n.get("type") != "lambda_function" or not subnets or not n.get("region"):
            continue
        out.append(
            KnownLambda(
                node_id=str(n["id"]),
                account_id=str(n["account_id"]),
                region=str(n["region"]),
                name=str(n.get("native_id") or n.get("name") or ""),
                arn=n.get("arn"),
                subnet_ids=frozenset(str(x) for x in subnets),
                security_group_ids=frozenset(
                    str(x) for x in attrs.get("security_group_ids") or []
                ),
            )
        )
    return tuple(sorted(out, key=lambda k: k.node_id))


@dataclass(frozen=True, slots=True)
class Eni:
    """Store ENI details used to resolve registered and route target
    owners.

    eni_id: AWS ENI ID
    account_id: Account that queried the ENI
    region: Region where the ENI was queried
    vpc: Node.id of the ENI's VPC
    zone: Availability Zone
    interface_type: ENI type
    requester_id: ID of the principal that requested ENI creation
    description: ENI description from the API response
    instance_id: Attached EC2 instance ID
    tags: ENI tag keys and values
    subnet_id: ENI's subnet ID
    groups: Security group IDs configured on the ENI

    Only the facts needed to decide the owner. `account_id` is the account
    that was asked (the pair that collected that VPC). `subnet_id` and
    `groups` (2.8.0, P2-6) resolve the owner of a Lambda shared ENI by its
    subnet and security group combination.
    """

    eni_id: str
    account_id: str
    region: str
    vpc: str
    zone: str | None
    interface_type: str
    requester_id: str
    description: str
    instance_id: str | None
    tags: tuple[tuple[str, str], ...]
    subnet_id: str = ""
    groups: tuple[str, ...] = ()


@dataclass(slots=True)
class Lookup:
    """Store ENI lookup results for registered private IP targets.

    found: ENIs by (VPC Node.id, private IP)
    failed: Lookup failure Reason by VPC Node.id
    containing: In-scope VPC Node.id containing IPs registered outside
        the VPC

    `containing` maps an IP to the sorted collected VPC node ids that contain
    it (the candidates for an AZ `all` target).
    """

    found: dict[tuple[str, str], list[Eni]] = field(default_factory=dict)
    failed: dict[str, Reason] = field(default_factory=dict)
    containing: dict[str, tuple[str, ...]] = field(default_factory=dict)


def _ipv4(value: str) -> ipaddress.IPv4Address | None:
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return None
    return addr if isinstance(addr, ipaddress.IPv4Address) else None


def _vpc_networks(
    drafts: Iterable[NodeDraft],
) -> list[tuple[str, ipaddress.IPv4Network]]:
    out: list[tuple[str, ipaddress.IPv4Network]] = []
    for d in drafts:
        if d.node.type != "vpc":
            continue
        for cidr in d.node.attributes.get("cidr_blocks") or []:
            try:
                net = ipaddress.ip_network(str(cidr), strict=False)
            except ValueError:
                continue
            if isinstance(net, ipaddress.IPv4Network):
                out.append((d.node.id, net))
    return sorted(out, key=lambda x: (x[0], str(x[1])))


def _lb_vpc(d: NodeDraft) -> str | None:
    """VPC node id of an LB draft: the first parent candidate
    (`load_balancer.build` always puts the VPC first)."""
    first = d.parents[0] if d.parents else None
    return first if first and first.startswith("vpc/") else None


def _where(
    ref: TargetRef, d: NodeDraft, networks: list[tuple[str, ipaddress.IPv4Network]]
) -> tuple[str, ...]:
    """VPC node ids to ask for the ENI of that IP. An AZ inside the VPC means
    the LB VPC only; `all` means every collected VPC that contains the IP."""
    if ref.zone != _OUTSIDE:
        own = _lb_vpc(d)
        return (own,) if own else ()
    addr = _ipv4(ref.target_id)
    if addr is None:
        return ()
    return tuple(sorted({vid for vid, net in networks if addr in net}))


def _vpc_pair(
    vpc_node: str, drafts_by_id: dict[str, NodeDraft]
) -> tuple[str, str, str] | None:
    """VPC node id -> (account to ask, region, VPC native id). The account is
    the pair that collected that VPC (for the LB VPC, the pair that collected
    the LB)."""
    d = drafts_by_id.get(vpc_node)
    _, owner, region, native = split_node_id(vpc_node)
    if region is None or native is None:
        return None
    if d is not None:
        return d.account_id, d.region, native
    return owner, region, native


def lookup(
    drafts: list[NodeDraft], client_factory: ClientFactory, *, cut: bool = False
) -> Lookup:
    """Query ENIs for registered private IP targets in their VPCs.

    Read only, once per VPC, 100 at a time, in the VPC's own account and region.
    drafts: Collected resources and load balancer target references
    client_factory: Function that creates EC2 clients by account and
        region

    Failure is not an exception: record it in Lookup.failed and on the requesting LB draft's
    Node.partial_reasons (`partial`, invariant 4); `join()` leaves those IPs as `eni_unread`.
    Edges for other VPCs and other LBs are still created.
    `cut` = the time safety net cut before this lookup (ADR 0011 D12, plan §6.4). Do not query;
    send every VPC that would be queried down the same "unread" path (reason: deadline).
    """
    result = Lookup()
    networks = _vpc_networks(drafts)
    drafts_by_id = {d.node.id: d for d in drafts if d.node.type == "vpc"}
    # What to ask: VPC node id -> set of IPs, plus the LB drafts that asked
    # about that VPC.
    asks: dict[str, set[str]] = {}
    askers: dict[str, list[NodeDraft]] = {}
    lb_vpc_pair: dict[str, tuple[str, str, str]] = {}
    for d in drafts:
        if d.node.type != "load_balancer":
            continue
        for ref in d.lb_targets:
            if ref.target_type != "ip" or _ipv4(ref.target_id) is None:
                continue
            where = _where(ref, d, networks)
            if ref.zone == _OUTSIDE:
                result.containing[ref.target_id] = where
            for vid in where:
                asks.setdefault(vid, set()).add(ref.target_id)
                if d not in askers.setdefault(vid, []):
                    askers[vid].append(d)
                if vid == _lb_vpc(d) and vid not in drafts_by_id:
                    # Even if the LB VPC was not collected (the type was
                    # excluded), the pair that collected the LB can ask it.
                    _, _, _, native = split_node_id(vid)
                    if native:
                        lb_vpc_pair.setdefault(vid, (d.account_id, d.region, native))
    for vid in sorted(asks):
        pair = lb_vpc_pair.get(vid) or _vpc_pair(vid, drafts_by_id)
        if pair is None:
            continue
        account, region, native = pair
        if cut:
            result.failed[vid] = DEADLINE_REASON
            continue
        try:
            client = client_factory(account, region, "ec2")
        except (ClientError, BotoCoreError) as exc:
            operation = getattr(exc, "operation_name", None)
            result.failed[vid] = classify(
                exc, f"sts:{operation}" if operation else ENI_API
            )[1]
            continue
        ips = sorted(asks[vid])
        try:
            got: list[dict[str, Any]] = []
            for i in range(0, len(ips), _IP_CHUNK):
                got.extend(
                    pages(
                        client,
                        "describe_network_interfaces",
                        "NetworkInterfaces",
                        Filters=[
                            {"Name": "vpc-id", "Values": [native]},
                            {
                                "Name": "addresses.private-ip-address",
                                "Values": ips[i : i + _IP_CHUNK],
                            },
                        ],
                    )
                )
        except (ClientError, BotoCoreError) as exc:
            result.failed[vid] = classify(exc, ENI_API)[1]
            continue
        wanted = set(ips)
        seen: set[str] = set()
        for raw in sorted(got, key=lambda e: str(e.get("NetworkInterfaceId") or "")):
            eid = str(raw.get("NetworkInterfaceId") or "")
            if eid in seen:
                # The same ENI can come back in two chunks (two secondary IPs).
                continue
            seen.add(eid)
            eni = Eni(
                eni_id=eid,
                account_id=account,
                region=region,
                vpc=vid,
                zone=str(raw["AvailabilityZone"])
                if raw.get("AvailabilityZone")
                else None,
                interface_type=str(raw.get("InterfaceType") or ""),
                requester_id=str(raw.get("RequesterId") or ""),
                description=str(raw.get("Description") or ""),
                instance_id=str((raw.get("Attachment") or {}).get("InstanceId") or "")
                or None,
                tags=tuple(
                    sorted(
                        (str(t["Key"]), str(t["Value"]))
                        for t in raw.get("TagSet") or []
                        if "Key" in t and "Value" in t
                    )
                ),
                subnet_id=str(raw.get("SubnetId") or ""),
                groups=tuple(
                    sorted(
                        str(g.get("GroupId"))
                        for g in raw.get("Groups") or []
                        if g.get("GroupId")
                    )
                ),
            )
            addrs = {str(raw.get("PrivateIpAddress") or "")} | {
                str(p.get("PrivateIpAddress") or "")
                for p in raw.get("PrivateIpAddresses") or []
            }
            for ip in sorted(addrs & wanted):
                result.found.setdefault((vid, ip), []).append(eni)
    # Attach failures to the LBs that asked about that VPC; the same reason only
    # once (invariant 4, determinism).
    for vid, reason in sorted(result.failed.items()):
        for d in askers.get(vid, []):
            if reason not in d.node.partial_reasons:
                d.node = replace(
                    d.node,
                    partial=True,
                    partial_reasons=d.node.partial_reasons + (reason,),
                )
    return result


# ---- Pass 3 --------------------------------------------------------------------


@dataclass(slots=True)
class _Bucket:
    """Registrations grouped under one (LB, target node)."""

    groups: set[str] = field(default_factory=set)
    ports: set[int] = field(default_factory=set)
    kinds: set[str] = field(default_factory=set)
    # Target group ARNs with at least one registration, so that linking empty
    # groups does not mix in their ports.
    registered: set[str] = field(default_factory=set)
    count: int = 0
    healthy: int = 0
    unhealthy: int = 0
    # The five outcomes that are neither healthy nor unhealthy (observation
    # 1.15.0, #137; keys are the attribute keys of `TARGET_HEALTH_DETAIL`).
    detail: dict[str, int] = field(
        default_factory=lambda: {k: 0 for k, _ in TARGET_HEALTH_DETAIL}
    )
    # External IP lines only: where the LB VPC route tables send that IP.
    exits: set[str] | None = None


@dataclass(slots=True)
class Joined:
    """Store resolved load balancer targets and unresolved references.

    nodes: Additional resource nodes derived from target references
    edges: Relationships between load balancers and target resources
    unresolved: Unresolved references by load balancer Node.id
    reasons: References and failure reasons by load balancer Node.id

    `reasons` holds `unresolved_targets` lines ("<target id> <why>").
    """

    nodes: list[NodeDraft]
    edges: list[Edge]
    unresolved: dict[str, set[str]]
    reasons: dict[str, set[str]]


def _arn_parts(arn: str) -> tuple[str, str, str] | None:
    """`arn:aws:<svc>:<region>:<account>:<resource>` -> (region, account,
    resource)."""
    parts = arn.split(":", 5)
    if len(parts) != 6 or parts[0] != "arn":
        return None
    return parts[3], parts[4], parts[5]


def _owner_code(eni: Eni) -> str:
    """Why code for an ENI whose owner was not found. For a service we do not
    collect it is that service, which the screen turns into plain words."""
    desc = eni.description
    low = desc.lower()
    kind = eni.interface_type.lower()
    table: tuple[tuple[bool, str], ...] = (
        (low.startswith("elasticache"), "elasticache"),
        (
            low.startswith("rdsnetworkinterface") or eni.requester_id == "amazon-rds",
            "rds",
        ),
        (kind == "lambda" or low.startswith("aws lambda vpc eni"), "lambda"),
        (low.startswith("efs mount target"), "efs"),
        (
            low.startswith("es ") or "opensearch" in low or "elasticsearch" in low,
            "opensearch",
        ),
        ("msk" in low or "kafka" in low, "msk"),
        (
            kind == "nat_gateway" or low.startswith("interface for nat gateway"),
            "nat_gateway",
        ),
        (low.startswith("arn:aws:ecs:"), "ecs_task"),
        (kind in ("vpc_endpoint", "gateway_load_balancer_endpoint"), "vpc_endpoint"),
        (low.startswith("elb "), "load_balancer"),
        (low.startswith("amazon eks"), "eks"),
        ("redshift" in low, "redshift"),
        (low.startswith("dmsnetworkinterface"), "dms"),
        ("directory" in low, "directory_service"),
        ("sagemaker" in low or "sagemaker" in eni.requester_id.lower(), "sagemaker"),
    )
    for hit, code in table:
        if hit:
            return code
    if kind and kind != "interface":
        return re.sub(r"[^a-z0-9_]", "_", kind)
    return "eni"


class _Index:
    """Index pass 3 uses to find targets. Built from the final drafts
    (`kept`)."""

    def __init__(
        self,
        kept: list[NodeDraft],
        ids: set[str],
        by_native: dict[str, str],
        seeded: tuple[KnownLambda, ...] = (),
    ) -> None:
        # Functions the state layer received from the structure document (#152).
        # If this run collected the same id, the collected one wins (being in
        # the index twice would make it `ambiguous`).
        self.seeded = {k.node_id: k for k in seeded if k.node_id not in ids}
        self.ids = ids | set(self.seeded) if self.seeded else ids
        self.by_native = by_native
        self.ecs_by_tg: dict[str, list[str]] = {}
        # Target group ARN -> EKS cluster nodes that claim it (AWS LB Controller
        # tag `elbv2.k8s.aws/cluster`, 2.8.0, P2-5).
        self.eks_by_tg: dict[str, set[str]] = {}
        self.rds_by_zone: dict[tuple[str, str], list[str]] = {}
        # RDS instance node id -> its DB cluster node id (2.9.0; only when the
        # attribute `db_cluster_identifier` is present).
        self.rds_cluster: dict[str, str] = {}
        self.sm_natives: dict[str, list[str]] = {}
        # Collected VPC Lambda functions (2.8.0, P2-6): (node id, subnet set,
        # security group set), used to resolve the owner of a shared ENI.
        self.lambdas: list[tuple[str, frozenset[str], frozenset[str]]] = []
        # Broker ENI id -> MSK cluster node id (2.9.0; only clusters whose
        # `ListNodes` was read).
        self.msk_by_eni: dict[str, list[str]] = {}
        # Cluster ARN -> MSK cluster node id (the second path, via the ARN word
        # in the ENI description).
        self.msk_by_arn: dict[str, str] = {}
        self.rt_by_subnet: dict[tuple[str, str], list[NodeDraft]] = {}
        self.main_rt: dict[str, list[NodeDraft]] = {}
        for d in kept:
            if d.node.type == "load_balancer":
                for g in d.lb_groups:
                    eks = node_id(
                        "eks_cluster",
                        d.node.account_id,
                        d.node.region or "",
                        g.cluster or "",
                    )
                    if g.cluster and eks in ids:
                        self.eks_by_tg.setdefault(g.arn, set()).add(eks)
        for d in kept:
            n = d.node
            if n.type == "ecs_service":
                for arn in n.attributes.get("target_group_arns") or []:
                    self.ecs_by_tg.setdefault(str(arn), []).append(n.id)
            elif n.type == "rds_db_instance":
                vpc = next((p for p in d.parents if p.startswith("vpc/")), None)
                zones = {
                    n.attributes.get("availability_zone"),
                    n.attributes.get("secondary_availability_zone"),
                }
                for z in sorted(str(x) for x in zones if x):
                    if vpc:
                        self.rds_by_zone.setdefault((vpc, z), []).append(n.id)
                cluster = n.attributes.get("db_cluster_identifier")
                if cluster and n.region:
                    self.rds_cluster[n.id] = node_id(
                        "rds_db_cluster", n.account_id, n.region, str(cluster)
                    )
            elif n.type == "lambda_function" and n.attributes.get("subnet_ids"):
                self.lambdas.append(
                    (
                        n.id,
                        frozenset(str(x) for x in n.attributes.get("subnet_ids") or []),
                        frozenset(
                            str(x) for x in n.attributes.get("security_group_ids") or []
                        ),
                    )
                )
            elif n.type == "msk_cluster":
                if n.arn:
                    self.msk_by_arn[str(n.arn)] = n.id
                for eid in n.attributes.get("broker_eni_ids") or []:
                    self.msk_by_eni.setdefault(str(eid), []).append(n.id)
            elif n.type.startswith("sagemaker_") and n.native_id:
                self.sm_natives.setdefault(n.native_id, []).append(n.id)
            elif n.type == "route_table":
                vpc = d.parents[0] if d.parents else ""
                if n.attributes.get("main"):
                    self.main_rt.setdefault(vpc, []).append(d)
                for e in d.edges:
                    if e.type == "association" and e.live:
                        self.rt_by_subnet.setdefault((vpc, e.target_native), []).append(
                            d
                        )
        for k in sorted(self.seeded.values(), key=lambda k: k.node_id):
            self.lambdas.append((k.node_id, k.subnet_ids, k.security_group_ids))

    def claimer(self, group_arn: str, target_type: str) -> str | None:
        """The one resource that claims the target group as its own (2.8.0).
        If there is one, every registration of that group goes to a single
        line to that resource.

        If exactly one ECS service lists it (`target_group_arns`), it is that
        service, whether the targets are task IPs (awsvpc) or container
        instances (EC2, bridge or host networking) (user decision 2026-10-20
        P1-1). Drawing instance targets as EC2 would show only the hosts and
        hide "the service behind this LB". If two or more claim it (AWS does
        not prevent this), none is chosen and each target resolves as usual.
        ECS cannot claim Lambda or ALB target groups, so those resolve as
        usual.
        """
        if target_type not in ("instance", "ip"):
            return None
        ecs = sorted(set(self.ecs_by_tg.get(group_arn) or []))
        if len(ecs) == 1:
            return ecs[0]
        # EKS (2.8.0, P2-5): the AWS LB Controller put a cluster tag on the
        # group, meaning "this LB is the Ingress or Service of this cluster".
        # Pod IPs (ip) and nodes (instance, NodePort) alike become one line to
        # that cluster; spread over node EC2s, "which cluster is behind it"
        # would be lost.
        eks = sorted(self.eks_by_tg.get(group_arn) or [])
        return eks[0] if len(eks) == 1 else None

    def native(self, value: str | None, node_type: str) -> str | None:
        if not value:
            return None
        hit = self.by_native.get(value)
        return hit if hit and hit.startswith(f"{node_type}/") else None

    def known(self, nid: str) -> str | None:
        return nid if nid in self.ids else None

    def exits(self, lb: NodeDraft, ip: str) -> set[str] | None:
        """Longest prefix target for that IP in the route tables of the LB
        subnets (explicit association, otherwise the VPC main table).

        Returns `None` if no route table of the LB VPC was collected, which
        separates "no exit" from "exit unknown".
        """
        vpc = _lb_vpc(lb)
        addr = _ipv4(ip)
        if vpc is None or addr is None:
            return None
        subnets = [str(s) for s in lb.node.attributes.get("subnet_ids") or []]
        tables: list[NodeDraft] = []
        for s in subnets:
            tables.extend(
                self.rt_by_subnet.get((vpc, s)) or self.main_rt.get(vpc) or []
            )
        if not subnets:
            tables.extend(self.main_rt.get(vpc) or [])
        if (
            not tables
            and not self.main_rt.get(vpc)
            and not any(k[0] == vpc for k in self.rt_by_subnet)
        ):
            return None
        out: set[str] = set()
        for t in {id(x): x for x in tables}.values():
            best: tuple[int, str] | None = None
            for e in t.edges:
                if e.type != "route":
                    continue
                for dest in e.attributes.get("destinations") or []:
                    try:
                        net = ipaddress.ip_network(str(dest), strict=False)
                    except ValueError:
                        # A prefix list (`pl-`) has no known range; do not make
                        # it an exit.
                        continue
                    if isinstance(net, ipaddress.IPv4Network) and addr in net:
                        cand = (net.prefixlen, e.target_native)
                        if (
                            best is None
                            or cand[0] > best[0]
                            or (cand[0] == best[0] and cand[1] < best[1])
                        ):
                            best = cand
            if best is not None:
                out.add(best[1])
        return out


def _ip_owner(
    ref: TargetRef,
    lb: NodeDraft,
    found: Lookup,
    ix: _Index,
) -> tuple[str | None, str | None]:
    """Private IP target -> (target node id, None) or (None, why code); an
    external IP gives (None, "external").

    The ECS service that claims the group (step 1) is checked earlier by
    `_target` (`_Index.claimer`, shared by IP and instance targets)."""
    if ref.zone == _OUTSIDE:
        where = found.containing.get(ref.target_id, ())
        if not where:
            return None, "external"
    else:
        own = _lb_vpc(lb)
        where = (own,) if own else ()
    enis: list[Eni] = []
    for vid in where:
        enis.extend(found.found.get((vid, ref.target_id)) or [])
    if not enis:
        if any(vid in found.failed for vid in where):
            return None, "eni_unread"
        return None, "no_eni"
    if len({e.eni_id for e in enis}) > 1:
        return None, "ambiguous"
    return _eni_owner(enis[0], ix)


def _eni_owner(eni: Eni, ix: _Index) -> tuple[str | None, str | None]:
    """Return the ENI owner's Node.id or the reason it could not be
    resolved.

    Return (Node.id, reason code), with Node.id=None for an unresolved
    owner.
    Apply the same rules to load balancer and route targets.

    Shared by LB IP targets and route `eni-` targets (2.8.0, P2-2,
    `route_owners`). If the two paths decided owners in a different order,
    the same ENI would be a different resource in two places on the screen.
    """
    desc = eni.description
    # VPC endpoint (interface or GWLB endpoint): the ENI description carries
    # the endpoint id.
    for tok in _TOKEN.findall(desc):
        if tok.startswith("vpce-"):
            hit = ix.native(tok, "vpc_endpoint")
            if hit:
                return hit, None
    if eni.interface_type in ("vpc_endpoint", "gateway_load_balancer_endpoint"):
        return None, "vpc_endpoint"
    # RDS: an RDS ENI has no DB name (see the header of `rds_db_instance.py`
    # join_enis), so only when that VPC and AZ hold a single DB.
    if eni.requester_id == "amazon-rds" or desc.startswith("RDSNetworkInterface"):
        dbs = sorted(set(ix.rds_by_zone.get((eni.vpc, eni.zone or ""), [])))
        if len(dbs) == 1:
            return dbs[0], None
        # 2.9.0 (#114): with several DBs in that VPC and AZ, if all of them are
        # members of one cluster the ENI belongs to that cluster. Which member
        # is unknown, so it links to the cluster card, not an instance. Mixed
        # clusters are not chosen.
        clusters = {ix.rds_cluster.get(d) for d in dbs}
        if len(dbs) > 1 and len(clusters) == 1 and None not in clusters:
            hit = ix.known(str(next(iter(clusters))))
            if hit:
                return hit, None
        return None, "rds"
    # MSK (#114, 2.9.0): the broker ENI id is in the cluster attribute
    # (`broker_eni_ids`, from `ListNodes`). No reliance on description text.
    msk = sorted(set(ix.msk_by_eni.get(eni.eni_id) or []))
    if len(msk) == 1:
        return msk[0], None
    # Otherwise (ListNodes denied, ZooKeeper or controller ENIs) use the
    # cluster ARN word in the description. Measured 2026-10-20 (Sydney QA
    # stack): the description is "DO NOT DELETE - Amazon MSK network interface
    # for cluster <cluster ARN>." and the requester is the account (not
    # amazon-*). Only when the ARN matches a whole word (only a trailing period
    # is stripped); never choose by substring.
    if "amazon msk" in desc.lower():
        arns = sorted(
            {
                ix.msk_by_arn[t]
                for t in {w.rstrip(".,") for w in desc.split()}
                if t in ix.msk_by_arn
            }
        )
        if len(arns) == 1:
            return arns[0], None
    # ElastiCache (#114, 2.9.0): the node ENI description has the cache cluster
    # id as a word (`ElastiCache <id>`; not yet measured on a real resource,
    # ADR 0013 "ENI description"). It is that card only when the word equals a
    # collected cluster id exactly (never by substring).
    if eni.requester_id == "amazon-elasticache" or desc.lower().startswith(
        "elasticache"
    ):
        hit = _word_owner(desc, "elasticache_cluster", eni, ix)
        return (hit, None) if hit else (None, "elasticache")
    # OpenSearch (#114, 2.9.0): the data node ENI description has the domain
    # name as a word (`ES <domain>`; format not measured, the official docs
    # only say the description column shows which domain, ADR 0013). Same
    # word rule.
    low = desc.lower()
    if (
        eni.requester_id == "amazon-elasticsearch"
        or desc.startswith("ES ")
        or "opensearch" in low
    ):
        hit = _word_owner(desc, "opensearch_domain", eni, ix)
        return (hit, None) if hit else (None, "opensearch")
    # EKS: VPC CNI tags, or the control plane ENI description
    # `Amazon EKS <name>`.
    tags = dict(eni.tags)
    cluster = next((tags[k] for k in _EKS_TAGS if tags.get(k)), None)
    if cluster is None and desc.startswith("Amazon EKS "):
        cluster = (
            desc[len("Amazon EKS ") :].split()[0]
            if desc[len("Amazon EKS ") :].strip()
            else None
        )
    if cluster:
        hit = ix.known(node_id("eks_cluster", eni.account_id, eni.region, cluster))
        if hit:
            return hit, None
    # EC2: the attached instance.
    if eni.instance_id:
        hit = ix.native(eni.instance_id, "ec2_instance")
        if hit:
            return hit, None
    # The ENI of another LB (`ELB app/<name>/...`).
    m = _ELB_DESC.match(desc)
    if m:
        hit = ix.known(node_id("load_balancer", eni.account_id, eni.region, m.group(1)))
        if hit:
            return hit, None
    # VPC Lambda (2.8.0, P2-6): function ENIs are shared (Hyperplane) by
    # functions with the same subnet and security group combination. It is
    # that function only when exactly one collected function matches the
    # subnet and SGs; two or more are not chosen; with none, fall back to the
    # name in the description (`AWS Lambda VPC ENI-<name>-<uuid>`).
    if eni.interface_type == "lambda" or desc.startswith("AWS Lambda VPC ENI"):
        fit = sorted(
            nid
            for nid, subs, sgs in ix.lambdas
            if eni.subnet_id in subs and sgs == frozenset(eni.groups)
        )
        if len(fit) == 1:
            return fit[0], None
        if len(fit) > 1:
            return None, "ambiguous"
        m = _LAMBDA_DESC.match(desc)
        if m:
            hit = ix.known(
                node_id("lambda_function", eni.account_id, eni.region, m.group(1))
            )
            if hit:
                return hit, None
        return None, "lambda"
    # EIC and SageMaker: only when the description carries that resource id as
    # a word.
    for tok in _TOKEN.findall(desc):
        if tok.startswith("eice-"):
            hit = ix.native(tok, "ec2_instance_connect_endpoint")
            if hit:
                return hit, None
    words = set(re.split(r"[\s\[\]():,/]+", desc))
    sm = sorted({nid for w in words for nid in ix.sm_natives.get(w, [])})
    if len(sm) == 1:
        return sm[0], None
    if cluster:
        return None, "eks"
    if eni.instance_id:
        return None, "not_collected"
    return None, _owner_code(eni)


def _word_owner(desc: str, node_type: str, eni: Eni, ix: _Index) -> str | None:
    """The node, if exactly one word of the ENI description equals the native
    id of a collected `node_type` node in that account and region.

    Word based: a `redis-1` cluster does not take the ENI of `redis-10`. With
    two or more matches nothing is chosen (nothing is invented).
    """
    words = {w for w in re.split(r"[\s\[\]():,/]+", desc) if w}
    hits = sorted(
        {
            nid
            for w in words
            if (nid := ix.known(node_id(node_type, eni.account_id, eni.region, w)))
        }
    )
    return hits[0] if len(hits) == 1 else None


def _target(
    ref: TargetRef,
    lb: NodeDraft,
    scope: Scope,
    found: Lookup,
    ix: _Index,
    lambdas: dict[str, dict[str, Any]],
) -> tuple[str | None, str | None]:
    """One target -> (node id, None) or (None, why). Lambda nodes are gathered
    in `lambdas` (pass 3 emits them as nodes)."""
    kind = ref.target_type
    owner = ix.claimer(ref.target_group_arn, kind)
    if owner:
        # Step 1: the ECS service that claims the group, shared by instance and
        # IP targets (`_Index.claimer`).
        return (
            owner,
            None,
        )
    if kind == "instance":
        hit = ix.native(ref.target_id, "ec2_instance")
        return (hit, None) if hit else (None, "not_collected")
    if kind == "alb":
        parts = _arn_parts(ref.target_id)
        res = parts[2] if parts else ""
        if not parts or not res.startswith("loadbalancer/"):
            return None, "not_collected"
        name = res.split("/")[2] if len(res.split("/")) > 2 else ""
        hit = (
            ix.known(node_id("load_balancer", parts[1], parts[0], name))
            if name
            else None
        )
        return (hit, None) if hit else (None, "not_collected")
    if kind == "lambda":
        parts = _arn_parts(ref.target_id)
        if not parts or not parts[2].startswith("function:"):
            return None, "not_collected"
        region, account, res = parts
        bits = res.split(":")
        fname = bits[1] if len(bits) > 1 else ""
        if not fname:
            return None, "not_collected"
        if account not in scope.account_ids or region not in scope.regions:
            return None, "not_in_scope"
        nid = node_id("lambda_function", account, region, fname)
        # A collected function (2.8.0, P2-6): do not build a derived node (same id)
        if ix.known(nid):
            return nid, None
        slot = lambdas.setdefault(
            nid,
            {
                "account": account,
                "region": region,
                "name": fname,
                "qualifiers": set(),
                "arn": f"arn:{ref.target_id.split(':')[1]}:lambda:{region}:{account}:function:{fname}",
            },
        )
        if len(bits) > 2 and bits[2]:
            slot["qualifiers"].add(bits[2])
        return nid, None
    if kind == "ip":
        return _ip_owner(ref, lb, found, ix)
    return None, "not_collected"


def join(
    kept: list[NodeDraft],
    ids: set[str],
    by_native: dict[str, str],
    found: Lookup,
    scope: Scope,
    *,
    with_state: bool = False,
    seeded: tuple[KnownLambda, ...] = (),
) -> Joined:
    """Return target relationships, added nodes, and unresolved target
    details.

    kept: Resources and target references to include in the result
    ids: Node.id values included in the collection result
    by_native: Mapping from AWS resource IDs to Node.id
    found: ENI lookup results for registered private IPs
    scope: Accounts and regions to collect
    with_state: Whether to include target health in relationship
        attributes
    seeded: Lambda placements from the input topology

    LB targets -> edges (one per target node), plus the nodes this file builds
    (Lambda, external IP), plus the targets not found. `seeded` are the VPC
    Lambda functions read by the structure document (`structure_lambdas`,
    state layer only, #152).
    """
    ix = _Index(kept, ids, by_native, seeded)
    lambdas: dict[str, dict[str, Any]] = {}
    externals: dict[str, dict[str, Any]] = {}
    buckets: dict[tuple[str, str], _Bucket] = {}
    unresolved: dict[str, set[str]] = {}
    reasons: dict[str, set[str]] = {}
    health_read: set[str] = set()
    for lb in kept:
        if lb.node.type != "load_balancer" or not (lb.lb_targets or lb.lb_groups):
            continue
        if not alive(lb.node.attributes.get("state")):
            # A dead LB makes no lines (ADR 0002 section 3).
            continue
        # Per-line health in the state layer: if even one group could not be
        # read, none is recorded (same rule as the LB total; a partial count is
        # a wrong count).
        health_ok = with_state and not any(
            r.api == "elasticloadbalancing:DescribeTargetHealth"
            for r in lb.node.partial_reasons
        )
        if health_ok:
            health_read.add(lb.node.id)
        for ref in lb.lb_targets:
            tid, why = _target(ref, lb, scope, found, ix, lambdas)
            if why == "external":
                tid = node_id(
                    "external_ip",
                    lb.node.account_id,
                    lb.node.region or "",
                    ref.target_id,
                )
                slot = externals.setdefault(
                    tid,
                    {
                        "account": lb.node.account_id,
                        "region": lb.node.region,
                        "ip": ref.target_id,
                        "exits": None,
                    },
                )
                exits = ix.exits(lb, ref.target_id)
                if exits is not None:
                    slot["exits"] = (slot["exits"] or set()) | exits
                why = None
                bucket = buckets.setdefault((lb.node.id, tid), _Bucket())
                if exits is not None:
                    bucket.exits = (bucket.exits or set()) | exits
            if tid is None:
                unresolved.setdefault(lb.node.id, set()).add(ref.target_id)
                reasons.setdefault(lb.node.id, set()).add(
                    f"{ref.target_id} {why or 'not_collected'}"
                )
                continue
            if tid == lb.node.id:
                # An LB cannot target itself; defensive.
                continue
            b = buckets.setdefault((lb.node.id, tid), _Bucket())
            b.groups.add(ref.target_group)
            b.registered.add(ref.target_group_arn)
            if ref.port is not None:
                b.ports.add(ref.port)
            b.kinds.add(ref.target_type)
            b.count += 1
            if health_ok:
                b.healthy += ref.health == "healthy"
                b.unhealthy += ref.health == "unhealthy"
                key = health_detail(ref.health, ref.health_reason)
                if key is not None:
                    b.detail[key] += 1
        # A resource that claims a group (ECS service, EKS cluster) is linked
        # even without registrations (2.8.0, user decision 2026-10-20 P1). If
        # the service scaled to 0 or is between deployments, "this service is
        # behind this LB" is still the configuration. The registration count of
        # the line is 0 (screen chip `x0`). For groups with registrations the
        # ports come from the target ports; the group port (the bridge mode
        # default) is not mixed in.
        for g in lb.lb_groups:
            owner = ix.claimer(g.arn, g.target_type)
            if not owner or owner == lb.node.id:
                continue
            b = buckets.setdefault((lb.node.id, owner), _Bucket())
            if g.arn in b.registered:
                continue
            b.groups.add(g.name)
            if g.port is not None:
                b.ports.add(g.port)
            b.kinds.add(g.target_type)
    # Lines resolved through structure document functions (#152): keep the end
    # node in the state snapshot too, as a minimal node, so the snapshot never
    # has a line without its end. `lambda_function` has no state, so no
    # observation row is created (section O7).
    for dst in sorted({d for _, d in buckets if d in ix.seeded and d not in lambdas}):
        k = ix.seeded[dst]
        lambdas[dst] = {
            "account": k.account_id,
            "region": k.region,
            "name": k.name,
            "qualifiers": set(),
            "arn": k.arn,
        }
    nodes: list[NodeDraft] = []
    for nid in sorted(lambdas):
        s = lambdas[nid]
        attrs: dict[str, Any] = {
            "function_name": s["name"],
            "qualifiers": sorted(s["qualifiers"]),
        }
        nodes.append(
            _derived(
                nid,
                "lambda_function",
                s["account"],
                s["region"],
                s["name"],
                s["arn"],
                s["name"],
                attrs,
            )
        )
    for nid in sorted(externals):
        s = externals[nid]
        attrs = {"ip": s["ip"]}
        if s["exits"] is not None:
            attrs["route_exits"] = sorted(s["exits"])
        nodes.append(
            _derived(
                nid,
                "external_ip",
                s["account"],
                s["region"],
                s["ip"],
                None,
                s["ip"],
                attrs,
            )
        )
    edges: list[Edge] = []
    for src, dst in sorted(buckets):
        b = buckets[(src, dst)]
        attrs = {
            "target_groups": sorted(b.groups),
            "ports": sorted(b.ports),
            "target_types": sorted(b.kinds),
            "target_count": b.count,
        }
        if b.exits is not None:
            attrs["route_exits"] = sorted(b.exits)
        if src in health_read:
            # State layer only: structure collection (`with_state=False`) has
            # none of these keys (invariant 2).
            attrs["healthy_target_count"] = b.healthy
            attrs["unhealthy_target_count"] = b.unhealthy
            for key, _ in TARGET_HEALTH_DETAIL:
                attrs[key] = b.detail[key]
        edges.append(
            Edge(
                id="|".join((EDGE_TYPE, src, dst)),
                type=EDGE_TYPE,
                source=src,
                target=dst,
                directed=True,
                attributes=attrs,
            )
        )
    return Joined(nodes=nodes, edges=edges, unresolved=unresolved, reasons=reasons)


def memberships(kept: list[NodeDraft], ids: set[str]) -> dict[str, str]:
    """Map collected EC2 Node.id values to their Auto Scaling group
    Node.id.

    Include only instances whose group is uniquely identified.

    Instance node id -> the Auto Scaling group node id that currently owns it
    (2.8.0, user decision 2026-10-20 P1-2). This is what the screen uses to
    fold LB -> instance lines into one LB -> ASG line
    (`docs/canvas-principles.md` section 17.27, "ASG" row). Engine lines still
    go to the instances: the state layer does not call ASG, so folding in the
    engine would make structure and state line ids diverge. An instance only
    belongs to an ASG in the same account and region (the ASG API is per
    account and region), so it is looked up by that pair and native id. If two
    ASGs name the same instance (AWS does not allow this), none is attached.
    Determinism: ASGs are visited in id order.
    """
    by_pair: dict[tuple[str, str, str], set[str]] = {}
    for d in sorted(
        (x for x in kept if x.node.type == "auto_scaling_group" and x.asg_members),
        key=lambda x: x.node.id,
    ):
        for iid in d.asg_members:
            by_pair.setdefault(
                (d.node.account_id, d.node.region or "", iid), set()
            ).add(d.node.id)
    out: dict[str, str] = {}
    for d in kept:
        n = d.node
        if n.type != "ec2_instance" or not n.native_id:
            continue
        owners = by_pair.get((n.account_id, n.region or "", n.native_id)) or set()
        if len(owners) == 1:
            (asg,) = owners
            if asg in ids:
                out[n.id] = asg
    return out


def _derived(
    nid: str,
    node_type: str,
    account: str,
    region: str,
    native: str,
    arn: str | None,
    name: str,
    attributes: dict[str, Any],
) -> NodeDraft:
    """Minimal node built by this file. Parent = its region (it is inside the
    collection scope, so the region node always exists)."""
    parent = node_id("region", account, region)
    return NodeDraft(
        node=Node(
            id=nid,
            type=node_type,
            account_id=account,
            region=region,
            native_id=native,
            arn=arn,
            name=name,
            parent_id=parent,
            attributes=attributes,
        ),
        account_id=account,
        region=region,
        parents=(parent,),
        parent_types=("region",),
    )


# ---- Route -> ENI owner (2.8.0, P2-2) ----------------------------------------

ROUTE_ENI_ATTR = "unresolved_route_targets"


@dataclass(slots=True)
class RouteLookup:
    """Store lookup results for ENIs referenced by route tables.

    found: Lookup results by ENI ID
    failed: Lookup failure Reason by route table Node.id
    asked: ENI IDs and route destinations by route table Node.id

    `found` holds the ENIs found in the pair that was asked; `asked` maps a
    route table node id to (ENI id -> destinations) for routes that table
    sends to `eni-`.
    """

    found: dict[str, Eni] = field(default_factory=dict)
    failed: dict[str, Reason] = field(default_factory=dict)
    asked: dict[str, dict[str, set[str]]] = field(default_factory=dict)


def _eni_of(raw: dict[str, Any], account: str, region: str, vid: str) -> Eni:
    return Eni(
        eni_id=str(raw.get("NetworkInterfaceId") or ""),
        account_id=account,
        region=region,
        vpc=vid,
        zone=str(raw["AvailabilityZone"]) if raw.get("AvailabilityZone") else None,
        interface_type=str(raw.get("InterfaceType") or ""),
        requester_id=str(raw.get("RequesterId") or ""),
        description=str(raw.get("Description") or ""),
        instance_id=str((raw.get("Attachment") or {}).get("InstanceId") or "") or None,
        tags=tuple(
            sorted(
                (str(t["Key"]), str(t["Value"]))
                for t in raw.get("TagSet") or []
                if "Key" in t and "Value" in t
            )
        ),
        subnet_id=str(raw.get("SubnetId") or ""),
        groups=tuple(
            sorted(
                str(g.get("GroupId"))
                for g in raw.get("Groups") or []
                if g.get("GroupId")
            )
        ),
    )


class _Cut(Exception):
    """The time safety net cut before the lookup. Takes the same "unread" path as a denial
    (only the reason differs)."""


def route_lookup(
    drafts: list[NodeDraft], client_factory: ClientFactory, *, cut: bool = False
) -> RouteLookup:
    """Query route target ENIs in each route table's account and region.

    Covers routes a route table sends to `eni-...` (NAT instance, firewall appliance, NVA).
    Read only (`DescribeNetworkInterfaces`, `network-interface-id` filter, 100 at a time, per
    account/region pair).
    drafts: Collected route tables and route target references
    client_factory: Function that creates EC2 clients by account and
        region

    A denial is not an exception: record it in RouteLookup.failed and on that pair's route
    tables' Node.partial_reasons (`partial`, invariant 4); the route stays `eni_unread`.
    AWS also returns `NetworkInterfaceId` for routes to an instance (target key order in
    `route_table.py`), so instance routes find their owner here too.
    `cut` = the time safety net cut before this lookup (ADR 0011 D12). Do not query; attach the
    deadline reason through the same path as a denial.
    """
    out = RouteLookup()
    by_pair: dict[tuple[str, str], list[NodeDraft]] = {}
    for d in drafts:
        if d.node.type != "route_table":
            continue
        for e in d.edges:
            # Blackhole routes (that ENI or instance was deleted) are not asked
            # about: asking for a missing ENI only adds permissions and the
            # answer is "none" (it stays in `unresolved_refs`).
            if (
                e.type == "route"
                and e.live
                and str(e.target_native).startswith("eni-")
                and not e.attributes.get("blackhole")
            ):
                dests = out.asked.setdefault(d.node.id, {}).setdefault(
                    e.target_native, set()
                )
                dests.update(str(x) for x in e.attributes.get("destinations") or [])
        if d.node.id in out.asked:
            by_pair.setdefault((d.account_id, d.region), []).append(d)
    for (account, region), rts in sorted(by_pair.items()):
        enis = sorted({eni for d in rts for eni in out.asked[d.node.id]})
        try:
            if cut:
                raise _Cut
            client = client_factory(account, region, "ec2")
            got: list[dict[str, Any]] = []
            for i in range(0, len(enis), _IP_CHUNK):
                got.extend(
                    pages(
                        client,
                        "describe_network_interfaces",
                        "NetworkInterfaces",
                        Filters=[
                            {
                                "Name": "network-interface-id",
                                "Values": enis[i : i + _IP_CHUNK],
                            }
                        ],
                    )
                )
        except (ClientError, BotoCoreError, _Cut) as exc:
            reason = (
                DEADLINE_REASON if isinstance(exc, _Cut) else classify(exc, ENI_API)[1]
            )
            for d in sorted(rts, key=lambda x: x.node.id):
                out.failed[d.node.id] = reason
                if reason not in d.node.partial_reasons:
                    d.node = replace(
                        d.node,
                        partial=True,
                        partial_reasons=d.node.partial_reasons + (reason,),
                    )
            continue
        for raw in sorted(got, key=lambda e: str(e.get("NetworkInterfaceId") or "")):
            eid = str(raw.get("NetworkInterfaceId") or "")
            if eid and eid not in out.found:
                vid = node_id("vpc", account, region, str(raw.get("VpcId") or ""))
                out.found[eid] = _eni_of(raw, account, region, vid)
    return out


def route_owners(
    kept: list[NodeDraft], ids: set[str], by_native: dict[str, str], rl: RouteLookup
) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Return route ENI owners and reasons for unresolved targets.

    kept: Resources included in the collection result
    ids: Node.id values included in the collection result
    by_native: Mapping from AWS resource IDs to Node.id
    rl: Route target ENI lookup results

    Map ENI IDs to Node.id on success. On failure, store ENI IDs, reason
    codes,
    and destinations by route table Node.id.

    The owner order is the same as for LB IP targets (`_eni_owner`: endpoint
    -> RDS -> EKS -> EC2 -> another LB -> VPC Lambda -> EIC and SageMaker).
    If no owner is found, nothing is invented: the ENI stays in the route
    table `unresolved_refs` (ADR 0002 section 5) and the reason is attached
    as such a line.
    """
    ix = _Index(kept, ids, by_native)
    owners: dict[str, str] = {}
    why: dict[str, set[str]] = {}
    for rt in sorted(rl.asked):
        for eid, dests in sorted(rl.asked[rt].items()):
            eni = rl.found.get(eid)
            if eni is None:
                code = "eni_unread" if rt in rl.failed else "no_eni"
                owner = None
            else:
                owner, code = _eni_owner(eni, ix)
            if owner:
                owners[eid] = owner
                continue
            why.setdefault(rt, set()).add(
                " ".join([eid, code or "not_collected", *sorted(dests)])
            )
    return owners, why
