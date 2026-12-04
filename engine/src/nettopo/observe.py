"""Build observations for resources and relationships in the topology.

Apply resource-specific rules to collected current state. Record reasons
for unknown states without treating them as healthy. Add metric and flow
log evidence without modifying the input topology.

This is the Python side of `schema/observation.schema.json` plus the ADR 0006 O7
verdict rules (tier 1 = state read from `Describe*`).

The structure document is not rebuilt here (ADR 0004 D1: structure and state are
separate files). ADR 0004 D2-2 pitfall 1 records the fact this follows: there is no
"state only" API. State fields arrive in the same `Describe*` responses as structure,
so `collect()` runs only for the types that carry state, and the verdicts are read
out of that snapshot. Fewer types (route tables, SGs and NACLs have no tier 1 basis)
does not make the run proportionally faster.

A value that is not in the tables is never silently turned into `up`. The value
sets below merge a real-account run (2026-09-23, 2 accounts x 3 regions = 263 nodes,
169 edges) with the AWS docs, and every value seen in that run was on the healthy
side: zero `down` values were observed. Therefore:

- The healthy value differs per type: `available` (VPC, subnet, NAT, TGW, TGW
  attachment, endpoint), `attached` (IGW, from `Attachments[].State`), `active` (LB,
  peering), `associated` (association edges). Folding them into one value is wrong.
- The fixtures and tests are the canon for the `down` path. "Everything came back
  `up` on a real account" is not proof the code is right: a verdict that is dead as
  a whole draws the same picture (same family as ADR 0006 O7-1 pitfalls 1 and 3, where
  an implementation bug and "healthy" are byte-identical).
- A value in no set becomes `none` + `partial`, and `why` records the actual value.
  This is the third look of canvas H1 ("no rule to draw this", a development gap), and
  the value-level version of O7 saying "a type with no row in the table is a defect".
  Swallowing it quietly leads people to misjudge (invariant 4).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from .deadline import DEADLINE_API
from .flowlogs import FlowLogReading, LogResult, Proof
from .metrics import (
    METRIC_API,
    METRIC_PENDING_TYPES,
    WINDOW_SECONDS,
    MetricLayer,
    Reading,
    Verdict,
    lands_on_another_tgw,
)
from .model import GLOBAL, Reason, Snapshot
from .services.base import TARGET_HEALTH_DETAIL
from .sources import TGW_FLOW_LOG, VPC_FLOW_LOG, SourceScan

# 1.19.0 = usage calculation budget (ADR 0006 O14): utilization_plan, window branches
# (calculating, over scale, window unread), coarsening, previous value, limit being checked,
# read time (written from PR-3 on).
SCHEMA_VERSION = "1.19.0"

# Copy of the ADR 0006 "approved defaults" table (O4, approved 2026-09-20). The table is
# the canon and `test_history_defaults_match_the_adr` enforces the match. Changing only
# this file splits it from the fixtures and schema tests.
DEFAULT_RESOLUTION_SECONDS = 300
DEFAULT_RETENTION_SECONDS = 604800
DEFAULT_FLAP_COLLAPSE_THRESHOLD = 4
# Approved 2026-10-02. Applies together with the time window: when exceeded, the oldest
# lines are dropped first (`history.apply_history`).
DEFAULT_MAX_CHANGES = 5000


@dataclass(frozen=True, slots=True)
class _Rule:
    """Tier 1 verdict rule for one type.

    `attribute` = the key the structure collector put the value in.
    """

    api: str
    up: frozenset[str]
    down: frozenset[str]
    # Deleting (AWS reports "this resource is being deleted") is neither `up` nor `down`
    # (user decision 2026-10-21, QA round C). Endpoints, NATs and attachments removed on
    # purpose left a red "broken, healthy -> abnormal" line before "gone", and customers
    # read that as an outage. Verdict = `none` + `deleting: true` (schema 1.12.0), and the
    # history does not record that transition (`history.py`).
    deleting: frozenset[str]
    attribute: str = "state"


def _rule(
    api: str,
    *,
    up: tuple[str, ...],
    down: tuple[str, ...] = (),
    # No default on purpose: the "being deleted" vocabulary differs per type (`deleting`,
    # `shutting-down`, `delete-in-progress`, `DELETING`, `Deleting`, ECS `draining`). One
    # regex for all would also swallow `delete-failed` (a failure = abnormal). Types with no
    # deleting state (VPC, subnet, LB ...) write `()` explicitly, so a new type that forgets
    # this field breaks at import.
    deleting: tuple[str, ...],
    attribute: str = "state",
) -> _Rule:
    # Note: compare with casefold. Service files keep AWS values **as is**
    # (`services/vpc_endpoint.py:28`, `load_balancer.py:149` = `str(...)`, no normalization).
    # AWS docs show the endpoint state as capitalized `Available` but real runs returned
    # lowercase. If either form fell into "unknown value", the whole screen would become `?`.
    # The precedent is `alive()` in `services/base.py:748`.
    rule = _Rule(
        api=api,
        up=frozenset(s.casefold() for s in up),
        down=frozenset(s.casefold() for s in down),
        deleting=frozenset(s.casefold() for s in deleting),
        attribute=attribute,
    )
    # If one value sat in two sets, the check order in `_judge` would decide the verdict:
    # a rule the table does not state.
    if (
        (rule.up & rule.down)
        or (rule.up & rule.deleting)
        or (rule.down & rule.deleting)
    ):
        raise ValueError(f"{api}: up·down·deleting 이 겹친다")
    return rule


# The "tier 1 (`Describe*`) basis" column of the ADR 0006 O7 "nodes" table. The table is the
# canon and `test_o7_node_table_matches_the_rules` enforces that the key sets match. Adding a
# row to the table without a rule here means that type silently gets no state.
NODE_RULES: dict[str, _Rule] = {
    # Transitional states (creating, awaiting acceptance) are `down` (ADR 0006 W3 rule 2:
    # `up` is only for values that guarantee "accepting now"). A value missing from the lists
    # falls to `none` ("not observable") and the history then shows "not observable ->
    # healthy" (QA round B, measured 2026-10-13).
    # Deleting is the exception (user decision 2026-10-21, QA round C): the `deleting` set.
    # As `down`, every resource deleted on purpose would leave a red "broken" before "gone".
    # Failures (`failed`, `delete-failed`, `Delete_Failed` ...) stay `down`.
    # Fully gone values such as `deleted` and `terminated` are dropped as whole nodes by the
    # structure side (`GONE_STATES` in `services/base.py`). They are still listed here so
    # that, if that filter ever goes away, fully deleted resources do not turn red.
    # AWS `VpcState` is only pending or available; a deleted VPC leaves the list at once.
    "vpc": _rule("ec2:DescribeVpcs", up=("available",), down=("pending",), deleting=()),
    "subnet": _rule(
        "ec2:DescribeSubnets",
        up=("available",),
        down=("pending", "unavailable", "failed", "failed-insufficient-capacity"),
        deleting=(),  # a deleted subnet leaves the list at once
    ),
    # Note: the IGW value is not the raw AWS value. `services/internet_gateway.py:55-57`
    # folds it with `any(alive(...))` into **only two values, `attached`/`detached`** (8
    # `attached` in a real run). So listing `attaching`/`detaching` under down would be an
    # **unreachable setting** (not an assertion, but the same illness: a dead line that looks
    # like coverage). We do not list them.
    # Instead, a **known limitation**: `DEAD_STATES` of `alive()` (`services/base.py:189-206`)
    # lacks `attaching`, so **an IGW being attached is also `attached`=`up`**. It does not draw
    # attaching as broken, but it draws "not yet attached" as "attached". The state finishes
    # within one 5-minute cycle, so we accept it for now. Fixing it needs the service file to
    # emit 3 values (a structure contract change).
    "internet_gateway": _rule(
        "ec2:DescribeInternetGateways",
        up=("attached",),
        down=("attaching", "detaching", "detached"),
        # Only `attached`/`detached` exist (see above). Detaching is a configuration change,
        # not a deletion.
        deleting=(),
    ),
    "nat_gateway": _rule(
        "ec2:DescribeNatGateways",
        up=("available",),
        down=("pending", "failed"),
        deleting=("deleting", "deleted"),
    ),
    "transit_gateway": _rule(
        "ec2:DescribeTransitGateways",
        # `modifying` = settings are being changed; it keeps carrying routes meanwhile
        up=("available", "modifying"),
        down=("pending",),
        deleting=("deleting", "deleted"),
    ),
    "transit_gateway_attachment": _rule(
        "ec2:DescribeTransitGatewayAttachments",
        up=("available", "modifying"),
        down=(
            "initiating",
            "initiatingrequest",
            "pendingacceptance",
            "pending",
            "rollingback",
            "failed",
            "failing",
            "rejected",
            "rejecting",
        ),
        deleting=("deleting", "deleted"),
    ),
    "vpc_peering_connection": _rule(
        "ec2:DescribeVpcPeeringConnections",
        up=("active",),
        down=(
            "initiating-request",
            "pending-acceptance",
            "provisioning",
            "expired",
            "rejected",
            "failed",
        ),
        deleting=("deleting", "deleted"),
    ),
    "vpc_endpoint": _rule(
        "ec2:DescribeVpcEndpoints",
        up=("available",),
        down=(
            "pendingacceptance",
            "pending",
            "partial",
            "failed",
            "rejected",
            "expired",
        ),
        # AWS docs show `Deleting`/`Deleted` capitalized, real runs return lowercase;
        # casefold accepts both
        deleting=("deleting", "deleted"),
    ),
    # `State.Code` is the first verdict, and the target state (`DescribeTargetHealth`,
    # a state-tier follow-up call) can lower `active` to `down`: "the LB is alive but
    # every target is unhealthy" (`_with_targets` below, ADR 0006 W3 item 2).
    "load_balancer": _rule(
        "elasticloadbalancing:DescribeLoadBalancers",
        # `active_impaired` = some AZs are impaired but the rest still accept traffic (the
        # reason text says so, see `_FOLDED_WHY`)
        up=("active", "active_impaired"),
        down=("provisioning", "failed"),
        # `State.Code` is only active, provisioning, active_impaired or failed; a deleted LB
        # leaves the list at once
        deleting=(),
    ),
    # W3 (ADR 0006 O7 "W2 -> W3 verdict rules"). `up` = only values for which AWS guarantees
    # "accepting requests now". Transitions are `down`; `why` carries the AWS value verbatim,
    # so a person reads "restarting". The values of the next five types come from the state
    # probe (`Service.state`), not from structure: the structure document does not have them.
    "rds_db_instance": _rule(
        "rds:DescribeDBInstances",
        up=(
            "available",
            "backing-up",
            "modifying",
            "configuring-enhanced-monitoring",
            "configuring-iam-database-auth",
            "configuring-log-exports",
            "configuring-activity-stream",
            "converting-to-vpc",
            "moving-to-vpc",
            "renaming",
            "resetting-master-credentials",
            "storage-optimization",
            "storage-initialization",
            "storage-config-upgrade",
            "delete-precheck",
        ),
        down=(
            "creating",
            "starting",
            "rebooting",
            "stopping",
            "stopped",
            "failed",
            "upgrading",
            "maintenance",
            "storage-full",
            "restore-error",
            "insufficient-capacity",
            "incompatible-create",
            "incompatible-network",
            "incompatible-option-group",
            "incompatible-parameters",
            "incompatible-restore",
            "inaccessible-encryption-credentials",
            "inaccessible-encryption-credentials-recoverable",
        ),
        deleting=("deleting",),
    ),
    # The value is what the probe folded from `status` + task counts (`state` in
    # `services/ecs_service.py`).
    "ecs_service": _rule(
        "ecs:DescribeServices",
        up=("active", "active-under-desired"),
        down=("active-no-running-tasks", "active-desired-zero"),
        # `DRAINING` = tasks are being removed after `DeleteService` (AWS docs: "the service
        # is being deleted"); `INACTIVE` = deleted
        deleting=("draining", "inactive"),
    ),
    "sagemaker_notebook_instance": _rule(
        "sagemaker:ListNotebookInstances",
        up=("InService",),
        down=("Pending", "Stopping", "Stopped", "Failed", "Updating"),
        deleting=("Deleting",),
    ),
    "sagemaker_domain": _rule(
        "sagemaker:ListDomains",
        up=("InService", "Updating"),
        down=("Pending", "Failed", "Delete_Failed", "Update_Failed"),
        deleting=("Deleting",),  # `Delete_Failed` is a failure and stays in `down`
    ),
    "sagemaker_endpoint": _rule(
        "sagemaker:ListEndpoints",
        up=("InService", "Updating", "SystemUpdating"),
        down=(
            "Creating",
            "OutOfService",
            "RollingBack",
            "UpdateRollbackFailed",
            "Failed",
        ),
        deleting=("Deleting",),
    ),
    # EIC: structure already carries `state` (header of `services/ec2_instance_connect_endpoint.py`).
    # W3, second-wave collectors (O7 "second-wave collectors" table). EC2 structure carries
    # `state`; EKS and Network Firewall come from the probe.
    "ec2_instance": _rule(
        "ec2:DescribeInstances",
        up=("running",),
        down=("pending", "stopping", "stopped"),
        # The two stages of terminate. Stop (`stopping`, `stopped`) is not a deletion and
        # stays in `down`.
        deleting=("shutting-down", "terminated"),
    ),
    "eks_cluster": _rule(
        "eks:DescribeCluster",
        up=("ACTIVE", "UPDATING"),
        down=("CREATING", "FAILED", "PENDING"),
        deleting=("DELETING",),
    ),
    "network_firewall": _rule(
        "network-firewall:DescribeFirewall",
        up=("READY",),
        down=("PROVISIONING",),
        deleting=("DELETING",),
    ),
    "ec2_instance_connect_endpoint": _rule(
        "ec2:DescribeInstanceConnectEndpoints",
        up=("create-complete", "update-complete"),
        down=(
            "create-in-progress",
            "create-failed",
            "update-in-progress",
            "update-failed",
            "delete-failed",  # deletion failed = abnormal
        ),
        deleting=("delete-in-progress", "delete-complete"),
    ),
    # Second-wave Site-to-Site VPN, 3 types (O7 "Site-to-Site VPN" table, schema 2.6.0). The
    # two gateways carry `state` in structure (raw AWS); the VPN connection value is folded
    # from tunnel telemetry by the probe (`services/vpn_connection.py`).
    # Tunnel UP/DOWN is not in the structure document (no state there); it arrives only as a
    # probe value.
    "vpn_gateway": _rule(
        "ec2:DescribeVpnGateways",
        up=("available",),
        down=("pending",),
        deleting=("deleting", "deleted"),
    ),
    "customer_gateway": _rule(
        "ec2:DescribeCustomerGateways",
        up=("available",),
        down=("pending",),
        deleting=("deleting", "deleted"),
    ),
    # A connection with only one tunnel down still passes traffic (that is why AWS gives two
    # tunnels). It is `up`, and the reason text says "one tunnel is down". Both down = `down`.
    "vpn_connection": _rule(
        "ec2:DescribeVpnConnections",
        up=("available", "available-one-tunnel-down"),
        down=("available-all-tunnels-down", "pending"),
        deleting=("deleting", "deleted"),
    ),
    # Second-wave Direct Connect, 3 types (O7 node table DX rows, ADR 0010 "consequences").
    # W3 rule 2 as is: `up` = only values that guarantee "accepting now", transitions are
    # `down`, and the AWS value `unknown` is deliberately in no set (-> `none` + reason =
    # "we do not know"). Connection and DX gateway carry `state` in structure (raw AWS); the
    # VIF value is folded by the probe from BGP peer up/down (`state` in
    # `services/direct_connect_virtual_interface.py`). BGP status is not in the structure
    # document (no state there).
    "direct_connect_connection": _rule(
        "directconnect:DescribeConnections",
        up=("available",),
        down=(
            "ordering",
            "requested",
            "pending",
            "down",
            "rejected",
        ),
        deleting=("deleting", "deleted"),
    ),
    # A VIF with only some peers down still passes traffic (over the remaining peers), the
    # same policy as VPN "some tunnels down".
    "direct_connect_virtual_interface": _rule(
        "directconnect:DescribeVirtualInterfaces",
        up=("available", "available-some-bgp-down"),
        down=(
            "available-all-bgp-down",
            "confirming",
            "verifying",
            "pending",
            "down",
            "testing",
            "rejected",
        ),
        deleting=("deleting", "deleted"),
    ),
    # Global node (`region` = null). Its verdict slot is decided by the "global seat" rule in
    # `build_observation` below.
    "direct_connect_gateway": _rule(
        "directconnect:DescribeDirectConnectGateways",
        up=("available",),
        down=("pending",),
        deleting=("deleting", "deleted"),
    ),
    # #114 (schema 2.9.0, ADR 0013): services that use IPs inside a VPC (O7 "#114" table). All
    # values come from the state probe (not in the structure document). W3 rule 2 as is:
    # `up` = only values that keep accepting connections (config change, snapshot); creating,
    # deleting, rebooting and network mismatch = `down`.
    "elasticache_cluster": _rule(
        "elasticache:DescribeCacheClusters",
        up=("available", "modifying", "snapshotting"),
        down=(
            "creating",
            "incompatible-network",
            "rebooting cluster nodes",
            "restore-failed",
        ),
        deleting=("deleting", "deleted"),
    ),
    "rds_db_cluster": _rule(
        "rds:DescribeDBClusters",
        up=(
            "available",
            "backing-up",
            "modifying",
            "renaming",
            "resetting-master-credentials",
            "update-iam-db-auth",
            "storage-optimization",
            "backtracking",
        ),
        down=(
            "creating",
            "failing-over",
            "inaccessible-encryption-credentials",
            "inaccessible-encryption-credentials-recoverable",
            "maintenance",
            "migrating",
            "migration-failed",
            "promoting",
            "starting",
            "stopped",
            "stopping",
            "upgrading",
            "cloning-failed",
            "preparing-data-migration",
        ),
        deleting=("deleting",),
    ),
    # The probe folds `DomainProcessingStatus` (or, when absent, the Deleted/Created/Processing
    # booleans) into one value (`services/opensearch_domain.py`). During a blue/green update
    # (Modifying, UpgradingEngineVersion, UpdatingServiceSoftware) the old nodes keep serving
    # requests, so those are `up`.
    "opensearch_domain": _rule(
        "es:DescribeDomains",
        up=("Active", "Modifying", "UpgradingEngineVersion", "UpdatingServiceSoftware"),
        down=("Creating", "Isolated"),
        deleting=("Deleting",),
    ),
    # Rolling updates and maintenance (UPDATING, MAINTENANCE) cycle brokers one at a time, so
    # the cluster keeps accepting: `up`. Healing and broker reboots make some partitions lose
    # their leader meanwhile: `down` (the reason text carries the AWS value verbatim).
    "msk_cluster": _rule(
        "kafka:ListClustersV2",
        up=("ACTIVE", "UPDATING", "MAINTENANCE"),
        down=("CREATING", "FAILED", "HEALING", "REBOOTING_BROKER"),
        deleting=("DELETING",),
    ),
}

# Values made by the probes (ECS and others) are not raw AWS values. Writing "AWS reported
# state = ..." in `why` for them would be false, so they get their own reason text.
_FOLDED_WHY: dict[str, str] = {
    "active_impaired": "로드 밸런서의 일부 AZ 가 손상됐습니다(active_impaired) — 나머지 AZ 로 요청을 받습니다",
    "active-no-running-tasks": "서비스는 ACTIVE 이지만 실행 중인 태스크가 0개입니다(원하는 수 > 0)",
    "active-desired-zero": "원하는 태스크 수가 0입니다 — 서비스가 멈춰 있습니다",
    # Values the VPN probe folded from tunnel telemetry (`VgwTelemetry[].Status`).
    "available-one-tunnel-down": "VPN 연결은 available 이지만 터널 일부가 DOWN 입니다 — 나머지 터널로 연결됩니다",
    "available-all-tunnels-down": "VPN 연결은 available 이지만 터널이 전부 DOWN 입니다 — 온프레미스로 연결되지 않습니다",
    # Values the DX VIF probe folded from BGP peer status (`bgpPeers[].bgpStatus`).
    "available-some-bgp-down": "VIF 는 available 이지만 BGP 피어 일부가 down 입니다 — 나머지 피어로 연결됩니다",
    "available-all-bgp-down": "VIF 는 available 이지만 BGP 피어가 전부 down 입니다 — 이 VIF 로는 온프레미스 경로가 없습니다",
}

# The O7 "edges" table. `route` is a boolean, so `_observe_route()` below handles it instead
# of a rule.
#
# `association` comes from two collectors and one of them has no evidence:
#   - `services/route_table.py:66-72`: AWS `AssociationState.State` (default `associated`)
#   - `services/network_acl.py:25-35`: the **constant** `"associated"`; it never looks at
#     the AWS response.
# Judging by edge type alone would make every NACL-subnet line `up` forever, and a verdict
# that is dead as a whole draws the same picture. So `_association_has_evidence()` below
# splits by the **source node type** and sends NACL associations to `none` (no means to
# observe).
EDGE_RULES: dict[str, _Rule] = {
    "association": _rule(
        "ec2:DescribeRouteTables",
        up=("associated",),
        down=("failed", "disassociated"),
        # Associations have no "being deleted": a disassociating or disassociated association
        # produces no line at all (`DEAD_STATES` in `services/base.py`). `disassociated` in
        # `down` above is kept from the old version (it is never reached).
        deleting=(),
    ),
}

ROUTE_API = "ec2:DescribeRouteTables"
TGW_ROUTE_API = "ec2:SearchTransitGatewayRoutes"

# Implementation of the association note above: source node type -> does it have evidence.
ASSOCIATION_EVIDENCE: dict[str, bool] = {"route_table": True, "network_acl": False}
# Shown verbatim in the "reason" column on screen, so it is customer wording (polite form,
# docs/qa/copy-a.md). The basis (`services/network_acl.py:31` sets the constant
# `associated`, so reading it as `up` gives the same picture even when the verdict is dead)
# is in the EDGE_RULES note above.
NO_MEANS_NACL_ASSOCIATION = "네트워크 ACL 과 서브넷의 연결에는 AWS 가 상태를 제공하지 않습니다 — 이 연결의 상태는 판정하지 않습니다"

# The O7 `none` rows: create an entry and mark it `?` (people must be told "there is no
# means to observe this"). Do not mix these with the "no state" rows (route_table, peering,
# account, region), which create **no entry**. Do not mix them with the "tier 2 only" rows
# (`METRIC_ONLY_EDGES` below) either; those get an entry only when tier 2 answered.
NO_MEANS_NODES: dict[str, str] = {
    "security_group": (
        "보안 그룹은 규칙의 묶음이며 AWS 가 「상태」를 제공하지 않습니다 — 트래픽을 막고 있는지는 "
        "규칙과 트래픽을 함께 봐야 알 수 있고, 이를 관측할 수단이 없습니다"
    ),
    "network_acl": (
        "네트워크 ACL 은 규칙의 묶음이며 AWS 가 「상태」를 제공하지 않습니다 — 트래픽을 막고 있는지는 "
        "규칙과 트래픽을 함께 봐야 알 수 있고, 이를 관측할 수단이 없습니다"
    ),
    "auto_scaling_group": (
        "Auto Scaling 그룹은 인스턴스의 논리적 묶음입니다 — 트래픽은 그룹 안의 인스턴스가 처리하며, "
        "그룹의 인스턴스 수로는 트래픽 흐름을 판단할 수 없습니다"
    ),
}
NO_MEANS_EDGES: dict[str, str] = {
    "security_group_reference": (
        "보안 그룹 참조는 규칙이 만든 관계입니다 — AWS 가 이 관계의 상태를 보고하지 않습니다"
    ),
}

# The O7 "no state" rows. These create **no entry** in observations.
NO_STATE_NODES = frozenset(
    {
        "account",
        "region",
        "route_table",
        # A TGW route table sits where route_table does: the node has no state (the TGW
        # carries the picture) but its paths (`route` edges) are judged. That is why it **is**
        # in `OBSERVED_RESOURCE_TYPES` below.
        "transit_gateway_route_table",
        # CloudFront rules are deferred because the metric region axis does not fit (see the
        # `OBSERVED_RESOURCE_TYPES` note). Observation never calls it, so this line exists only
        # for the cross-check with the O7 table.
        "cloudfront",
        # Two derived nodes (schema 2.7.0, built by LB target resolution) with no state API of
        # their own. Target health is carried by the `load_balancer_target` line.
        "lambda_function",
        "external_ip",
        # Route 53 hosted zone (2.8.0): a zone has no "is it alive" (record configuration only;
        # the state tier is not called).
        "route53_hosted_zone",
        # S3 bucket (2.8.0, derived node): S3 is not read (only the CloudFront origin name).
        "s3_bucket",
        # Batch D (2.10.0, ADR 0006 O7 "batch D" rows): all four have no state for now. Tier 1
        # and tier 2 for API Gateway, proxy and accelerator are follow-ups.
        "elastic_ip",
        "api_gateway",
        "rds_db_proxy",
        "global_accelerator",
        # #129 (2.11.0, ADR 0006 O7 "#129" rows): Cloud WAN core network and VPC Lattice service
        # network and service have no state for now (tier 1 and tier 2 are follow-ups).
        "core_network",
        "lattice_service_network",
        "lattice_service",
        # 2.12.0 (ADR 0014, ADR 0006 O7 "WAF" row): WAF web ACL has no state (configuration
        # only; allow and block count metrics are a follow-up).
        "waf_web_acl",
        # The three Direct Connect types got tier 1 rules on 2026-10-13 and left this set
        # (`NODE_RULES` above, O7 DX rows). Their tier 2 probe is still a follow-up
        # (`metrics.METRIC_PENDING_TYPES`; DXGW has no metrics).
    }
)

# #133 (2026-10-21, ADR 0006 decision 14): appear/disappear of stateless cards comes from
# the two structure documents. The "no state" nodes above have no observation entry, so a
# history that compared only two observation documents never wrote a line for them (QA round
# C: the test stack was deleted, yet 8 types such as API Gateway and Global Accelerator showed
# no "gone"). So the history (`history.apply_history`) compares the card lists of the
# structure documents the two observations were drawn against. No new observation entries and
# no new AWS calls (the `?` pill and the call count of the 5-minute function stay the same).
# Value = the collection kinds that make that card appear in the structure document. The
# structure on the side without the card must have read that slot as `ok` before
# "disappeared/appeared" is trusted (if it could not read it, it counts as an unread slot,
# invariant 4). With two or more kinds, **all** must be `ok` (the id does not tell which
# response the card came from).
# Left out on purpose: `account`, `region` (containers); `route_table`,
# `transit_gateway_route_table` (their picture is carried by route and association lines,
# which do have observation entries); `external_ip` (only an IP registered with an LB; the
# `load_balancer_target` line already says when a registration appears or goes away).

PRESENCE_ONLY_NODES: dict[str, tuple[str, ...]] = {
    "cloudfront": ("cloudfront",),
    # CloudFront S3 origins only (`origins.py`; S3 itself is not read). A row means the card
    # appeared or disappeared, not that a bucket was created or deleted.
    "s3_bucket": ("cloudfront",),
    "route53_hosted_zone": ("route53_hosted_zone",),
    "lambda_function": ("lambda_function",),
    "elastic_ip": ("elastic_ip",),
    # REST (`api_gateway`) and HTTP/WebSocket (`api_gateway_v2`) build the same card type.
    "api_gateway": ("api_gateway", "api_gateway_v2"),
    "rds_db_proxy": ("rds_db_proxy",),
    # #129 (2.11.0): each of the three is built by its own collection kind (the Lattice
    # service network to service association is only a line, it builds no card).
    "core_network": ("core_network",),
    "lattice_service_network": ("lattice_service_network",),
    "lattice_service": ("lattice_service",),
    "global_accelerator": ("global_accelerator",),
    # 2.12.0 (ADR 0014): the regional and the CloudFront-scope collection kinds build the
    # same card type (same shape as API Gateway).
    "waf_web_acl": ("waf_web_acl", "waf_web_acl_global"),
}
# Peering moved to "flow log only" below on 2026-09-28. `origin` (#43, CloudFront -> LB) has
# no state: CloudFront gives no per-origin state and its metrics have no origin dimension
# (distribution level only).
# The O7 cross-check (`test_edge_rules_match_the_o7_table`) uses this name to check "no-state
# edges in the table == no-state edges in the code"; changing only one side turns it red.
# `endpoint_provider` (2.8.0, GWLB endpoint -> GWLB) is the same: it says where traffic is
# configured to go. The endpoint state is on the node (same `State`) and the flow is measured
# by the `endpoint_connection` tier 2. There is no separate response to attach to the line.
# `dns_alias` and `zone_association` (2.8.0, Route 53) are the same: where a name is
# configured to point, and whether it is configured to resolve in that VPC.
NO_STATE_EDGES: frozenset[str] = frozenset(
    {"origin", "endpoint_provider", "dns_alias", "zone_association"}
    # Batch D (2.10.0): all four say where traffic is configured to go. Target health (proxy,
    # accelerator) is a follow-up.
    | {"eip_association", "vpc_link", "proxy_target", "accelerator_endpoint"}
    # #129 (2.11.0): the transport a Connect rides on, Cloud WAN attachments, Lattice
    # associations and targets = how things are wired (configuration). The state of the
    # Connect attachment itself is on its node (the transit_gateway_attachment rule);
    # connection and target health are follow-ups.
    | {
        "connect_transport",
        "core_network_attachment",
        "lattice_vpc_association",
        "lattice_service_association",
        "lattice_target",
    }
    # 2.12.0 (ADR 0014): the web ACL filters in front of that resource = configuration
    | {"waf_protection"}
)

# The O7 "flow log only" rows (ADR 0008 "D4b revision", S5 stage 1, optional). Tier 1 evidence
# is on the node (same `Status.Code`) and there is no tier 2 metric either (no peering
# namespace, last row of ADR 0008 D2). An entry exists **only when the customer turned on flow
# logs and we read them and found a round-trip pair**: `live`, grade B, `observed_on`. No pair
# or unread logs = **no row**; stage 1 only says "it flows".
# Do not merge with `METRIC_ONLY_EDGES`. The exemption (no row is not a defect) is the same but
# the basis differs; merged, the tier 2 ledger (`item_count`) would count flow log rows as
# metrics. Rows are **made** in one place only, `_flow_log_rows` (S5 U7, ADR 0008 "D4b
# revision" 5-2). The tier 1 loop skips peering, and the tier 1 ledger does not count these rows.
FLOW_LOG_ONLY_EDGES = frozenset({"peering"})

# The two target kinds flow logs name as a segment (path numbers 8 and 2 -> IGW, 4 and 5 ->
# peering). The route row `by_subnet` is attached only to rows that go to these targets (see
# the schema note on `by_subnet`).
FLOW_LOG_TARGETS = ("internet_gateway/", "vpc_peering_connection/")
FLOW_LOG_METRIC = "flow_log"
# Source row reason when no enabled log could be read and each log had a different reason.
# Do not squash them into one line; the reasons are on the log lines.
FLOW_LOG_NONE_READ = "켜진 흐름 로그를 하나도 읽지 못했다 — 이유는 로그마다 적었다"

# The O7 "tier 2 only" rows (ADR 0008 D8-1). These three edges get an entry **only when tier 2
# actually answered for that segment**; otherwise there is **no row** (= grade E of D1, a line
# without evidence on screen).
#
# Not attaching a tier 1 rule is the decision. The three edges do carry the state of the owning
# resource (`services/transit_gateway_attachment.py:32-56`, `vpc_endpoint.py:64-78`,
# `load_balancer.py:211-224`), but judging by that value breaks two things:
#  1. O7 rule 1: putting the same API field on **both** node and edge is the shape of the old
#     end-to-end inference. When the attachment node already says `up` from `available`, the
#     line saying `up` from the same value makes "the segment was measured" and "the resource
#     is alive" indistinguishable on screen.
#  2. The `attachment` edge comes from **two collectors** with different healthy words (TGW =
#     `available`, IGW = `attached`): the same vocabulary split `association` hit (see above).
# So for these three the `status` is made only by tier 2: `live` (traffic > 0), `down` (zero
# traffic + a blocking signal), `up` (measured, zero). With tier 2 off, all three stay silent.
METRIC_ONLY_EDGES = frozenset(
    {"attachment", "endpoint_connection", "load_balancer_placement"}
)

# The coverage kind of an edge = the kind of the response that produced the edge (ADR 0006
# O10). Judging by an endpoint node kind is wrong: a `route` edge has a route_table source and a
# NAT/IGW/TGW target, and even when that target kind is denied the path itself is inside the
# route_table response. `association` and `attachment` are not here; `EDGE_RESOURCE_FROM_SOURCE`
# below handles them.
EDGE_SOURCE_RESOURCE: dict[str, str] = {
    "security_group_reference": "security_group",
    # The two tier 2 only edges (`METRIC_ONLY_EDGES` above). Without them here, `readable()`
    # does not know the kind and **silently returns False**, so no row is ever made: tier 2
    # answers are dropped.
    "endpoint_connection": "vpc_endpoint",
    "load_balancer_placement": "load_balancer",
    # The flow log only edge (`FLOW_LOG_ONLY_EDGES` above). The line comes from the peering
    # response (`vpc_peering_connection.py`, source = the `pcx-` node). Missing here for the
    # same reason, flow logs could find the pair and still never make a row.
    "peering": "vpc_peering_connection",
    # LB -> target (2.7.0, ADR 0002 section 8): the line comes from the LB
    # `DescribeTargetHealth` response (`lb_targets.py`). Missing here, `readable()` silently
    # returns False and target lines never get health.
    "load_balancer_target": "load_balancer",
}

# When one kind comes from several collectors its coverage kind cannot be fixed, so it is read
# from the source node type:
#   - `association`: route_table or network_acl
#   - `attachment`: transit_gateway_attachment (TGW side and VPC side lines) or
#     internet_gateway (IGW to VPC)
#   - `route`: route_table or transit_gateway_route_table (W2). While it was a fixed mapping
#     (`route_table`), TGW table paths looked at the **VPC route table slot**: when that slot was
#     denied the TGW paths vanished for no reason, and when the TGW table slot was denied the
#     paths stayed (found in W2, fixed in W3).
# A fixed mapping makes IGW attachments look at the **wrong coverage slot** and silently vanish
# in accounts where that slot is denied. This set must follow the **same rule** as
# `metrics._resource_of_edge()` (= source node kind); if they split, the slot tier 2 answered
# and the tier 1 coverage slot disagree.
EDGE_RESOURCE_FROM_SOURCE = frozenset({"association", "attachment", "route"})

# The types `observe` calls **again** = only those with tier 1 evidence.
#
# `security_group` and `network_acl` are absent on purpose. They can only yield `none`
# (`NO_MEANS_NODES` above), and `none` is not an AWS response but our judgment that "AWS does
# not report such a thing", so there is zero reason to call them. Their ids are already in the
# structure document, and entries are built from there. Conversely `route_table` **is** here
# although it has no state: route and association edges come only from its response, and both
# of those have state.
#
# The four collectors (`ec2_instance`, `auto_scaling_group`, `eks_cluster`,
# `network_firewall`) got tier 1 verdicts in W3 (ADR 0006 O7 "second-wave collectors" table).
# Only `auto_scaling_group` is absent on purpose: a logical group that can only yield `none`
# (`NO_MEANS_NODES`), so zero reason to call it (same as SG and NACL).
#
# `cloudfront` is absent on purpose, for a different reason than ASG: not missing metrics but a
# **region mismatch**. CloudFront metrics live in the `AWS/CloudFront` namespace, which exists
# **only in us-east-1**, while `observe` walks the (account, region) product and asks the
# CloudWatch of that region. Adding it now would make **every distribution "cannot verify"
# forever** for customers who did not put us-east-1 in scope (not one slot but all of
# CloudFront, which people read as "the feature is broken", invariant 4). Pinning the metric
# axis to us-east-1 is a change to the coordinate rules in `metrics.py`, a separate PR. Not yet
# measured on a real account. Appear/disappear still reaches the history regardless of this
# list; it comes from the two structure documents (`PRESENCE_ONLY_NODES` above, #133).
#
# So 26 of the 30 types are called again (DX 3 added 2026-10-13, VPN 3 in 2.6.0, the 7 W2 types
# plus 3 second-wave in W3; originally 10 of 17). This is the measured form of ADR 0004 D2-2
# pitfall 1 ("there is no state-only API ... it does not shrink proportionally"): the two
# skipped types are a small share of the kinds and do not create margin for the 5-minute
# cycle. Margin has to come from parallelism or a scope cap (the two D2-2 prerequisites).
OBSERVED_RESOURCE_TYPES: tuple[str, ...] = (
    "vpc",
    "subnet",
    "route_table",
    "internet_gateway",
    "nat_gateway",
    "transit_gateway",
    "transit_gateway_attachment",
    "vpc_peering_connection",
    "vpc_endpoint",
    "load_balancer",
    # W3: the 7 W2 collection types. The TGW route table is called for its paths (see the
    # `NO_STATE_NODES` note).
    "transit_gateway_route_table",
    "rds_db_instance",
    "ecs_service",
    "sagemaker_notebook_instance",
    "sagemaker_domain",
    "sagemaker_endpoint",
    "ec2_instance_connect_endpoint",
    # W3: the 3 second-wave collectors (ASG is not called, see the note above).
    "ec2_instance",
    "eks_cluster",
    "network_firewall",
    # 2.6.0: the 3 Site-to-Site VPN types.
    "vpn_gateway",
    "customer_gateway",
    "vpn_connection",
    # Second-wave Direct Connect, 3 types (tier 1 only, 2026-10-13). DXGW is global, so the
    # same list is read again in every region (ADR 0010 section 2, "coverage is per region").
    # Its verdict slot follows the "global seat" rule in `build_observation`.
    "direct_connect_connection",
    "direct_connect_virtual_interface",
    "direct_connect_gateway",
    # #114 (2.9.0): tier 1 only (probe values). Tier 2 (`AWS/ElastiCache` and others) is a
    # follow-up (`metrics.METRIC_PENDING_TYPES`).
    "elasticache_cluster",
    "rds_db_cluster",
    "opensearch_domain",
    "msk_cluster",
)

# The 6 coverage status words. A snapshot value outside them is not passed through as `ok`
# but dropped to `error` (invariant 4: never read the unknown as success).
#
# `partial` is missing here on purpose (ADR 0006 O10). "Only part was read" is not a status
# value but is expressed as **`ok` rows and failure rows together for the same (account,
# region)**. One value cannot say what was read, so it could not decide which targets may get
# a state.
_COVERAGE_VOCAB = frozenset(
    {"ok", "denied", "throttled", "unsupported", "error", "skipped"}
)


@dataclass(frozen=True, slots=True)
class Observation:
    """Store target state, traffic evidence, and reasons for unknown
    details.

    target_id: Observed Node.id or Edge.id
    target_kind: Target kind (node or edge)
    status: Verdict based on target state and traffic evidence
    why: Reason for the verdict or for an unknown state
    evidence: APIs, metrics, observation times, and other verdict
        evidence
    error_count: Observed error count
    partial_reasons: Reasons for incomplete information
    drops: Drop or error metric aggregate
    by_subnet: State details by subnet
    targets: Load balancer target counts by health state
    bgp: BGP peer counts by state
    tunnels: VPN tunnel state details
    deleting: Whether the resource is being deleted

    Note: **`partial` is not stored; it is derived from the reasons.** partial
    is True when partial_reasons is nonempty.

    The schema requires **at least one** reason when `partial: true`
    (`observation.schema.json:189-192`). Holding the two separately lets code
    produce the schema violation "`partial=True` with no reasons", and it did:
    `_judge`'s "unknown value" path and `_no_rule` (measured 2026-09-24: leaving a
    VPC `State` as an unknown value and validating the document gave
    `'partial_reasons' is a required property`). Those two paths passed only
    because **no test ever produced a partial=True document**, so they were
    unmeasured, not passing (verification rule). Deriving it makes that violation
    **impossible to express**.
    """

    target_id: str
    target_kind: str
    status: str
    why: str | None
    evidence: dict[str, Any] | None
    error_count: int | None
    partial_reasons: tuple[Reason, ...] = ()
    # A field of the row itself, not inside `evidence` (`drops` in `observation.schema.json`).
    # The renderer reads `row.drops` to draw "drops N" on the line badge (`wireBadge` in
    # `renderer/flow.js`) and the line panel (`showWirePanel`). `None` = "not measured or no
    # drop metric", and then **no key is written** (`to_dict` below).
    drops: int | None = None
    # Route rows only: per-subnet flow log evidence (schema `by_subnet`, ADR 0008 "D4b
    # revision" 4). The row `status` stays tier 1. Empty = no key, so a document with flow logs
    # off stays byte-identical to the documents before flow logs.
    by_subnet: tuple[dict[str, Any], ...] = ()
    # LB rows only: target counts (schema `targets`, ADR 0006 W3 item 2). `None` when unread,
    # and then no key: "zero targets" (read, none there) and "unread" stay distinct.
    targets: dict[str, int] | None = None
    # DX VIF rows only: BGP peer counts (schema `bgp`, ADR 0006 O7 DX rows). `None` when
    # unread, and then no key. The verdict (`status`) stays the value the probe folded; this
    # field only adds "how many of how many" (on screen, "some BGP down 1/2").
    bgp: dict[str, int] | None = None
    # VPN connection rows only: per-tunnel state (schema `tunnels`, 1.17.0, user decision
    # 2026-10-24 "tunnel details as in the console"). The verdict stays the probe value; this
    # field only adds which tunnel is DOWN. Empty tuple when unread, and then no key.
    tunnels: tuple[dict[str, Any], ...] = ()
    # The tier 1 value was "being deleted" (schema `deleting`, 1.12.0, user decision
    # 2026-10-21, QA round C). `status` is `none` then.
    # The history uses **this field** to hide transitions caused by deletion (`history.py`).
    # Hiding by the `why` text would silently die the day the wording changes.
    # False = no key, so documents stay byte-identical to 1.11.0.
    deleting: bool = False

    @property
    def partial(self) -> bool:
        return bool(self.partial_reasons)

    def to_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "target_id": self.target_id,
            "target_kind": self.target_kind,
            "status": self.status,
            "why": self.why,
            "evidence": self.evidence,
            "error_count": self.error_count,
            "partial": self.partial,
        }
        # Empty = no key. `[]` would leave room to read it as "partial with no reason".
        if self.partial_reasons:
            doc["partial_reasons"] = [r.to_dict() for r in self.partial_reasons]
        # Only `0` and "no key" are used. The schema also allows `null`, but `null` and
        # absence **mean the same** ("unread or no drop metric"), and using both makes readers
        # hunt for a difference that does not exist. The real split is `0` (measured, zero)
        # versus everything else (ADR 0007).
        if self.drops is not None:
            doc["drops"] = self.drops
        if self.by_subnet:
            doc["by_subnet"] = [dict(item) for item in self.by_subnet]
        if self.targets is not None:
            doc["targets"] = dict(self.targets)
        if self.bgp is not None:
            doc["bgp"] = dict(self.bgp)
        if self.tunnels:
            doc["tunnels"] = [dict(t) for t in self.tunnels]
        if self.deleting:
            doc["deleting"] = True
        return doc

    def with_metric(
        self,
        *,
        status: str | None = None,
        api: str | None = None,
        metric: str | None = None,
        datapoints: int | None = None,
        window_seconds: int | None = None,
        observed_on: str | None = None,
        first_flow_at: str | None = None,
        last_flow_at: str | None = None,
        why: str | None = None,
        error_count: int | None = None,
        reason: Reason | None = None,
        drops: int | None = None,
    ) -> Observation:
        """Return a new Observation with metric evidence and the
        requested state.

        Copy existing evidence before applying API and metric details.
        Add reason
        to partial_reasons when present. Only the tier 2 fields are filled;
        existing evidence is never overwritten as a whole.

        `observed_on` = the target the metric was **actually measured on** (ADR 0008
        D8-2). When it differs from `target_id` the row is grade B (deduced) and the
        renderer says so with a badge. When equal, no key is written: writing its own id
        on every row would make the "deduced" mark meaningless.

        `first_flow_at` / `last_flow_at` = the first and last minute in the window where
        that metric was nonzero (ADR 0008 D6 addition). When unknown, no key is written,
        so "unknown" has one byte form, absence (old documents have none either).
        """
        evidence = dict(self.evidence) if self.evidence else {}
        if api is not None:
            evidence["api"] = api
        if metric is not None:
            evidence["metric"] = metric
            evidence["datapoints"] = datapoints
            evidence["window_seconds"] = window_seconds
        if observed_on is not None and observed_on != self.target_id:
            evidence["observed_on"] = observed_on
        if first_flow_at is not None:
            evidence["first_flow_at"] = first_flow_at
        if last_flow_at is not None:
            evidence["last_flow_at"] = last_flow_at
        return replace(
            self,
            status=status or self.status,
            why=why if why is not None else self.why,
            evidence=evidence or None,
            error_count=error_count if error_count is not None else self.error_count,
            partial_reasons=self.partial_reasons + ((reason,) if reason else ()),
            drops=drops if drops is not None else self.drops,
        )


TARGET_HEALTH_API = "elasticloadbalancing:DescribeTargetHealth"


def _target_detail(attrs: dict[str, Any]) -> dict[str, int]:
    """Map the five state-tier branches to observation keys (1.15.0, #137).

    The branches: health check off, registering, draining, unused, other unavailable.
    They are copied only when all five are present; otherwise `{}` (an older state tier;
    copying only some would make the screen read the missing branches as 0).
    The verdict does not look at these counts: a Lambda target with health checks off is
    not abnormal.
    """
    got = {obs: attrs.get(attr) for attr, obs in TARGET_HEALTH_DETAIL}
    if not all(isinstance(v, int) for v in got.values()):
        return {}
    return {k: int(v) for k, v in got.items()}


def _with_targets(judged: Observation, node: Any) -> Observation:
    """Add target counts to an LB row; lower it to `down` when alive but all targets are unhealthy.

    ADR 0006 W3 item 2. `down` only when **all four** hold: `State.Code` is `active` (first
    verdict `up`), there are targets, zero healthy, and at least one reported unhealthy by
    AWS. Drawing an LB with only registering (`initial`) targets as `down` would turn it red
    on every deploy. When target state could not be read, no counts are invented and the
    reason is attached to the row; the verdict stays `State.Code` (there is no basis to say
    "the LB is dead").
    """
    attrs = node.attributes or {}
    reasons = tuple(r for r in node.partial_reasons or () if r.api == TARGET_HEALTH_API)
    total = attrs.get("target_count")
    if total is None:
        if not reasons:
            return judged
        return replace(judged, partial_reasons=judged.partial_reasons + reasons)
    healthy = int(attrs.get("healthy_target_count") or 0)
    unhealthy = int(attrs.get("unhealthy_target_count") or 0)
    targets = {
        "total": int(total),
        "healthy": healthy,
        "unhealthy": unhealthy,
        **_target_detail(attrs),
    }
    if judged.status == "up" and total > 0 and healthy == 0 and unhealthy > 0:
        return replace(
            judged,
            status="down",
            why=f"대상 {int(total)}개 중 정상 0 — AWS 가 비정상 {unhealthy}개로 보고",
            evidence=_evidence(TARGET_HEALTH_API),
            targets=targets,
        )
    return replace(judged, targets=targets)


def _observe_lb_target(
    edge_id: str, attributes: dict[str, Any], source: Any
) -> Observation:
    """Health of the registrations bundled in one LB -> target line.

    Schema 2.7.0, ADR 0006 O7 edge table `load_balancer_target` row. `targets` = the
    registration count of that line (structure `target_count`) + state-tier health counts
    (`healthy_target_count`, `unhealthy_target_count`). `down` follows the same rule as the
    LB node: registrations exist, zero healthy, at least one reported unhealthy by AWS. A
    line with only registering (`initial`) targets drawn as `down` would turn red on every
    deploy.
    If health could not be read for even one target group of that LB, no counts are made:
    the row is `up` (structure did read the registrations; there is no basis to claim a
    fault) + that reason (`partial`), with no `targets` key (same rule as `_with_targets`).
    """
    reasons = tuple(
        r
        for r in (getattr(source, "partial_reasons", None) or ())
        if r.api == TARGET_HEALTH_API
    )
    total = attributes.get("target_count")
    healthy = attributes.get("healthy_target_count")
    unhealthy = attributes.get("unhealthy_target_count")
    if reasons or not isinstance(total, int) or healthy is None or unhealthy is None:
        return Observation(
            edge_id, "edge", "up", None, _evidence(TARGET_HEALTH_API), 0, reasons
        )
    targets = {
        "total": int(total),
        "healthy": int(healthy),
        "unhealthy": int(unhealthy),
        **_target_detail(attributes),
    }
    if total > 0 and healthy == 0 and unhealthy > 0:
        return replace(
            Observation(
                edge_id,
                "edge",
                "down",
                f"이 선의 대상 {int(total)}개 중 정상 0 — AWS 가 비정상 {int(unhealthy)}개로 보고",
                _evidence(TARGET_HEALTH_API),
                1,
            ),
            targets=targets,
        )
    return replace(
        Observation(edge_id, "edge", "up", None, _evidence(TARGET_HEALTH_API), 0),
        targets=targets,
    )


def _with_bgp(judged: Observation, node: Any) -> Observation:
    """Add BGP peer counts to a DX VIF row (schema `bgp`, 1.6.0). The verdict is not changed.

    "All down = `down`" was already folded by the probe (`state` in
    `services/direct_connect_virtual_interface.py`). Without counts (not the state tier, or
    `bgpPeers` unread) the row is returned as is; no counts are invented.

    When the VIF is not `available` (not yet accepted, deleting and so on) no BGP counts are
    attached. The probe judged that row by lifecycle without looking at BGP, and a "BGP up
    0/1" on it would make people read BGP as the reason for the verdict.
    """
    attrs = node.attributes or {}
    total = attrs.get("bgp_peer_count")
    if total is None or not str(attrs.get("state") or "").startswith("available"):
        return judged
    return replace(
        judged, bgp={"total": int(total), "up": int(attrs.get("bgp_up_count") or 0)}
    )


def _with_tunnels(judged: Observation, node: Any) -> Observation:
    """Add per-tunnel state to a VPN connection row (schema `tunnels`, 1.17.0).

    The verdict is not changed; the probe already folded it (`state` in
    `services/vpn_connection.py`). Without rows (not the state tier, or `VgwTelemetry`
    unread) the row is returned as is; nothing is invented.
    """
    rows = (node.attributes or {}).get("tunnel_status")
    if not isinstance(rows, list) or not rows:
        return judged
    tunnels = []
    for row in rows:
        ip, status, last, message, accepted = (str(row).split("\t") + [""] * 5)[:5]
        t: dict[str, Any] = {"outside_ip": ip, "status": status}
        if last:
            t["last_status_change"] = last
        if message:
            t["status_message"] = message
        if accepted.isdigit():
            t["accepted_route_count"] = int(accepted)
        tunnels.append(t)
    return replace(judged, tunnels=tuple(tunnels))


# Note: the reason code for "there is no rule to judge by". The enum
# (`observation.schema.json:391-399`) has no "unknown value", and that enum must be **byte
# identical** to topology's (two files and two tests are tied together), so we do not add a new
# code. `api_error` is true when read as "we could not use that API's response".
_NO_RULE_CODE = "api_error"


def _evidence(
    api: str,
    *,
    metric: str | None = None,
    datapoints: int | None = None,
    window_seconds: int | None = None,
) -> dict[str, Any]:
    """Tier 1 evidence. Tier 2 fields are filled only with a `MetricLayer` (default off, ADR 0006 D4)."""
    return {
        "api": api,
        "metric": metric,
        "datapoints": datapoints,
        "window_seconds": window_seconds,
    }


def _association_evidence(source_type: str | None) -> bool | None:
    """`True` = judge it, `False` = yield `none`, `None` = unknown source (a defect).

    Why a third value: if another collector later produces `association` edges, whether
    they have evidence is unknown. Falling to `False` would be the **lie** "AWS gives no
    state", and falling to `True` would give `up` without evidence. Saying neither is what
    gets a developer called.
    """
    return ASSOCIATION_EVIDENCE.get(source_type or "")


def _judge(rule: _Rule, value: Any, target_id: str, kind: str) -> Observation:
    # Compare with casefold, but show people the value **exactly as AWS gave it**. Writing
    # the console value `CREATING` as `creating` makes it unfindable in the console (W3 brought
    # the first types with uppercase values).
    raw = value
    value = value.casefold() if isinstance(value, str) else value
    if value in rule.up:
        # A folded value that is `up` (VPN "some tunnels down") states a reason: it is green,
        # but the screen must say there is no redundancy. Raw AWS `up` values get no reason
        # (no remarks on healthy).
        return Observation(
            target_id, kind, "up", _FOLDED_WHY.get(value), _evidence(rule.api), 0
        )
    if value in rule.deleting:
        # Deleting is not "abnormal" (user decision 2026-10-21, QA round C): a resource the
        # customer deleted on purpose leaving a red "broken" reads as an outage. It is not
        # "healthy" either (no guarantee it accepts now, W3 rule 2). So the fact "being
        # deleted" goes into the unjudged slot (`none`). Not `partial`: evidence is not
        # lacking, AWS said exactly what is going on. `error_count` = 0, it is not an error
        # (`null` would make the screen say "could not count").
        return Observation(
            target_id,
            kind,
            "none",
            # Note: shown as is in the "reason" column on screen, in customer wording
            # (polite form, docs/qa/copy-a.md item 13, #130).
            f"삭제 중 — AWS 가 보고한 {rule.attribute} = {raw!r}입니다. 삭제 중인 리소스는 이상으로 판정하지 않습니다"
            "(삭제가 끝나면 이력에 「없어짐」으로 남습니다)",
            _evidence(rule.api),
            0,
            deleting=True,
        )
    if value in rule.down:
        return Observation(
            target_id,
            kind,
            "down",
            _FOLDED_WHY.get(value, f"AWS 가 보고한 {rule.attribute} = {raw!r}"),
            _evidence(rule.api),
            1,
        )
    # Read, but there is no rule to judge it. Swallowing it as `up` draws a fault as healthy;
    # swallowing it as `down` is a false alarm. Both mislead people, so say "unknown"
    # (canvas H1).
    why = (
        f"AWS 가 보고한 {rule.attribute} = {raw!r} 를 판정할 규칙이 ADR 0006 §O7 에 없습니다 "
        "— 표에 값을 더해야 합니다(개발)"
    )
    return Observation(
        target_id,
        kind,
        "none",
        why,
        _evidence(rule.api),
        None,
        (Reason(code=_NO_RULE_CODE, api=rule.api, message=why),),
    )


def _observe_route(
    edge_id: str, attributes: dict[str, Any], source_type: str | None = None
) -> Observation | None:
    """Evaluate a route relationship using its blackhole attribute.

    Treat TGW routes as up. For other routes with unknown blackhole state,
    return none with a reason.

    This is the only exception to §O7 rule 1: a `route_table` node has no state
    field and holds only individual routes. The structure collector folded
    `Routes[].State` into a `blackhole` boolean (real run: 21 `False`).
    Note: **this is the most expensive state in the product.** It is the only
    case that looks connected from the structure but is actually broken, so a
    missing key yields "unknown" instead of falling back to `up`.

    Warning: **two known limitations, both properties of the structure collector
    that cannot be fixed here** (measured 2026-09-23):
    1. `services/route_table.py:296-311` **merges** routes with the same (route
       table, target) **into one edge** and **ORs** `blackhole`. So if two routes
       go to the same NAT and only one is blackhole, **the healthy route is
       reported `down` too** (shown: `10.98.0.0/16` active + `10.99.0.0/16`
       blackhole -> one edge with `blackhole: True`). Which destination died is
       only visible in `attributes["destinations"]`, so `why` lists them.
    2. In the most common case, a route that became blackhole because its target
       was **deleted**, the target node does not exist so the edge is **never
       created** (`collect.py:463-466` unresolved_refs). It vanishes from the
       screen and the observation entirely.
    """
    if source_type == "transit_gateway_route_table":
        # TGW table route lines are built only from routes with `State` = `active`
        # (`_route_edges` in `services/transit_gateway_route_table.py`; blackholes have no
        # destination and become node attributes). So these lines **never have** a
        # `blackhole` key, and sending them to the VPC route "(development)" branch would be
        # false. Known limitation: a route that turned blackhole **loses its line** (same as
        # VPC route limitation 2), so `down` cannot be produced.
        return Observation(edge_id, "edge", "up", None, _evidence(TGW_ROUTE_API), 0)
    if "blackhole" not in attributes:
        why = "이 경로에 blackhole 값이 없습니다 — 구조 수집기가 그 필드를 담지 않았습니다(개발)"
        return Observation(
            edge_id,
            "edge",
            "none",
            why,
            _evidence(ROUTE_API),
            None,
            (Reason(code=_NO_RULE_CODE, api=ROUTE_API, message=why),),
        )
    if attributes["blackhole"]:
        dead = attributes.get("blackhole_destinations")
        if isinstance(dead, list) and dead:
            # 2.13.0: the structure collector carries **only the dead destinations** of this
            # line separately (resolves limitation 1 above), so say which destination.
            return Observation(
                edge_id,
                "edge",
                "down",
                f"경로가 blackhole 입니다 — 대상이 사라졌는데 경로만 남았습니다. 이 선의 목적지 중 "
                f"[{', '.join(str(d) for d in dead)}] 가 blackhole 입니다",
                _evidence(ROUTE_API),
                1,
            )
        # "One or more of the destinations of this line": because of limitation 1 above,
        # saying "all" would be false (older structure documents).
        destinations = attributes.get("destinations") or []
        listed = (
            ", ".join(str(d) for d in destinations) if destinations else "목적지 미기록"
        )
        return Observation(
            edge_id,
            "edge",
            "down",
            # Shown as is in the "reason" column on screen: customer wording (polite form).
            # Markdown emphasis would print as literal asterisks.
            f"경로가 blackhole 입니다 — 대상이 사라졌는데 경로만 남았습니다. 이 선의 목적지 "
            f"[{listed}] 중 하나 이상이 blackhole 이며, 목적지별 상태를 수집하지 않아 "
            "어느 목적지인지는 알 수 없습니다",
            _evidence(ROUTE_API),
            1,
        )
    return Observation(edge_id, "edge", "up", None, _evidence(ROUTE_API), 0)


def _no_means(target_id: str, kind: str, why: str) -> Observation:
    """A `none` row: the entry is made, with no evidence (never observable, so `evidence` is `null`).

    Not `partial`: the evidence is not **incomplete**, it **does not exist**. Writing it as
    partial would make "will it show if I deploy stack B?" look like "yes" (canvas H1, grey
    versus `?`).
    """
    return Observation(target_id, kind, "none", why, None, None)


def _no_rule(target_id: str, kind: str, type_name: str) -> Observation:
    """A type with no row in O7.

    Skipping it quietly would make that screen indistinguishable from "not observable".
    """
    why = (
        f"{kind} 타입 {type_name!r} 에 1층 판정 규칙이 없습니다 — ADR 0006 §O7 에 행을 "
        "먼저 더해야 합니다(개발)"
    )
    return Observation(
        target_id,
        kind,
        "none",
        why,
        None,
        None,
        (Reason(code=_NO_RULE_CODE, api=None, message=why),),
    )


def _describe_by_type(
    snapshot: Snapshot,
) -> dict[tuple[str, str, str], tuple[str, Any]]:
    """Carry tier 1 coverage over **unfolded**, keyed by (account, region, type).

    The previous version (`_fold_describe`) folded by (account, region) and applied "the
    worse side wins". That fold erased "only part was read": one denied type turned the
    whole seat into `denied`, which also removed the basis to claim state for the types that
    **were** read (measured 2026-09-23: a role policy allowed only 4 of 14 actions, the VPC
    was read, yet the whole seat went silent). ADR 0006 O10 brought the type axis back; the
    layer axis (`layer`) is still there, and tier 2 still fails per layer.

    Rows with `region is None` are skipped (account-level facts such as failed region
    discovery; observed targets always have a region). Status values outside the vocabulary
    drop to `error`.
    """
    out: dict[tuple[str, str, str], tuple[str, Any]] = {}
    for entry in snapshot.coverage:
        if entry.region is None:
            continue
        status = entry.status if entry.status in _COVERAGE_VOCAB else "error"
        out[(entry.account_id, entry.region, entry.resource_type)] = (
            status,
            entry.reason.to_dict() if entry.reason else None,
        )
    return out


def is_global_node_id(target_id: str) -> bool:
    """A node whose id has `global` in the region slot (DXGW, CloudFront; ADR 0010 section 2).

    The account container (`account/<id>`) is not one.
    """
    parts = target_id.split("/")
    return "|" not in target_id and len(parts) > 3 and parts[2] == GLOBAL


def global_home(
    describe: dict[tuple[str, str, str], tuple[str, Any]],
    account_id: str,
    resource_type: str,
) -> tuple[str, str] | None:
    """Return an (account ID, region) with a successful global resource
    query.

    describe: Query status and results by (account ID, region, resource
        type)
    account_id: Resource account ID
    resource_type: Resource type

    Choose the first successful region in name order, or return None.

    The seat of a global node = among regions where the describe of that type is `ok` in
    that account, the **first by name**. DXGW has a null `region`, but the call happens in
    every region and **every region returns the same list** (ADR 0010 section 2). So "was it
    read" means "did any one region of that account read the type as `ok`", and the row is
    counted in that **one** slot (`item_count`; counting per region would multiply one item
    by the region count and break the ledger equation). If one region is denied and another
    succeeds, the node is judged and the denied slot stays `denied`, which is correct. All
    failed = `None`, not judged (invariant 4; coverage reports that fact).
    Why name order: relying on scope order or response order would make the slot wobble for
    the same input (invariant 2).
    Single-call global services with a null `coverage.region` (CloudFront) are not handled
    here: `_describe_by_type` skips those rows, so the seat becomes `None` (CloudFront has
    "no state" for now).
    """
    regions = sorted(
        region
        for (account, region, kind), (status, _reason) in describe.items()
        if account == account_id and kind == resource_type and status == "ok"
    )
    return (account_id, regions[0]) if regions else None


# For tier 2 only edges this sentence becomes the row `why` (`_metric_only_edge`), the title
# text of the "reason" field in the line info panel (#150), hence the polite form.
_MISSING_RESULT = (
    "2층 응답에 이 대상의 결과가 없습니다 — 쿼리 id 대응이 깨졌습니다(개발)"
)


def _metric_answer(
    layer: MetricLayer, target_id: str, cell: tuple[str, str, str]
) -> tuple[Verdict | None, Reason | None, bool]:
    """Return (verdict input, reason, **is it a development defect**).

    All three `None`/False = "this target has no metric". Tier 2 says "cannot verify" for
    four reasons, and they must look different on screen:
    - **a type or shape with no metric** -> `(None, None, False)`. Not being in `planned`
      is the evidence. Looking only at `readings`, this case and the last one are **the
      same empty dict**.
    - **dimensions could not be built** -> development defect. A value that should be in
      the tier 1 response is missing.
    - **that slot was blocked or throttled** -> API reason. Fixing permissions makes it show.
    - **asked, but missing from the response** -> development defect. Leaving it quietly
      as "no metric" would make it vanish.
    """
    unbuildable = layer.unbuildable.get(target_id)
    if unbuildable is not None:
        return None, Reason(code="api_error", api=METRIC_API, message=unbuildable), True
    if target_id not in layer.planned:
        return None, None, False
    failed = layer.failures.get(cell)
    if failed is not None:
        return None, failed[1], False
    verdict = layer.verdict(target_id)
    if verdict is None:
        return (
            None,
            Reason(code="api_error", api=METRIC_API, message=_MISSING_RESULT),
            True,
        )
    if target_id in layer.incomplete:
        # The verdict stands but the evidence arrived short. Since a target can have several
        # metrics, one missing series still leaves a verdict from the rest, so the
        # `verdict is None` check above does not catch this. Return the reason with the verdict
        # and keep using it: the applied verdict is not wrong (invariant 4), the evidence is thin.
        return (
            verdict,
            Reason(code="api_error", api=METRIC_API, message=_MISSING_RESULT),
            True,
        )
    return verdict, None, False


def _report_reading(
    layer: MetricLayer, target_id: str, verdict: Verdict
) -> Reading | None:
    """The result of **the metric** that `evidence.metric` names, or `None`.

    If the metric name and the number disagree, people cannot reproduce it. When drops said
    `down`, the number must be the point count **of the drops**; writing 0 reads as "there
    were no drops either".
    """
    metric = verdict.report_metric
    if metric is None:
        return None
    return layer.readings_for(target_id).get(metric)


def _report_points(reading: Reading | None) -> int | None:
    """`evidence.datapoints`: a number only **when that named metric was actually measured**.

    Writing 0 is the claim "measured, and it was 0" (ADR 0009 item 4). The old version wrote
    `0` even when that metric had no result or an empty array, and when **another series**
    of the same target returned points, `verdict.measured` was true so the `null` path above
    did not catch it either. On screen that slot read as settled grey = "no flow in this
    segment", while what really happened was **not one point of that metric arrived**:
    "there was no traffic" and "we did not observe" squashed into one color.
    """
    if reading is None or not reading.measured:
        return None
    return reading.nonzero


def _quiet_why(reading: Reading | None) -> str | None:
    """One line that tells a person **what to do next** when throughput was not measured (ADR 0009 D3).

    The same "cannot verify" splits into two actions:
    - A metric that does not publish zero values (most of them) -> **nothing for the
      customer to turn on and nothing for us to fix.** There may simply have been no
      traffic, and AWS does not distinguish that from an observation failure.
    - A metric that also publishes zeros (`always`) -> **suspect our side.** A wrong
      dimension combination returns an empty array rather than an error (O7-1 pitfall 1),
      so this silence is a report.
    """
    if reading is None:
        return None
    if reading.silence_is_expected:
        return (
            f"{reading.metric}: 값이 0 이면 발행되지 않는 지표입니다 — "
            f"창 {WINDOW_SECONDS}초 안에 데이터포인트가 없었고, "
            "「흐름이 없었다」와 「관측하지 못했다」를 구별할 수 없습니다"
        )
    return (
        f"{reading.metric}: 값 0 도 발행하는 지표인데 창 {WINDOW_SECONDS}초 안에 "
        "데이터포인트가 없었습니다 — 차원 조합 또는 발행 시작을 확인해야 합니다"
    )


def _with_verdict(
    obs: Observation, layer: MetricLayer, verdict: Verdict
) -> Observation:
    """Write the tier 2 verdict to the row: ADR 0008 D1 grades A, B, D and "measured, zero" split here.

    "Zero throughput in the window" is not `down` (D1, D3). No traffic is not an outage, so it
    is `up` + `datapoints: 0`, and that remains a different fact from `null` (not measured).
    Drops > 0 alone are not `down` either: `Verdict.blocked` also requires zero throughput
    (D3). A window where throughput and drops are both positive is "flowing while dropping
    some".
    Zero throughput + drops > 0 is still not enough (corrected 2026-09-26): those drops must be
    declared a **blocking signal** in the D3 table (`MetricRef.blocking`). A newly created NAT
    has zero traffic yet drops packets in its first 3 minutes, so without this condition **a
    healthy new NAT turns red** (measured in the lab).

    The drop count goes onto **all four paths** (2026-09-26), because it is **a fact
    independent of the grade**: `live` (flowing, dropping some), `down` (blocked) and "no
    flow" (zero throughput but drops happened) all need the screen to be able to say "drops
    N", and leaving one path out makes the badge **silently disappear** on rows of that
    grade. On the first path (nothing measured) drops are `None` by definition, but the same
    argument is passed anyway: different rules per path would force reading the code later to
    learn which path left it empty.
    """
    metric = verdict.report_metric
    window = layer.window_seconds
    observed_on = layer.observed_on.get(obs.target_id)
    reading = _report_reading(layer, obs.target_id, verdict)
    points = _report_points(reading)
    drops = verdict.drops
    if not verdict.measured:
        # An empty array is not `partial`. A quiet metric and an unread metric are different
        # facts; writing the former as "incomplete evidence" makes the screen lie "fix
        # permissions and it will show" (canvas H1, grey versus `?`). Only the name is kept and
        # `datapoints` is `null` (= not measured).
        return obs.with_metric(
            metric=metric, window_seconds=window, why=_quiet_why(reading), drops=drops
        )
    if verdict.flowing:
        return obs.with_metric(
            status="live",
            # Note: switch `api` to layer 2. The evidence for saying `live` is the metric,
            # and the schema requires `metric` and `datapoints >= 1` for `live`
            # (`observation.schema.json:176-187`).
            api=METRIC_API,
            metric=metric,
            datapoints=points,
            window_seconds=window,
            observed_on=observed_on,
            # Only on `live`. The history reads "the minute it stopped" from `last_flow_at` of
            # the previous document and "the minute it started" from `first_flow_at` of this one
            # (`_occurred_at` in `history.py`). The times also belong to **the metric** named in
            # `metric`; if name and time disagree, people cannot reproduce it in the console
            # (same reason as `_report_reading`).
            first_flow_at=reading.first_nonzero_at if reading else None,
            last_flow_at=reading.last_nonzero_at if reading else None,
            drops=drops,
        )
    if verdict.blocked:
        return obs.with_metric(
            status="down",
            api=METRIC_API,
            metric=metric,
            datapoints=points,
            window_seconds=window,
            why=verdict.block_reason,
            error_count=1,
            observed_on=observed_on,
            drops=drops,
        )
    if verdict.arrival_unproven:
        # Traffic arrived but it is unknown whether it crossed (ADR 0008 correction 1-2).
        # Falling to "no flow" below would assert the arrived traffic never existed; promoting
        # it to flowing would draw a blackhole green. No number is written (`datapoints: null`
        # = no number usable for a verdict) and the reason is left in plain words.
        return obs.with_metric(
            metric=metric,
            window_seconds=window,
            why=verdict.arrival_why,
            observed_on=observed_on,
            drops=drops,
        )
    # Zero throughput = "no flow in this window" (grey), but only said **when that metric was
    # actually measured**. If not measured, the number is `null` and the reason says why
    # (ADR 0009 D3).
    return obs.with_metric(
        metric=metric,
        datapoints=points,
        window_seconds=window,
        why=_quiet_why(reading) if points is None else None,
        observed_on=observed_on,
        drops=drops,
    )


def _apply_metric(
    obs: Observation, cell: tuple[str, str, str], layer: MetricLayer
) -> Observation:
    """Apply metric query results and traffic verdicts to an up
    observation.

    Tier 2 is applied **only on `up`**. `down` was settled by tier 1 (a blackhole route and
    the like) and there is no word for a metric on top of it: drawing "flowing but broken"
    would need a fifth word, which ADR 0008 D1 forbids. Metrics are not applied to `none`
    (no means to observe) for the same reason.

    Tier 2 **can** produce `down` (ADR 0008 D3): tier 1 `up` + zero throughput + a blocking
    signal. The old version let tier 2 produce only `live`, so even when the metric said
    "blocked" the screen showed healthy.
    """
    if not layer.enabled or obs.status != "up":
        return obs
    verdict, reason, _defect = _metric_answer(layer, obs.target_id, cell)
    if verdict is None:
        return obs if reason is None else obs.with_metric(reason=reason)
    row = _with_verdict(obs, layer, verdict)
    # When a series was missing from the response, keep the reason **with** the verdict (see
    # the incomplete note in `_metric_answer`).
    return row if reason is None else row.with_metric(reason=reason)


def _metric_only_edge(
    edge_id: str, cell: tuple[str, str, str], layer: MetricLayer
) -> Observation | None:
    """A `METRIC_ONLY_EDGES` row, made **only when tier 2 answered for that segment** (ADR 0008 D8-1).

    Not measured = **no row** (grade E of D1). Making `up` here would be a claim with zero
    evidence, the shape of the end-to-end inference this ADR dropped; the screen must call
    that segment "path only confirmed".
    The exception is the two **development defects** (dimension failure, missing response).
    Coverage is `ok` then, so nothing else would surface them, and a `none` + reason row is
    made (same shape as `_no_rule`).
    """
    if not layer.enabled:
        return None
    verdict, reason, defect = _metric_answer(layer, edge_id, cell)
    if verdict is None:
        if not defect or reason is None:
            return None
        return Observation(
            edge_id, "edge", "none", reason.message, None, None, (reason,)
        )
    if not verdict.measured:
        return None
    # Note: the seed's `evidence.api` is **layer 2**. This row has no layer-1 evidence, and the
    # schema requires `api` in `evidence` (`observation.schema.json:208-213`). Writing a layer-1
    # API would falsely claim "the segment was measured with Describe".
    row = _with_verdict(
        Observation(edge_id, "edge", "up", None, _evidence(METRIC_API), 0),
        layer,
        verdict,
    )
    return row if reason is None else row.with_metric(reason=reason)


def _tables_in_use(topology: dict[str, Any]) -> dict[str, str]:
    """Subnet -> the route table that subnet **actually uses**.

    Read from the structure document (ADR 0008 "D4b revision" 5-2).

    Exactly one explicit association (route table -> subnet) wins; with none, the main table
    of the same VPC (main associations make no line, `route_table.py:116`). NACL associations
    are the same `association` kind, so only those with a route table source count. When
    unknown (two explicit associations, two mains) the subnet is left out and gets no proof:
    a line without evidence is better than turning this line green from the records of a
    neighboring subnet.
    """
    nodes = {n["id"]: n for n in topology["nodes"]}
    explicit: dict[str, set[str]] = {}
    for edge in topology["edges"]:
        if (
            edge["type"] == "association"
            and nodes.get(edge["source"], {}).get("type") == "route_table"
            and nodes.get(edge["target"], {}).get("type") == "subnet"
        ):
            explicit.setdefault(edge["target"], set()).add(edge["source"])
    mains: dict[str, list[str]] = {}
    for node in nodes.values():
        if (
            node["type"] == "route_table"
            and (node.get("attributes") or {}).get("main") is True
        ):
            mains.setdefault(node.get("parent_id") or "", []).append(node["id"])
    tables: dict[str, str] = {}
    for node in nodes.values():
        if node["type"] != "subnet":
            continue
        candidates = explicit.get(node["id"])
        if candidates is None:
            candidates = set(mains.get(node.get("parent_id") or "", ()))
        if len(candidates) == 1:
            tables[node["id"]] = next(iter(candidates))
    return tables


def _flow_live(row: Observation, backing: list[Proof], window: int) -> Observation:
    """IGW card or peering line: a deduction (grade B) gathered from subnet (or VPC) proofs.

    Count = sum of pairs; seen on = the smallest id.
    """
    first = min(backing, key=lambda p: (p.observed_on, p.api))
    return row.with_metric(
        status="live",
        api=first.api,
        metric=FLOW_LOG_METRIC,
        datapoints=sum(p.pairs for p in backing),
        window_seconds=window,
        observed_on=first.observed_on,
    )


def _flow_log_rows(
    observations: list[Observation],
    reading: FlowLogReading,
    resources: tuple[LogResult, ...],
    topology: dict[str, Any],
    readable: Any,
) -> tuple[list[Observation], list[str]]:
    """Attach the flow log reading to rows (ADR 0008 "D4b revision" 5-2).

    Returns the new row list + what was dropped because the structure does not have it.
    Flow logs only make `live` (item 2). They are applied only to rows whose tier 1 is `up`;
    `down`, `none` and missing rows are left alone. The one exception is the `up` subnet
    item ("not flowing", D4c item 4): the row status stays and only `by_subnet` records it.
    The reader attributed proofs against the **state snapshot**; here they are filtered
    again against the **structure document** (the one the observation is tied to). If the
    two disagree the proof is discarded and recorded as dropped (never swallowed quietly).
    """
    window = reading.window_seconds
    by_id = {obs.target_id: obs for obs in observations}
    edges = {e["id"]: e for e in topology["edges"]}
    nodes = {n["id"]: n for n in topology["nodes"]}
    tables = _tables_in_use(topology)
    dropped: list[str] = []

    # 1. Route row `by_subnet`, per subnet only. Writing to the row status would turn every
    # subnet line of the same table green (D4c item 4).
    written: dict[str, list[Proof]] = {}
    vpc_proofs: list[Proof] = []
    for proof in reading.proofs:
        if proof.route_id is None:
            vpc_proofs.append(proof)
            continue
        edge = edges.get(proof.route_id)
        if edge is None or edge["target"] != proof.target_id:
            dropped.append(proof.route_id)
            continue
        row = by_id.get(proof.route_id)
        if (
            row is None
            or row.status != "up"
            or not proof.target_id.startswith(FLOW_LOG_TARGETS)
        ):
            continue
        if tables.get(proof.observed_on) != edge["source"]:
            dropped.append(f"{proof.route_id}#{proof.observed_on}")
            continue
        written.setdefault(proof.route_id, []).append(proof)
    backing: dict[str, list[Proof]] = {}
    for route_id in sorted(written):
        proofs = sorted(written[route_id], key=lambda p: p.observed_on)
        peering = proofs[0].target_id.startswith("vpc_peering_connection/")
        items = []
        for proof in proofs:
            evidence: dict[str, Any] = {
                "api": proof.api,
                "metric": FLOW_LOG_METRIC,
                "datapoints": proof.pairs,
                "window_seconds": window,
            }
            if peering:
                # B: path numbers 4 and 5 only say "peering". Which `pcx-` it is was already
                # settled by longest match.
                evidence["observed_on"] = proof.observed_on
            items.append(
                {"subnet_id": proof.observed_on, "status": "live", "evidence": evidence}
            )
            backing.setdefault(proof.target_id, []).append(proof)
        by_id[route_id] = replace(by_id[route_id], by_subnet=tuple(items))

    # 1-2. "Not flowing" (D4c item 4). Not added when the same subnet already has a `live`
    # item (condition 4 prevents it, but it is guarded twice). It does not back IGW cards or
    # peering lines: silence of one subnet is not silence of that target.
    quiet: dict[str, list[Proof]] = {}
    for proof in reading.silences:
        edge = edges.get(proof.route_id or "")
        row = by_id.get(proof.route_id or "")
        if (
            edge is None
            or edge["target"] != proof.target_id
            or row is None
            or row.status != "up"
            or not proof.target_id.startswith(FLOW_LOG_TARGETS)
            or tables.get(proof.observed_on) != edge["source"]
            or any(i["subnet_id"] == proof.observed_on for i in row.by_subnet)
        ):
            continue
        quiet.setdefault(str(proof.route_id), []).append(proof)
    for route_id in sorted(quiet):
        peering = quiet[route_id][0].target_id.startswith("vpc_peering_connection/")
        added = []
        for proof in quiet[route_id]:
            evidence = {
                "api": proof.api,
                "metric": FLOW_LOG_METRIC,
                "datapoints": 0,
                "window_seconds": window,
            }
            if peering:
                evidence["observed_on"] = proof.observed_on
            added.append(
                {"subnet_id": proof.observed_on, "status": "up", "evidence": evidence}
            )
        row = by_id[route_id]
        by_id[route_id] = replace(
            row,
            by_subnet=tuple(
                sorted((*row.by_subnet, *added), key=lambda i: i["subnet_id"])
            ),
        )

    # 2. IGW card: only from subnet items actually written (schema cross-check 5).
    for target_id in sorted(backing):
        row = by_id.get(target_id)
        if (
            target_id.startswith("internet_gateway/")
            and row is not None
            and row.status == "up"
        ):
            by_id[target_id] = _flow_live(row, backing[target_id], window)

    # 3. Peering line: proofs from VPC logs without a subnet field back it only when all three
    # conditions hold (5-2).
    sides: dict[str, set[str]] = {}
    for edge in topology["edges"]:
        if edge["type"] == "peering":
            sides.setdefault(edge["source"], set()).add(edge["target"])
    unattributable = {
        r.attached_to
        for r in resources
        if r.kind == VPC_FLOW_LOG
        and r.used
        and r.why_code == "subnet_unattributable"
        and r.attached_to is not None
    }
    for proof in vpc_proofs:
        pcx, vpc = proof.target_id, proof.observed_on
        if (
            not pcx.startswith("vpc_peering_connection/")
            or vpc not in sides.get(pcx, set())
            or vpc not in unattributable
        ):
            dropped.append(f"{pcx}#{vpc}")
            continue
        subnets = [
            n["id"]
            for n in nodes.values()
            if n["type"] == "subnet" and n.get("parent_id") == vpc
        ]
        if not subnets or any(s not in tables for s in subnets):
            dropped.append(f"{pcx}#{vpc}")
            continue
        route_ids = sorted({f"route|{tables[s]}|{pcx}" for s in subnets})
        if any(r not in edges for r in route_ids):
            dropped.append(f"{pcx}#{vpc}")
            continue
        if all(by_id.get(r) is not None and by_id[r].status == "up" for r in route_ids):
            backing.setdefault(pcx, []).append(proof)
    for edge in sorted(topology["edges"], key=lambda e: e["id"]):
        if edge["type"] not in FLOW_LOG_ONLY_EDGES:
            continue
        proofs = backing.get(edge["source"])
        pcx_row = by_id.get(edge["source"])
        if (
            not proofs
            or pcx_row is None
            or pcx_row.status != "up"
            or not readable(edge["id"])
        ):
            continue
        # The seed `api` is the flow log call: this row has no tier 1 evidence (the peering
        # node carries it).
        seed = Observation(edge["id"], "edge", "up", None, {}, 0)
        by_id[edge["id"]] = _flow_live(seed, proofs, window)

    # 4. TGW attachment lines (D4c item 3): the `attachment` line of a crossed attachment. To
    # a TGW = grade A; to a VPC and others = grade B (seen on = the attachment). Only rows
    # whose tier 1 and tier 2 are `up`; round trips win over `arrival_unproven` and zero
    # datapoints too. Evidence is written **fresh** (mixed with metric evidence, a metric name
    # would sit next to "flow log N").
    crossed: dict[str, list[Any]] = {}
    for crossing in reading.crossings:
        for attachment in crossing.attachments:
            slot = crossed.setdefault(attachment, [0, crossing.api])
            slot[0] += crossing.pairs
            slot[1] = min(slot[1], crossing.api)
    for edge in sorted(topology["edges"], key=lambda e: e["id"]):
        if edge["type"] != "attachment" or edge["source"] not in crossed:
            continue
        row = by_id.get(edge["id"])
        if row is None or row.status != "up":
            continue
        pairs, api = crossed[edge["source"]]
        evidence = {
            "api": api,
            "metric": FLOW_LOG_METRIC,
            "datapoints": pairs,
            "window_seconds": window,
        }
        if not edge["target"].startswith("transit_gateway/"):
            evidence["observed_on"] = edge["source"]
        by_id[edge["id"]] = replace(row, status="live", why=None, evidence=evidence)

    return list(by_id.values()), dropped


def _merge_flow_log_sources(
    rows: list[dict[str, Any]], resources: tuple[LogResult, ...]
) -> list[dict[str, Any]]:
    """Attach log lines to source rows (ADR 0008 "D4b revision" 5-2, schema `sources[].resources`)."""
    by_kind: dict[str, list[LogResult]] = {}
    for result in resources:
        by_kind.setdefault(result.kind, []).append(result)
    unknown = set(by_kind) - {VPC_FLOW_LOG, TGW_FLOW_LOG}
    if unknown:
        raise ValueError(f"흐름 로그 줄의 종류를 모른다: {sorted(unknown)}")
    out = []
    for row in rows:
        listed = by_kind.pop(row["kind"], None)
        if listed is None:
            out.append(row)
            continue
        if row["state"] != "on":
            raise ValueError(
                f"{row['kind']}: 로그 줄이 있는데 출처가 켜짐이 아니다({row['state']}) — 탐지와 판독이 갈라졌다"
            )
        merged = dict(row)
        # The reader already returns them in id order, but that order is not relied on: if
        # the handed-over order became bytes, invariant 2 would become the job of the caller.
        merged["resources"] = [r.to_dict() for r in sorted(listed, key=lambda r: r.id)]
        merged["used"] = any(r.used for r in listed)
        if merged["used"]:
            merged.pop("why", None)
        else:
            whys = {entry["why"] for entry in merged["resources"]}
            merged["why"] = whys.pop() if len(whys) == 1 else FLOW_LOG_NONE_READ
        out.append(merged)
    if by_kind:
        raise ValueError(
            f"로그 줄이 있는데 출처 행이 없다: {sorted(by_kind)} — 탐지와 판독이 갈라졌다"
        )
    return out


def check_utilization(
    utilization: list[dict[str, Any]] | None,
    utilization_plan: dict[str, Any] | None,
    topology: dict[str, Any],
) -> None:
    """Check the usage share before it goes into the document; raise `ValueError`
    on a mismatch. `build_observation` and the CLI's usage stage boundary (plan
    §6.3) use the same function.

    Note: why the boundary calls it first: if a defect caught here blew up inside
    `build_observation`, **even the monitoring** of that cycle would not be
    published (violates decision 3, ADR 0011 D12). The boundary catches it and
    turns it into "usage could not be calculated".
    """
    known_nodes = {n["id"] for n in topology["nodes"]}
    # Utilization is independent of layer 2 (schema 1.5.0, ADR 0011 D7 revised
    # 2026-10-06): it reads its own metrics and quotas, so it is attached even with
    # layer 2 off.
    if utilization is not None and any(
        i["target_id"] not in known_nodes for i in utilization
    ):
        # Utilization is planned from the topology (`utilization.plan_*`); failing here means the
        # caller passed a different topology.
        raise ValueError("사용률 대상이 구조 문서에 없다")
    # Observation 1.19.0 (ADR 0006 O14): the engine **always** writes the stage
    # (`utilization_plan`) in documents with usage on, and never in documents with usage off.
    # The schema does not require it (1.18.0 documents lack it; requiring it would be a major
    # bump), so this check and `schema/tests` keep the pair together.
    if (utilization is None) != (utilization_plan is None):
        raise ValueError("사용량 배열과 사용량 단계(utilization_plan)는 함께 싣는다")


def build_observation(
    snapshot: Snapshot,
    *,
    topology: dict[str, Any],
    observed_at: str,
    tool_version: str,
    metrics: MetricLayer | None = None,
    sources: SourceScan | None = None,
    flow_logs: FlowLogReading | None = None,
    utilization: list[dict[str, Any]] | None = None,
    utilization_plan: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Return an observation document and IDs excluded from the
    topology.

    snapshot: Collected current resource state
    topology: Topology JSON defining the resources to observe
    observed_at: Observation time
    tool_version: Tool version used for the observation
    metrics: CloudWatch metric query results
    sources: Log source configuration results
    flow_logs: Traffic evidence from flow logs
    utilization: Usage and utilization query results
    utilization_plan: Usage calculation stage; given together with utilization
        (checked by `check_utilization`)

    Include only nodes and edges present in topology. Copy the topology's
    content digest to run.topology_content_digest when present; otherwise,
    omit that field.

    `flow_logs` = the flow log reading (S5, absent by default). Without it the document has
    no flow log keys at all. Tier 2 and source detection must both be on (ADR 0008 "D4b
    revision" 5-2), otherwise `ValueError`.

    A dangling reference is "a picture with state attached to a resource that is gone", a
    quietly wrong picture (`dangling_observations` in
    `schema/tests/test_observation_schema.py`). So targets read this time that are **not**
    in the structure document are left out. That fact itself is input for
    `changes[].resource_added` and belongs to S4. The caller must tell people how many were
    dropped (do not swallow it).

    Entries come from **two** places. Those with state come from the `snapshot` just read;
    those that can only be `none` (SG, NACL, SG reference) come **from the structure
    document**. The latter are never called on AWS, so they were not read this time, and
    the structure document tells their location and existence.
    """
    known_nodes = {n["id"] for n in topology["nodes"]}
    known_edges = {e["id"] for e in topology["edges"]}
    # The LB -> target line verdict looks at the health denial reasons of that LB
    # (`_observe_lb_target`).
    nodes_by_id = {n.id: n for n in snapshot.nodes}
    describe = _describe_by_type(snapshot)
    layer = metrics if metrics is not None else MetricLayer.off()
    scan = sources if sources is not None else SourceScan.not_scanned()
    if flow_logs is not None and not layer.enabled:
        # The contract requires `metric: true` with `layers.flow_log`: "metric=false means no
        # live" must hold for flow log rows too.
        raise ValueError("흐름 로그 판독 결과는 2층(지표)이 켜져 있을 때만 붙인다")
    check_utilization(utilization, utilization_plan, topology)
    if flow_logs is not None and not scan.scanned:
        raise ValueError(
            "흐름 로그 판독 결과는 출처를 탐지했을 때만 붙인다(판독기의 입력이 탐지 결과다)"
        )

    # Location comes from the **structure document** (the canon): targets missing from the
    # snapshot (SG, NACL) must be counted too.
    place: dict[str, tuple[str, str] | None] = {}
    node_type: dict[str, str] = {}
    for raw in topology["nodes"]:
        region = raw.get("region")
        if region:
            place[raw["id"]] = (raw["account_id"], region)
        elif is_global_node_id(raw["id"]):
            place[raw["id"]] = global_home(describe, raw["account_id"], raw["type"])
        else:
            place[raw["id"]] = None  # account container, belongs to no slot
        node_type[raw["id"]] = raw["type"]
    raw_nodes = {raw["id"]: raw for raw in topology["nodes"]}
    for raw in topology["edges"]:
        # The seat of an edge = the seat of the response that produced it = usually the source.
        # Only the far-side line of a merged peering takes the seat of the destination TGW:
        # `metrics.plan()` measures it there, so failures are looked up in that slot too.
        source = raw_nodes.get(raw["source"], {})
        target = raw_nodes.get(raw["target"], {})
        far = lands_on_another_tgw(
            raw["type"],
            (source.get("attributes") or {}).get("transit_gateway_id"),
            target.get("type"),
            target.get("native_id"),
        )
        place[raw["id"]] = place.get(raw["target"] if far else raw["source"])

    # Target -> "the kind of the response that read the target". Nodes use their own type;
    # edges use `EDGE_SOURCE_RESOURCE` above (or the source node type for
    # `EDGE_RESOURCE_FROM_SOURCE`).
    resource_of: dict[str, str] = dict(node_type)
    for raw in topology["edges"]:
        if raw["type"] in EDGE_RESOURCE_FROM_SOURCE:
            source_type = node_type.get(raw["source"])
            if source_type is not None:
                resource_of[raw["id"]] = source_type
        elif raw["type"] in EDGE_SOURCE_RESOURCE:
            resource_of[raw["id"]] = EDGE_SOURCE_RESOURCE[raw["type"]]

    # "Reached that seat this time" = at least one `ok` row for that (account, region). This
    # is the condition for `none` entries (ADR 0006 O10: `none` is a judgment true regardless
    # of permissions, so it need not be checked per type, but no entries are made for **a seat
    # where nothing could be read** = schema rule 2).
    reached = {
        (account_id, region)
        for (account_id, region, _type), (status, _reason) in describe.items()
        if status == "ok"
    }

    def readable(target_id: str) -> bool:
        """Was **the kind of that target** read in that (account, region)? If not, claim no verdict.

        The contract is explicit: unless the describe of that slot is `ok`, `up`, `down` and
        `live` cannot be claimed (`docs/contract-seams.md` "seam 3" = order "unknown" before
        "broken"; checked by `claims_without_reading` in
        `schema/tests/test_observation_schema.py`).

        Per kind rather than per seat is what O10 means. The version that blocked per seat
        (morning of 2026-09-23) **dropped even the VPC and TGW attachments that were read** on
        a real account where only 4 of 12 kinds could be read, and people had to re-check what
        the screen had already confirmed. Per kind, the kinds that were read stay and only the
        unread ones go silent.

        A target whose kind is **unknown** (not in the structure document, or an edge without
        a mapping) counts as unread. Defaulting to "read" would make a new type silently claim
        state.
        """
        at = place.get(target_id)
        resource_type = resource_of.get(target_id)
        if at is None or resource_type is None:
            return False
        return describe.get((at[0], at[1], resource_type), ("", None))[0] == "ok"

    def cell_of(target_id: str) -> tuple[str, str, str]:
        """The coverage slot of that target = (account, region, kind).

        Must be **the same key** as `readable()`, `describe` and `MetricLayer.failures`. If
        they split, tier 2 failures are looked up in the wrong slot and "blocked but quiet"
        results. That is why `metrics.plan()` also takes the edge kind from the source node
        (`_resource_of_edge`).
        """
        account, region = place.get(target_id) or ("", "")
        return (account, region, resource_of.get(target_id, ""))

    observations: list[Observation] = []
    dropped: list[str] = []

    for node in snapshot.nodes:
        if node.type in NO_STATE_NODES or node.type in NO_MEANS_NODES:
            continue
        if node.id not in known_nodes:
            dropped.append(node.id)
            continue
        if not readable(node.id):
            continue
        rule = NODE_RULES.get(node.type)
        value = (node.attributes or {}).get(rule.attribute) if rule else None
        if rule is not None and value is None and node.partial:
            # The detail response was denied so there is no state value. This is "could not
            # read", not "no rule (development)" (O7 "W2 -> W3" rule 3). The reasons are moved
            # over exactly as the node already holds them.
            judged = Observation(
                node.id,
                "node",
                "none",
                "상세 응답을 읽지 못해 상태 값이 없습니다 — 사유는 이 리소스의 거부 사유와 같습니다",
                _evidence(rule.api),
                None,
                tuple(node.partial_reasons),
            )
        elif rule is not None:
            judged = _judge(rule, value, node.id, "node")
        else:
            judged = _no_rule(node.id, "node", node.type)
        if node.type == "load_balancer":
            judged = _with_targets(judged, node)
        elif node.type == "direct_connect_virtual_interface":
            judged = _with_bgp(judged, node)
        elif node.type == "vpn_connection":
            judged = _with_tunnels(judged, node)
        observations.append(_apply_metric(judged, cell_of(node.id), layer))

    for edge in snapshot.edges:
        if (
            edge.type in NO_STATE_EDGES
            or edge.type in NO_MEANS_EDGES
            or edge.type in FLOW_LOG_ONLY_EDGES
        ):
            continue
        if edge.id not in known_edges:
            dropped.append(edge.id)
            continue
        # Edges need **the same** check as nodes (when only nodes were gated, a denied seat
        # still kept `route ... up`, 2026-09-23). The one test measuring this line,
        # `test_a_denied_route_table_silences_the_edges_it_would_have_made`, only appeared after
        # a break showed zero failures; until then this gate was unmeasured, not passing. The
        # edge kind, though, is **the response that produced the edge, not its endpoints**
        # (`EDGE_SOURCE_RESOURCE` above): with NAT denied but route_table read, the path was
        # read; with route_table denied, it is unknown even if every endpoint was read.
        if not readable(edge.id):
            continue
        # Tier 2 only edges (ADR 0008 D8-1). The tier 1 rule is **not consulted**: even if the
        # owning resource `state` is in the attributes, judging by it would draw the same
        # evidence twice as the node (`METRIC_ONLY_EDGES` above).
        if edge.type in METRIC_ONLY_EDGES:
            metric_only = _metric_only_edge(edge.id, cell_of(edge.id), layer)
            if metric_only is not None:
                observations.append(metric_only)
            continue
        if edge.type == "load_balancer_target":
            observations.append(
                _observe_lb_target(
                    edge.id, edge.attributes or {}, nodes_by_id.get(edge.source)
                )
            )
            continue
        if edge.type == "route":
            observations.append(
                _observe_route(
                    edge.id, edge.attributes or {}, node_type.get(edge.source)
                )
            )
            continue
        if edge.type == "association":
            evidence = _association_evidence(node_type.get(edge.source))
            if evidence is False:
                continue  # the structure pass below yields `none`
            if evidence is None:
                observations.append(
                    _no_rule(
                        edge.id, "edge", f"association←{node_type.get(edge.source)}"
                    )
                )
                continue
        rule = EDGE_RULES.get(edge.type)
        observations.append(
            _judge(rule, (edge.attributes or {}).get(rule.attribute), edge.id, "edge")
            if rule is not None
            else _no_rule(edge.id, "edge", edge.type)
        )

    # `none` entries are built from the structure document, but **only when that (account,
    # region) was reached this time**. Schema rule 2: "make no entry for targets of an
    # (account, region) that could not be read; do not use `none`". "Never observable" and
    # "could not read this time" must not become the same `?` on screen.
    # Even with the kind axis (O10) this stays **per seat**: SG and NACL are never called, so
    # rows of that kind do not exist, and `none` is not about permissions but our judgment
    # that "AWS does not report such a thing".
    for raw in topology["nodes"]:
        why = NO_MEANS_NODES.get(raw["type"])
        at = place.get(raw["id"])
        if why is not None and at is not None and at in reached:
            observations.append(_no_means(raw["id"], "node", why))
    for raw in topology["edges"]:
        if (
            raw["type"] == "association"
            and _association_evidence(node_type.get(raw["source"])) is False
        ):
            why = NO_MEANS_NACL_ASSOCIATION
        else:
            why = NO_MEANS_EDGES.get(raw["type"])
        at = place.get(raw["id"])
        if why is not None and at is not None and at in reached:
            observations.append(_no_means(raw["id"], "edge", why))

    # Flow logs (S5, ADR 0008 "D4b revision" 5-2). When the target a log is attached to is not
    # in the structure, `attached_to` is removed, exactly as the schema says ("absent when the
    # target is not in this structure"). The log line itself stays: enabled logs are not hidden.
    flow_resources: tuple[LogResult, ...] = ()
    if flow_logs is not None:
        flow_resources = tuple(
            r
            if r.attached_to is None or r.attached_to in known_nodes
            else replace(r, attached_to=None)
            for r in flow_logs.resources
        )
        observations, flow_dropped = _flow_log_rows(
            observations, flow_logs, flow_resources, topology, readable
        )
        dropped.extend(flow_dropped)

    # `item_count` is "the number of targets judged in that (account, region, kind, layer)
    # slot". So **some entries belong to no slot**: the `none` of SG, NACL and SG reference are
    # uncalled kinds and have no describe row. Hence `sum(item_count) <= len(observations)`, and
    # the difference is the count of those `none` (`schema/tests/test_observation_schema.py`
    # measures that equation).
    #
    # Tier 2 only edges are not counted in tier 1 slots (ADR 0008 D8-1). Those rows were made
    # by metrics, not by describe; counting them would **move the tier 1 numbers** every time
    # the tier 2 toggle flips. What a person would see: one load balancer summarized as "read 3
    # in tier 1", and the same account dropping to 1 when monitoring is turned off.
    counts: dict[tuple[str, str, str], int] = {}
    for obs in observations:
        # Flow log only rows likewise: flow logs made them (`FLOW_LOG_ONLY_EDGES` above).
        if obs.target_id.split("|")[0] in METRIC_ONLY_EDGES | FLOW_LOG_ONLY_EDGES:
            continue
        at = place.get(obs.target_id)
        resource_type = resource_of.get(obs.target_id)
        if at is None or resource_type is None:
            continue
        key = (at[0], at[1], resource_type)
        if key in describe:
            counts[key] = counts.get(key, 0) + 1

    # Tier 2 `item_count` = "the number of targets in that slot **for which a metric
    # answered**". Targets that came back as an empty array are not counted; counting them
    # would give "read" and "quiet" the same number (the O7-1 pitfall 1+3 family).
    #
    # Count **per target** (`layer.answered()`). Since a target can have several metrics (ADR
    # 0008 D2), `readings` is keyed by (target, metric); counting that directly would make one
    # NAT count as 3, a "query count" rather than a "target count", and no longer comparable
    # with the tier 1 `item_count`.
    # Targets that could not get a row (dropped for missing from structure) are not counted
    # either: counting evidence for a picture that does not exist splits the two documents.
    emitted = {obs.target_id for obs in observations}
    metric_counts: dict[tuple[str, str, str], int] = {}
    for target_id in sorted(layer.answered() & emitted):
        at = place.get(target_id)
        resource_type = resource_of.get(target_id)
        if at is None or resource_type is None:
            continue
        key = (at[0], at[1], resource_type)
        metric_counts[key] = metric_counts.get(key, 0) + 1

    coverage: list[dict[str, Any]] = []
    for (account_id, region, resource_type), (status, reason) in describe.items():
        metric_status, metric_reason = layer.cell(account_id, region, resource_type)
        if (
            layer.enabled
            and status != "ok"
            and (reason or {}).get("api") == DEADLINE_API
        ):
            # Note: a cell the time safety net cut at layer 1 (ADR 0011 D12, observation 1.19.0).
            # Layer 2 was not done either, because **time ran out**. Writing `skipped` (layer 1
            # was blocked so it was not called) would read as "not enabled / could not call";
            # copying the deadline reason is the truth (it does not claim a denial from an API
            # that was never called).
            metric_status, metric_reason = "error", dict(reason)
        elif layer.enabled and status != "ok":
            # Note: when layer 1 is blocked we do not know the target ids, so **layer 2 was not
            # called**. Writing `ok` here would falsely say "read, and found nothing"; copying the
            # describe failure reason would claim a denial from an API we never called. What was
            # not done is recorded as not done.
            metric_status, metric_reason = "skipped", None
        elif layer.enabled and resource_type in METRIC_PENDING_TYPES:
            # Types whose probe is not built yet (`metrics.METRIC_PENDING_TYPES`) were not
            # called. `ok` + 0 would be the lie "measured and quiet".
            metric_status, metric_reason = "skipped", None
        coverage.append(
            {
                "account_id": account_id,
                "region": region,
                "resource_type": resource_type,
                "layer": "describe",
                "status": status,
                "reason": reason,
                # A 0 in an unread slot and a 0 for "read, no targets" are different facts.
                "item_count": counts.get((account_id, region, resource_type), 0)
                if status == "ok"
                else None,
            }
        )
        coverage.append(
            {
                "account_id": account_id,
                "region": region,
                "resource_type": resource_type,
                "layer": "metric",
                # Tier 2 is off by default (ADR 0006 D4): "not enabled", not "blocked".
                # Tier 2 also yields a row per kind: when on, it splits **by kind**, NAT metrics
                # working while TGW has none (then "dies per layer" means every row gets the
                # same value).
                "status": metric_status,
                "reason": metric_reason,
                # Kinds **without** metrics are also `ok` + 0 (fixtures are the canon).
                # "Unsupported" is a region-axis word, and "this kind has no metric" is our
                # judgment; writing it as a failure would send people to fix permissions.
                "item_count": metric_counts.get((account_id, region, resource_type), 0)
                if metric_status == "ok"
                else None,
            }
        )

    document = {
        "schema_version": SCHEMA_VERSION,
        "run": {
            "observed_at": observed_at,
            "tool_version": tool_version,
            # This value ties the observation to the structure; it is why the scopes of the two
            # documents cannot split.
            "topology_collected_at": topology["run"]["collected_at"],
            # The **content digest** takes precedence for pairing (`serialize.content_digest`).
            # Old structure documents lack it, so the key is dropped entirely; the screen then
            # pairs by the time above (never reading "unknown" as "same").
            **(
                {"topology_content_digest": topology["run"]["content_digest"]}
                if topology["run"].get("content_digest")
                else {}
            ),
        },
        "scope": {
            "account_ids": list(topology["scope"]["account_ids"]),
            "regions": list(topology["scope"]["regions"]),
            # This is the "request": the kinds observation **called** (the scope of the
            # snapshot collected with `OBSERVED_RESOURCE_TYPES`). Coverage is the "result", so
            # without the request "that kind failed" and "that kind was not called" could not
            # be told apart (ADR 0006 O10).
            "resource_types": sorted(snapshot.scope.resource_types),
        },
        # `flow_log` has a key only when on; off is expressed by absence alone (schema
        # `layers.flow_log`).
        "layers": {
            "describe": True,
            "metric": layer.enabled,
            **({"flow_log": True} if flow_logs is not None else {}),
            **({"utilization": True} if utilization is not None else {}),
        },
        # A **different axis** from `layers` (ADR 0009 D2): `layers` is whether **we** turned
        # the tier on, `sources` is whether **the customer** turned the source on. An empty
        # array is not "all off" but "not detected", and then the screen has no right to show a
        # pill (no basis to say it is off).
        "sources": (
            _merge_flow_log_sources(scan.to_list(), flow_resources)
            if flow_logs is not None
            else scan.to_list()
        ),
        # Sorting happens here only (invariant 2).
        "observations": [
            o.to_dict() for o in sorted(observations, key=lambda o: o.target_id)
        ],
        "coverage": sorted(
            coverage,
            key=lambda r: (
                r["account_id"],
                r["region"],
                r["resource_type"],
                r["layer"],
            ),
        ),
        "history": {
            # With no history, the baseline is this observation. This changes once S4 receives
            # the previous document.
            "baseline_at": observed_at,
            "resolution_seconds": DEFAULT_RESOLUTION_SECONDS,
            "retention_seconds": DEFAULT_RETENTION_SECONDS,
            "truncated": False,
            "flap_collapse_threshold": DEFAULT_FLAP_COLLAPSE_THRESHOLD,
            "max_changes": DEFAULT_MAX_CHANGES,
        },
        # Belongs to S4. An empty array does not mean "no changes": the baseline is this
        # observation, so there is nothing to compare against at all (same family as D3 item 2,
        # "an empty array means unknown").
        "changes": [],
        # Key only when on (paired with `layers.utilization`). Sorting is done by
        # `utilization.compute_utilization`.
        **({"utilization": utilization} if utilization is not None else {}),
        # 1.19.0: this cycle's usage stage, cycles per full round, budget (seconds). Deterministic
        # (from installed values, no clock).
        **(
            {"utilization_plan": utilization_plan}
            if utilization_plan is not None
            else {}
        ),
    }
    return document, sorted(dropped)
