"""Collect ALB, NLB, and GWLB configuration, listeners, and targets.

Use target registrations for topology and target health for
observations.
Keep load balancers when additional queries fail and record reasons in
partial_reasons.

This file is the reference implementation of a collector. It shows what one
file owns: the list call (SPEC), follow-up calls (enrich) and draft building
(build). collect.py does not know this file by name; it only sees the
registry in services/__init__.py.

The file is named after the collected kind (load_balancer), not elb.py,
for the reason given in the services/__init__.py docstring: EC2 alone
produces 11 kinds, so files cannot be split by AWS service. The boto3
service name (elbv2) and IAM prefix (elasticloadbalancing) live in SPEC.

ELB was chosen as the reference because it is the only first-wave kind
that does not finish with one list call. Listeners and target groups are
separate APIs (DescribeListeners, DescribeTargetGroups), so this file shows
follow-up failure handling (invariant 4) and determinism (invariant 2)
together.

Health is not stored in the structure, but the registered target count is
(user decision 2026-10-16, ADR 0006 W3 revision). DescribeTargetHealth is a
structure follow-up call made once per target group, and the structure only
stores the count of its response (length of TargetHealthDescriptions = the
number of registered targets): registered_target_count (LB total) and
target_group_registered_target_counts (same order as target_groups, null
for a group that could not be read). Registering or deregistering targets
is a configuration change, so the structure fingerprint should change (an
open page follows with "open latest view"). healthy/unhealthy changes all
the time; storing it in topology.json would make every collection a
structure change (invariant 2, same reason as the AvailableIpAddressCount
comment in collect.py). So the state counts (target_count,
healthy_target_count, unhealthy_target_count) are only emitted on the state
side (state_attributes, only with collect(with_state=True)). The same
response is not requested twice: the state side counts the response the
structure follow-up already stored (_TargetHealth).
If any group could not be read, neither the LB total
(registered_target_count) nor the state counts are emitted: a partial count
is a wrong count. That LB gets partial plus a reason and the node stays
(invariant 4).

The ALB web ACL is one attribute here. Since schema 2.12.0 (ADR 0014) the
web ACL is its own card, and pass 3 uses this attribute to draw the web ACL
to ALB line (relations.waf_protections; ListResourcesForWebACL is not called
for ALBs). Earlier the canvas canon made WAF one line inside the card
(canvas-principles section 8.1 (d) attribute line, section 8.2: it has no
location of its own, it is a setting attached to an ALB or a CloudFront
distribution). On the CloudFront side the list response already carries
WebACLId, so no extra call is needed (services/cloudfront.py), but an ALB
needs one wafv2:GetWebACLForResource call per LB. Because that is another
service (wafv2), it comes in through Service.peer_enrich (join_web_acl), the
same door as RDS to EC2 ENI.

Only ALBs are queried. NLB and GWLB cannot have a web ACL, so querying all
of them would pile up useless denials per LB that show as partial (inventing
a defect that does not exist). The branch is Type == "application".

Edges to targets (load_balancer_target) are built in pass 3 (user decision
2026-10-20, ADR 0007 decision 6 revised, ADR 0002 section 8). From the same
DescribeTargetHealth response this file only records target identity
(Target.Id, Port, AvailabilityZone) and the group TargetType in the private
draft field NodeDraft.lb_targets. Target nodes (EC2, ECS, RDS, other LBs)
are other collected kinds, and the owner (ENI) of a private IP may live in a
different (account, region), so it cannot be settled while one pair is
being processed (nettopo/lb_targets.py). Registration changes are
configuration changes, so the structure fingerprint should change. Health
still lives only on the state side.
"""

from __future__ import annotations

from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from ..model import Node, Reason, node_id
from .base import (
    Ctx,
    EdgeDraft,
    Fetched,
    NodeDraft,
    Service,
    TARGET_HEALTH_DETAIL,
    Spec,
    TargetGroupRef,
    TargetRef,
    alive,
    classify,
    draft,
    health_detail,
    pages,
)
from .base import sorted_strs as _sorted

# The boto3 service name is elbv2 and the IAM action prefix is
# elasticloadbalancing; they differ.
SPEC = Spec(
    "elbv2",
    "describe_load_balancers",
    "LoadBalancers",
    "elasticloadbalancing:DescribeLoadBalancers",
)

# Two follow-up calls as (response key, method, IAM action). Keep in step with
# docs/required-permissions.md.
_FOLLOWUPS: tuple[tuple[str, str, str], ...] = (
    ("Listeners", "describe_listeners", "elasticloadbalancing:DescribeListeners"),
    (
        "TargetGroups",
        "describe_target_groups",
        "elasticloadbalancing:DescribeTargetGroups",
    ),
)


# The ALB web ACL comes from another service (wafv2). There is no paginator,
# so it is called directly (can_paginate("get_web_acl_for_resource") is False,
# measured 2026-10-02).
_WEB_ACL_API = "wafv2:GetWebACLForResource"
# Never called, but the permission is required. When a web ACL is attached,
# GetWebACLForResource also authorizes wafv2:GetWebACL on that ACL. Without it
# only ALBs with WAF attached are denied while the others succeed (measured
# 2026-10-04: 6 ALBs without WAF succeeded, 1 ALB with WAF got "not authorized
# to perform: wafv2:GetWebACL"). On screen every protected ALB would show as
# not checked. The stack template check matches permissions by this string.
_WEB_ACL_DEPENDENT_API = "wafv2:GetWebACL"
# ALB only (see the module docstring). GWLB (gateway) and NLB (network) are
# not queried.
_WEB_ACL_TYPES = frozenset({"application"})


def _web_acl(client: Any, arn: str) -> tuple[str | None, Reason | None]:
    """Return (web ACL ARN or None, failure reason or None).

    Three cases are kept apart: (a) attached, giving the ARN; (b) not
    attached, the response has no or an empty WebACL key, giving
    (None, None); (c) could not read, giving a reason. Folding (b) and (c)
    into one value would make "not protected" and "not checked" look the
    same (invariant 4).
    """
    try:
        got = client.get_web_acl_for_resource(ResourceArn=arn)
    except (ClientError, BotoCoreError) as exc:
        return None, classify(exc, _WEB_ACL_API)[1]
    acl = got.get("WebACL") or {}
    return (acl.get("ARN") or None), None


# Two columns of the console Listeners and rules table (user decision
# 2026-10-24), one follow-up call per listener. A denial becomes a reason on
# that LB (invariant 4) and the column stays empty: writing "0 rules" or
# "no certificate" would be false.
RULES_API = "elasticloadbalancing:DescribeRules"
LISTENER_CERTS_API = "elasticloadbalancing:DescribeListenerCertificates"
_RULE_COUNTS = "_RuleCounts"
_LISTENER_CERTS = "_ListenerCerts"
# Rules exist only on ALB listeners (NLB and GWLB listeners have only one
# default action). Certificates exist only on listeners that terminate TLS.
_RULE_TYPES = frozenset({"application"})
_CERT_PROTOCOLS = frozenset({"HTTPS", "TLS"})


def _listener_extras(
    client: Any, lb_type: str, listeners: list[dict[str, Any]]
) -> tuple[dict[str, int], dict[str, list[str]], list[Reason]]:
    """Return (listener ARN to rule count, listener ARN to certificate ARNs
    with the default first, reasons). One denied listener does not stop the
    others from being counted."""
    counts: dict[str, int] = {}
    certs: dict[str, list[str]] = {}
    failed: list[Reason] = []
    for listener in listeners:
        arn = listener.get("ListenerArn")
        if not arn:
            continue
        if lb_type in _RULE_TYPES:
            try:
                counts[str(arn)] = len(
                    pages(client, "describe_rules", "Rules", ListenerArn=arn)
                )
            except (ClientError, BotoCoreError) as exc:
                failed.append(classify(exc, RULES_API)[1])
        if str(listener.get("Protocol") or "").upper() in _CERT_PROTOCOLS:
            try:
                got = pages(
                    client,
                    "describe_listener_certificates",
                    "Certificates",
                    ListenerArn=arn,
                )
                certs[str(arn)] = [
                    str(c["CertificateArn"])
                    for c in sorted(
                        got,
                        key=lambda c: (
                            not c.get("IsDefault"),
                            str(c.get("CertificateArn") or ""),
                        ),
                    )
                    if c.get("CertificateArn")
                ]
            except (ClientError, BotoCoreError) as exc:
                failed.append(classify(exc, LISTENER_CERTS_API)[1])
    return counts, certs, failed


def enrich(client: Any, items: list[Fetched]) -> list[Fetched]:
    """Query listeners, target groups, registrations, and additional
    settings.

    client: boto3 client for this service
    items: Fetched items from the listing API

    Failures only end up in the reasons of that LB. A denial never shrinks
    the list: a missing item would say the LB does not exist, which is
    false. Response keys are merged into the payload as is (Listeners,
    TargetGroups): they are names AWS gave, so the builder does not learn
    names outside the contract.
    """
    out: list[Fetched] = []
    for item in items:
        arn = item.payload.get("LoadBalancerArn")
        payload = dict(item.payload)
        reasons: list[Reason] = list(item.reasons)
        for key, method, api in _FOLLOWUPS:
            # Without an ARN a follow-up call is impossible; do not invent a value.
            if not arn:
                reasons.append(
                    Reason(code="api_error", api=api, message="LoadBalancerArn 없음")
                )
                continue
            try:
                payload[key] = pages(client, method, key, LoadBalancerArn=arn)
            except (ClientError, BotoCoreError) as exc:
                # Not creating the key is the point. Storing [] would make
                # "none" and "could not read" the same.
                reasons.append(classify(exc, api)[1])
        listeners = payload.get("Listeners")
        if listeners:
            counts, certs, failed_extras = _listener_extras(
                client, str(payload.get("Type") or ""), listeners
            )
            payload[_RULE_COUNTS] = counts
            payload[_LISTENER_CERTS] = certs
            reasons.extend(failed_extras)
        groups = payload.get("TargetGroups")
        if groups is not None:
            # If the group list could not be read (no key), do not call: with no
            # known groups to ask about, writing "0 targets" would be false.
            refs: list[TargetRef] = []
            counted, found, failed = _registered(client, groups, refs)
            payload[_REGISTERED] = counted
            # Target identities of the groups that were read are kept even if
            # one group is denied: the lines of the other groups are true
            # (invariant 4).
            payload[_TARGETS] = tuple(sorted(refs, key=_ref_key))
            if found is not None:
                payload[_TARGET_HEALTH] = found
            reasons.extend(failed)
            # Schema 2.8.0: EKS cluster from target group tags (set by the LB
            # Controller). Only asked when there are groups.
            clusters, tag_failed = _group_clusters(client, groups)
            if tag_failed is not None:
                reasons.append(tag_failed)
            else:
                payload[_TG_CLUSTERS] = clusters
        out.append(Fetched(payload=payload, reasons=tuple(reasons)))
    return out


# Target group tags (schema 2.8.0). elbv2 DescribeTags accepts up to 20 ARNs
# per call (no paginator).
TAGS_API = "elasticloadbalancing:DescribeTags"
_TAGS_CHUNK = 20
# The tag the AWS Load Balancer Controller sets on target groups it creates
# (value = cluster name). It is the evidence that this LB belongs to an
# Ingress or Service of that cluster. A hand-set tag is read the same way; if
# the value is not a cluster name, no node is found and no line is drawn.
_EKS_TG_TAG = "elbv2.k8s.aws/cluster"
_TG_CLUSTERS = "_TgClusters"


def _group_clusters(
    client: Any, groups: list[dict[str, Any]]
) -> tuple[dict[str, str], Reason | None]:
    """Map target group ARN to the EKS cluster name that holds it (only
    tagged groups), or ({}, reason) on failure.

    Read-only (invariant 1): a single Describe call. If any chunk is denied,
    everything is dropped: knowing the cluster for only some groups would not
    tell "no tag" apart from "could not read" (reason on the LB, invariant 4).
    """
    arns = sorted({str(g["TargetGroupArn"]) for g in groups if g.get("TargetGroupArn")})
    out: dict[str, str] = {}
    try:
        for i in range(0, len(arns), _TAGS_CHUNK):
            got = client.describe_tags(ResourceArns=arns[i : i + _TAGS_CHUNK])
            for desc in got.get("TagDescriptions") or []:
                for tag in desc.get("Tags") or []:
                    if tag.get("Key") == _EKS_TG_TAG and tag.get("Value"):
                        out[str(desc.get("ResourceArn"))] = str(tag["Value"])
    except (ClientError, BotoCoreError) as exc:
        return {}, classify(exc, TAGS_API)[1]
    return out, None


TARGET_HEALTH_API = "elasticloadbalancing:DescribeTargetHealth"
# Payload keys added by the engine start with an underscore so they never mix
# with AWS response keys.
# _Registered = [(group name, registered count or None)].
# _TargetHealth = the responses of all groups (only when all were read).
_REGISTERED = "_Registered"
_TARGET_HEALTH = "_TargetHealth"
# _Targets = identities of registered targets in the groups that were read
# (TargetRef tuple, sorted). Input for pass 3 target linking; not stored in
# the structure document as is.
_TARGETS = "_Targets"


def _ref_key(ref: TargetRef) -> tuple[str, str, str, int]:
    # Determinism (invariant 2): order by (group name, group ARN, target id,
    # port), not by response order.
    return (ref.target_group, ref.target_group_arn, ref.target_id, ref.port or -1)


def _group_refs(
    groups: list[dict[str, Any]], clusters: dict[str, str] | None = None
) -> tuple[TargetGroupRef, ...]:
    """Target groups that were read, for the private field NodeDraft.lb_groups
    (schema 2.8.0). Groups with zero registrations are kept: a group held by
    an ECS service or an ASG still means that resource is behind this LB
    even with nothing registered (nettopo/lb_targets.py). ARN order
    (determinism, invariant 2)."""
    out = {
        str(g["TargetGroupArn"]): TargetGroupRef(
            name=str(g.get("TargetGroupName") or ""),
            arn=str(g["TargetGroupArn"]),
            target_type=str(g.get("TargetType") or "").lower(),
            port=int(g["Port"]) if isinstance(g.get("Port"), int) else None,
            cluster=(clusters or {}).get(str(g["TargetGroupArn"])),
        )
        for g in groups
        if g.get("TargetGroupArn")
    }
    return tuple(out[k] for k in sorted(out))


def _target_refs(group: dict[str, Any], got: list[dict[str, Any]]) -> list[TargetRef]:
    """Response of one group to registered target identities. TargetType comes
    from the group (target responses do not carry it).

    The port is the Port of the target (instance and IP targets may override
    the group port), else the Port of the group. Lambda has no port.
    """
    kind = str(group.get("TargetType") or "").lower()
    tg_port = group.get("Port")
    out: list[TargetRef] = []
    for desc in got:
        target = desc.get("Target") or {}
        tid = target.get("Id")
        if not tid:
            # A response row without identity cannot become a line; it is
            # already included in the count (_Registered).
            continue
        port = target.get("Port", tg_port if kind != "lambda" else None)
        out.append(
            TargetRef(
                target_group=str(group.get("TargetGroupName") or ""),
                target_group_arn=str(group.get("TargetGroupArn") or ""),
                target_type=kind,
                target_id=str(tid),
                port=int(port) if isinstance(port, int) else None,
                zone=str(target["AvailabilityZone"])
                if target.get("AvailabilityZone")
                else None,
                health=str((desc.get("TargetHealth") or {}).get("State") or "") or None,
                health_reason=str((desc.get("TargetHealth") or {}).get("Reason") or "")
                or None,
            )
        )
    return out


def _registered(
    client: Any, groups: list[dict[str, Any]], refs: list[TargetRef]
) -> tuple[list[tuple[str, int | None]], list[dict[str, Any]] | None, list[Reason]]:
    """One DescribeTargetHealth per target group. Return ((name, registered
    count or None) list, all responses or None, reasons).

    If one group fails, the other groups are still counted (per-group counts
    are true as far as they were read). The combined response is None in that
    case: the LB total and state counts are only true when every group was
    read. One failure reason is kept per group (invariant 4). Target
    identities of the groups read are appended to refs (same response, not
    asked again).
    """
    counted: list[tuple[str, int | None]] = []
    found: list[dict[str, Any]] = []
    failed: list[Reason] = []
    for group in groups:
        name = str(group.get("TargetGroupName") or "")
        arn = group.get("TargetGroupArn")
        if not arn:
            failed.append(Reason("api_error", TARGET_HEALTH_API, "TargetGroupArn 없음"))
            counted.append((name, None))
            continue
        try:
            # No paginator and no token: one call returns every target of the
            # group (boto3 elbv2, can_paginate is False).
            got = (
                client.describe_target_health(TargetGroupArn=arn).get(
                    "TargetHealthDescriptions"
                )
                or []
            )
        except (ClientError, BotoCoreError) as exc:
            failed.append(classify(exc, TARGET_HEALTH_API)[1])
            counted.append((name, None))
            continue
        counted.append((name, len(got)))
        found.extend(got)
        refs.extend(_target_refs(group, got))
    return counted, (None if failed else found), failed


# Endpoint services fronted by a GWLB or NLB (PrivateLink provider side,
# schema 2.8.0). This is an ec2 API (peer_enrich). It only returns service
# configurations that this account provides in that account and region, so
# it is asked in the pair where the LB was collected (LB and service share
# account and region). A GWLB endpoint (vpc_endpoint, consumer side) only
# knows ServiceName; pass 3 finds this LB by that name
# (nettopo/endpoint_providers.py).
ENDPOINT_SERVICE_API = "ec2:DescribeVpcEndpointServiceConfigurations"
_ENDPOINT_SERVICES = "_EndpointServices"
# Kinds that can front an endpoint service (AWS: GWLB and NLB only). ALB is
# not asked (useless denials would show as partially unread).
_PROVIDER_TYPES = frozenset({"gateway", "network"})


def join_endpoint_services(
    client: Any, items: list[Fetched], failed: Reason | None
) -> list[Fetched]:
    """For each GWLB and NLB, the sorted names of endpoint services fronted
    by that LB. Asked once per pair (not at all when there is no such LB).

    Three cases, same rule as the web ACL (invariant 4): read and present =
    name list; read and absent = []; could not read = no key plus a reason
    on that LB. Read-only (invariant 1): a single Describe call.
    """
    want = [
        i
        for i, it in enumerate(items)
        if str(it.payload.get("Type") or "") in _PROVIDER_TYPES
    ]
    if not want:
        return items
    names: dict[str, set[str]] | None = None
    reason: Reason | None = None
    if client is None:
        reason = failed or Reason(
            "api_error", ENDPOINT_SERVICE_API, "ec2 클라이언트 없음"
        )
    else:
        try:
            got = pages(
                client,
                "describe_vpc_endpoint_service_configurations",
                "ServiceConfigurations",
            )
        except (ClientError, BotoCoreError) as exc:
            reason = classify(exc, ENDPOINT_SERVICE_API)[1]
        else:
            names = {}
            for cfg in got:
                name = cfg.get("ServiceName")
                if not name:
                    continue
                for arn in [
                    *(cfg.get("GatewayLoadBalancerArns") or []),
                    *(cfg.get("NetworkLoadBalancerArns") or []),
                ]:
                    names.setdefault(str(arn), set()).add(str(name))
    out = list(items)
    for i in want:
        it = out[i]
        if names is None:
            out[i] = Fetched(it.payload, it.reasons + (reason,)) if reason else it
            continue
        arn = str(it.payload.get("LoadBalancerArn") or "")
        out[i] = Fetched(
            {**it.payload, _ENDPOINT_SERVICES: sorted(names.get(arn, set()))},
            it.reasons,
        )
    return out


def join_web_acl(
    client: Any, items: list[Fetched], failed: Reason | None
) -> list[Fetched]:
    """Query ALB WAF web ACL associations to enrich load balancer items.

    client: WAFv2 boto3 client (None if creation failed)
    items: Collected load balancer items
    failed: Reason for WAFv2 client creation failure

    Keep existing items on query failure and add reasons to
    Fetched.reasons.

    wafv2 is another service, so it comes in through Service.peer_enrich.
    If collect failed to enter wafv2, None plus that reason arrives instead
    of a client; then those ALBs only get the reason and no key is created
    (never recorded as "not attached", invariant 4). NLB and GWLB are left
    untouched.
    """
    out: list[Fetched] = []
    for item in items:
        if str(item.payload.get("Type") or "") not in _WEB_ACL_TYPES:
            out.append(item)
            continue
        arn = item.payload.get("LoadBalancerArn")
        if client is None:
            reason = failed or Reason(
                "api_error", _WEB_ACL_API, "wafv2 클라이언트 없음"
            )
        elif not arn:
            reason = Reason("api_error", _WEB_ACL_API, "LoadBalancerArn 없음")
        else:
            acl, reason = _web_acl(client, str(arn))
            if reason is None:
                # Once read, the key is created. A None value means "not
                # attached" as a fact.
                out.append(Fetched({**item.payload, "WebAclArn": acl}, item.reasons))
                continue
        out.append(Fetched(item.payload, item.reasons + (reason,)))
    return out


def state_attributes(item: dict[str, Any]) -> dict[str, Any]:
    """Target counts (integers) that become node attributes only on the
    state side (collect(with_state=True)). Returns {} when unread: no key
    means unknown (invariant 4). The response is the one enrich already
    stored; it is not asked again.

    unhealthy counts only what AWS calls unhealthy. initial (registering),
    draining (deregistering), unused (unused AZ) and unavailable (health
    check disabled) are neither healthy nor unhealthy; counting them as
    unhealthy would turn a deploying service red.

    Those four are also counted separately (observation 1.15.0, so the
    screen can say "1 with health check disabled" apart from "other").
    unavailable is split by Reason: Target.HealthCheckDisabled = health
    check disabled, anything else = other_unavailable. The five keys are
    always emitted together (including 0) so "counted and 0" differs from
    "old document, not counted". Verdicts do not use these counts
    (observe.py _with_targets).
    """
    found = item.get(_TARGET_HEALTH)
    if found is None:
        return {}
    pairs = [
        (
            str((t.get("TargetHealth") or {}).get("State") or ""),
            (t.get("TargetHealth") or {}).get("Reason"),
        )
        for t in found
    ]
    states = [s for s, _ in pairs]
    out: dict[str, Any] = {
        "target_count": len(states),
        "healthy_target_count": states.count("healthy"),
        "unhealthy_target_count": states.count("unhealthy"),
    }
    for key, _ in TARGET_HEALTH_DETAIL:
        out[key] = 0
    for state, reason in pairs:
        key = health_detail(state, reason)
        if key is not None:
            out[key] += 1
    return out


def _listener_labels(listeners: list[dict[str, Any]]) -> list[str]:
    """["HTTP:80", "HTTPS:443"]. Ports sort numerically; string sorting
    would put 8080 before 80."""
    labels: dict[tuple[str, int], str] = {}
    for listener in listeners:
        protocol = str(listener.get("Protocol") or "").upper()
        port = listener.get("Port")
        if not protocol or port is None:
            # Without both, it cannot be called one listener.
            continue
        labels[(protocol, int(port))] = f"{protocol}:{int(port)}"
    return [labels[key] for key in sorted(labels)]


def _arn_tail(arn: Any) -> str:
    """...:targetgroup/<name>/<hash> gives the name, ...:certificate/<id>
    gives the id. Unknown forms are returned as is."""
    text = str(arn or "")
    if ":targetgroup/" in text:
        return text.split(":targetgroup/", 1)[1].split("/", 1)[0]
    return text.rsplit("/", 1)[-1] if "/" in text else text


def _action_text(actions: list[dict[str, Any]]) -> str:
    """Input for the console Default action: "<type>:<target>" in Order,
    joined by ";".

    forward = target group name (with weights, "name=weight", comma
    separated); redirect = "<protocol>://<host>:<port><path> <code>" (AWS
    text, placeholders such as #{host} kept); fixed-response = status code;
    authenticate-* = type only.
    """
    parts = []
    for a in sorted(actions, key=lambda a: int(a.get("Order") or 0)):
        kind = str(a.get("Type") or "")
        if kind == "forward":
            groups = ((a.get("ForwardConfig") or {}).get("TargetGroups")) or []
            if groups:
                body = ",".join(
                    f"{_arn_tail(g.get('TargetGroupArn'))}={g.get('Weight')}"
                    if len(groups) > 1
                    else _arn_tail(g.get("TargetGroupArn"))
                    for g in groups
                )
            else:
                body = _arn_tail(a.get("TargetGroupArn"))
        elif kind == "redirect":
            r = a.get("RedirectConfig") or {}
            body = f"{r.get('Protocol', '')}://{r.get('Host', '')}:{r.get('Port', '')}{r.get('Path', '')} {r.get('StatusCode', '')}".strip()
        elif kind == "fixed-response":
            body = str((a.get("FixedResponseConfig") or {}).get("StatusCode") or "")
        else:
            body = ""
        parts.append(f"{kind}:{body}" if body else kind)
    return ";".join(parts)


def _listener_rows(item: dict[str, Any]) -> list[str]:
    """One row of the console Listeners and rules table, tab separated:
    protocol, port, default action, rule count, SSL policy, certificates
    (default first, comma separated).

    If the rule count or certificates could not be read (denied, LB
    partial), that column is empty, which differs from 0. Ordered by port
    number.
    """
    counts = item.get(_RULE_COUNTS) or {}
    certs = item.get(_LISTENER_CERTS) or {}
    rows = []
    for listener in item.get("Listeners") or []:
        arn = str(listener.get("ListenerArn") or "")
        port = listener.get("Port")
        cert_list = certs.get(arn)
        if cert_list is None:
            cert_list = [
                str(c["CertificateArn"])
                for c in listener.get("Certificates") or []
                if c.get("CertificateArn")
            ]
        rows.append(
            (
                int(port) if isinstance(port, int) else -1,
                "\t".join(
                    (
                        str(listener.get("Protocol") or ""),
                        "" if port is None else str(port),
                        _action_text(listener.get("DefaultActions") or []),
                        str(counts[arn]) if arn in counts else "",
                        str(listener.get("SslPolicy") or ""),
                        ",".join(cert_list),
                    )
                ),
            )
        )
    return [r[1] for r in sorted(rows)]


def _target_group_rows(groups: list[dict[str, Any]]) -> list[str]:
    """One row of the console target group Details and Health checks,
    tab separated: name, protocol, port, target type, health check
    protocol, health check port, health check path, healthy threshold,
    unhealthy threshold, interval (s), timeout (s), success codes, health
    check enabled (true/false). Sorted by name.
    """
    rows = []
    for g in groups:
        matcher = g.get("Matcher") or {}
        rows.append(
            "\t".join(
                str(v) if v is not None else ""
                for v in (
                    g.get("TargetGroupName"),
                    g.get("Protocol"),
                    g.get("Port"),
                    g.get("TargetType"),
                    g.get("HealthCheckProtocol"),
                    g.get("HealthCheckPort"),
                    g.get("HealthCheckPath"),
                    g.get("HealthyThresholdCount"),
                    g.get("UnhealthyThresholdCount"),
                    g.get("HealthCheckIntervalSeconds"),
                    g.get("HealthCheckTimeoutSeconds"),
                    matcher.get("HttpCode") or matcher.get("GrpcCode"),
                    None
                    if g.get("HealthCheckEnabled") is None
                    else ("true" if g.get("HealthCheckEnabled") else "false"),
                )
            )
        )
    return sorted(rows)


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft:
    # elbv2 does not return tags with the list (DescribeTags is a separate
    # permission), so the name is LoadBalancerName.
    # native_id cannot be the ARN: node_id uses the slash as its separator
    # (schema pattern).
    owner = ctx.account_id
    native = item["LoadBalancerName"]
    nid = node_id("load_balancer", owner, ctx.region, native)
    zones = item.get("AvailabilityZones") or []
    state = str((item.get("State") or {}).get("Code") or "")
    subnets = _sorted(z.get("SubnetId") for z in zones)
    edges = [
        EdgeDraft(
            "load_balancer_placement",
            nid,
            subnet,
            "subnet",
            False,
            {"state": state},
            live=alive(state),
        )
        for subnet in subnets
    ]
    attributes: dict[str, Any] = {
        "state": state,
        "scheme": item.get("Scheme"),
        "load_balancer_type": item.get("Type"),
        "dns_name": item.get("DNSName"),
        "availability_zones": _sorted(z.get("ZoneName") for z in zones),
        "subnet_ids": subnets,
        "security_group_ids": _sorted(item.get("SecurityGroups") or []),
    }
    # If a follow-up call failed, the key is missing (could not read). Read
    # with zero results is [] (none).
    listeners = item.get("Listeners")
    if listeners is not None:
        attributes["listeners"] = _listener_labels(listeners)
        attributes["listener_details"] = _listener_rows(item)
    # A present key means it was read (None = not attached). A missing key
    # means not an ALB or could not read.
    if "WebAclArn" in item:
        attributes["web_acl_arn"] = item["WebAclArn"]
    # Schema 2.8.0: endpoint service names fronted by this LB (GWLB and NLB
    # only; a missing key means unread or a kind that is not asked). The key
    # for the GWLB endpoint to this LB line.
    if _ENDPOINT_SERVICES in item:
        attributes["endpoint_service_names"] = list(item[_ENDPOINT_SERVICES])
    target_groups = item.get("TargetGroups")
    if target_groups is not None:
        attributes["target_groups"] = _sorted(
            tg.get("TargetGroupName") for tg in target_groups
        )
        attributes["target_group_details"] = _target_group_rows(target_groups)
    registered = item.get(_REGISTERED)
    if registered is not None:
        # Registered target counts (structure, user decision 2026-10-16). The
        # per-group counts are positionally aligned with target_groups (name
        # ascending): schema attributes are only scalars and scalar arrays (no
        # nested objects), so parallel arrays are used instead of a name to
        # count map.
        by_name = {name: n for name, n in registered if name}
        attributes["target_group_registered_target_counts"] = [
            by_name[name] for name in sorted(by_name)
        ]
        counts = [n for _, n in registered]
        if all(n is not None for n in counts):
            # If any group could not be read, no total is emitted: no key
            # means unknown (0 is the fact "no targets").
            attributes["registered_target_count"] = sum(
                n for n in counts if n is not None
            )
    node = Node(
        id=nid,
        type="load_balancer",
        account_id=owner,
        region=ctx.region,
        native_id=native,
        arn=item.get("LoadBalancerArn"),
        name=native,
        attributes=attributes,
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
        # Target identities (not stored in the structure as is). Pass 3 binds
        # them into one line per target node (nettopo/lb_targets.py).
        lb_targets=tuple(item.get(_TARGETS) or ()),
        # Target groups that were read (including zero registrations, schema
        # 2.8.0) link ECS services and ASGs holding the group regardless of
        # the registered count. Empty when unread.
        lb_groups=_group_refs(target_groups, item.get(_TG_CLUSTERS))
        if target_groups is not None
        else (),
    )


SERVICE = Service(
    spec=SPEC,
    build=build,
    enrich=enrich,
    state_attributes=state_attributes,
    peer_enrich=(("wafv2", join_web_acl), ("ec2", join_endpoint_services)),
)
