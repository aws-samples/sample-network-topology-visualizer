"""Collect global CloudFront distributions, origins, and cache
behaviors.

Merge results with the same Node.id into one node. Record coverage by
query region. Exclude transient distribution Status from topology.

This is the second global resource and follows the global convention set by
DXGW (ADR 0010): the region slot of the id is GLOBAL, region is null, and
the parent is the account node. The id is the same from every region, so
the keep-first rule of collect._resolve deduplicates, while coverage is
still recorded per region (the call really happened in each region, and
each success or failure is a separate fact).

Unlike DXGW, there really is a single endpoint. DXGW regional endpoints
happen to return the same list; CloudFront is only cloudfront.amazonaws.com.
Measured 2026-09-30 (botocore 1.4x, signing only, no credentials):

- client("cloudfront", region_name="ap-northeast-2") folds
  client.meta.region_name to aws-global, and the endpoint is
  https://cloudfront.amazonaws.com.
- The SigV4 credential scope region, however, is us-east-1
  (.../20260930/us-east-1/cloudfront/aws4_request).

Two consequences follow.

(1) An IAM aws:RequestedRegion condition can block this call. The
ReadNetworkTopology policy of stacks A and B is conditioned on the
collection region list (TargetRegions), so if a customer leaves us-east-1
out, only CloudFront may be denied. On screen: every region lane is fine,
but the CloudFront card is missing entirely and only coverage says denied.
Which value is actually compared (us-east-1 or aws-global) has not yet been
measured on a real account. To avoid writing policy on a guess, this is
flagged in docs/required-permissions.md section 1 and the template change
waits for that measurement.

(2) The same endpoint is called once per region. DXGW endpoints are
regional, so throttle buckets are separate; CloudFront has one bucket.
30 accounts x 3 regions means 90 calls to the same place. A rejection today
only marks that (account, region) coverage as throttled and the node
survives (invariant 4), so this is recorded, not fixed. Calling from only
one region would change the product loop in collect.py and belongs in a
separate PR.

Only configuration is stored. Status (Deployed/InProgress) is deployment
state and LastModifiedTime is wall-clock, so neither is stored (invariant 2;
the observation contract, ADR 0006, owns them). ETag is dropped too.
Enabled is a setting chosen by a person and is stored, like
desired_capacity of an ASG. Do not merge "is enabled" and "finished
deploying" into one field.

When an origin is a load balancer, an origin edge is emitted. The origin is
Origins.Items[].DomainName, a DNS name, while the LB native_id is the LB
name (load_balancer.py), so the native id index cannot always find it.
EdgeDraft.by_dns looks it up in the pass 3 DNS name index (the dns_name
attribute of LBs). DNS names are unique across AWS, so LBs in other
accounts are found in the same index.

Edges are emitted only for origins in LB address form (_LB_DNS). Emitting
them for S3, custom domain or API Gateway origins would put every one of
them in unresolved_refs: "not a kind we draw" would pile up with "not
found" and that field would stop meaning anything. Even if a custom domain
points at an ALB behind the scenes, DNS is not resolved (the engine only
reads AWS APIs), so that origin remains domain text only. An origin in LB
form that is missing from the index (account or region not collected,
Classic LB) is the only case that goes to unresolved_refs, and that is
information.

VPC origins (schema 2.8.0): when an origin carries
VpcOriginConfig.VpcOriginId, the OriginEndpointArn from
cloudfront:ListVpcOrigins (a follow-up call, only for pairs that have VPC
origins, paged with Marker to the end) names the private ALB, NLB or EC2,
which becomes an origin edge with via = vpc_origin. A denial becomes a
reason on the distributions that use VPC origins (invariant 4). S3 origins
and custom domain to Route 53 alias to LB are linked in pass 3
(nettopo/origins.py).

WAF is one attribute here (WebACLId). Since schema 2.12.0 (ADR 0014) the
web ACL is its own card (services/waf_web_acl_global.py), and pass 3 uses
this attribute to draw the web ACL to distribution line (waf_protection,
relations.waf_protections). The attribute stays as is.
"""

from __future__ import annotations

import re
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
    classify,
    dns_key,
    draft,
)
from .base import sorted_strs as _sorted

# The two ELBv2 DNS name forms: ALB <name>-<number>.<region>.elb.amazonaws.com
# and NLB <name>-<hash>.elb.<region>.amazonaws.com (China regions end in .cn).
# Matched after folding with dns_key().
_LB_DNS = re.compile(r"\.elb\.(?:[a-z0-9-]+\.)?amazonaws\.com(?:\.cn)?$")

SPEC = Spec(
    "cloudfront",
    "list_distributions",
    # The dot is the contract: items are nested in DistributionList.Items and
    # the boto3 paginator result_key itself uses this dotted form (measured
    # 2026-09-30). A flat key makes base.dig() return an empty list and the
    # account is drawn as having no distributions.
    "DistributionList.Items",
    "cloudfront:ListDistributions",
)


VPC_ORIGINS_API = "cloudfront:ListVpcOrigins"
_VPC_ORIGINS = "_VpcOrigins"


def _vpc_origin_ids(item: dict[str, Any]) -> list[str]:
    return sorted(
        {
            str((o.get("VpcOriginConfig") or {}).get("VpcOriginId"))
            for o in _items(item.get("Origins"))
            if isinstance(o, dict)
            and (o.get("VpcOriginConfig") or {}).get("VpcOriginId")
        }
    )


CACHE_POLICIES_API = "cloudfront:ListCachePolicies"
OACS_API = "cloudfront:ListOriginAccessControls"
_CACHE_POLICY_NAMES = "_CachePolicyNames"
_OAC_NAMES = "_OacNames"


def _behaviors(item: dict[str, Any]) -> list[dict[str, Any]]:
    """Behaviors in evaluation order: path pattern behaviors first (the
    configured order is the order AWS matches them), then the default."""
    out = [b for b in _items(item.get("CacheBehaviors")) if isinstance(b, dict)]
    default = item.get("DefaultCacheBehavior")
    if isinstance(default, dict):
        out.append({**default, "PathPattern": ""})
    return out


def _cache_policy_ids(item: dict[str, Any]) -> list[str]:
    return sorted(
        {str(b["CachePolicyId"]) for b in _behaviors(item) if b.get("CachePolicyId")}
    )


def _oac_ids(item: dict[str, Any]) -> list[str]:
    return sorted(
        {
            str(o["OriginAccessControlId"])
            for o in _items(item.get("Origins"))
            if isinstance(o, dict) and o.get("OriginAccessControlId")
        }
    )


def _list_names(client: Any, method: str, list_key: str, pick: Any) -> dict[str, str]:
    """Read one CloudFront list API to the end with Marker and map id to name.
    The caller turns a failure into a reason."""
    found: dict[str, str] = {}
    params: dict[str, Any] = {}
    seen: set[str] = set()
    while True:
        page = (getattr(client, method)(**params) or {}).get(list_key) or {}
        for v in page.get("Items") or []:
            got = pick(v)
            if got and got[0] and got[1]:
                found[str(got[0])] = str(got[1])
        marker = page.get("NextMarker")
        # Stop if the same marker comes back (prevents an endless loop).
        if not marker or marker in seen:
            break
        seen.add(marker)
        params = {"Marker": marker}
    return found


def _enrich_names(client: Any, items: list[Fetched]) -> list[Fetched]:
    """Cache policy names (ListCachePolicies) and origin access control names
    (ListOriginAccessControls) for the name columns of the console Behaviors
    and Origins tables (user decision 2026-10-24). Each list is read once (to
    the end) only when some distribution uses such an id. A denial becomes a
    reason on the distributions that use that id (invariant 4): leaving the
    name empty would show only the id and hide the fact that it could not be
    read.
    """
    jobs = (
        (
            _cache_policy_ids,
            "list_cache_policies",
            "CachePolicyList",
            CACHE_POLICIES_API,
            _CACHE_POLICY_NAMES,
            lambda v: (
                (v.get("CachePolicy") or {}).get("Id"),
                ((v.get("CachePolicy") or {}).get("CachePolicyConfig") or {}).get(
                    "Name"
                ),
            ),
        ),
        (
            _oac_ids,
            "list_origin_access_controls",
            "OriginAccessControlList",
            OACS_API,
            _OAC_NAMES,
            lambda v: (v.get("Id"), v.get("Name")),
        ),
    )
    for want_of, method, list_key, api, key, pick in jobs:
        if not any(want_of(it.payload) for it in items):
            continue
        reason = None
        found: dict[str, str] = {}
        try:
            found = _list_names(client, method, list_key, pick)
        except (ClientError, BotoCoreError) as exc:
            reason = classify(exc, api)[1]
        out: list[Fetched] = []
        for it in items:
            want = want_of(it.payload)
            if not want:
                out.append(it)
            elif reason is not None:
                out.append(Fetched(it.payload, (*it.reasons, reason)))
            else:
                out.append(
                    Fetched(
                        {**it.payload, key: {k: found[k] for k in want if k in found}},
                        it.reasons,
                    )
                )
        items = out
    return items


def enrich(client: Any, items: list[Fetched]) -> list[Fetched]:
    """Enrich distributions with VPC origins, cache policies, and OAC
    names.

    client: boto3 client for this service
    items: Fetched items from the listing API
    """
    return _enrich_names(client, _enrich_vpc_origins(client, items))


def _enrich_vpc_origins(client: Any, items: list[Fetched]) -> list[Fetched]:
    """Only when some distribution uses a VPC origin, read ListVpcOrigins
    once (to the end) and attach origin id to endpoint ARN."""
    if not any(_vpc_origin_ids(it.payload) for it in items):
        return items
    found: dict[str, str] = {}
    reason = None
    try:
        params: dict[str, Any] = {}
        while True:
            page = (client.list_vpc_origins(**params) or {}).get("VpcOriginList") or {}
            for v in page.get("Items") or []:
                if v.get("Id") and v.get("OriginEndpointArn"):
                    found[str(v["Id"])] = str(v["OriginEndpointArn"])
            marker = page.get("NextMarker")
            if not marker:
                break
            params = {"Marker": marker}
    except (ClientError, BotoCoreError) as exc:
        reason = classify(exc, VPC_ORIGINS_API)[1]
    out: list[Fetched] = []
    for it in items:
        want = _vpc_origin_ids(it.payload)
        if not want:
            out.append(it)
        elif reason is not None:
            out.append(Fetched(it.payload, it.reasons + (reason,)))
        else:
            out.append(
                Fetched(
                    {
                        **it.payload,
                        _VPC_ORIGINS: {k: found[k] for k in want if k in found},
                    },
                    it.reasons,
                )
            )
    return out


def _vpc_origin_edges(source: str, item: dict[str, Any]) -> list[EdgeDraft]:
    """VPC origin to private ALB or NLB (by name) or EC2 (by instance id).
    Unknown ARN forms produce no edge rather than a guessed one."""
    out: list[EdgeDraft] = []
    for arn in sorted(set((item.get(_VPC_ORIGINS) or {}).values())):
        parts = arn.split(":", 5)
        res = parts[5] if len(parts) == 6 else ""
        if res.startswith("loadbalancer/") and len(res.split("/")) > 2:
            target, kind = res.split("/")[2], "load_balancer"
        elif res.startswith("instance/"):
            target, kind = res.split("/", 1)[1], "ec2_instance"
        else:
            continue
        out.append(
            EdgeDraft("origin", source, target, kind, True, {"via": "vpc_origin"})
        )
    return out


def _items(value: Any) -> list[Any]:
    """Turn the {Quantity, Items} shape of CloudFront responses into a list.
    No Items means zero entries.

    Quantity is not trusted: the length of Items is authoritative. If they
    disagree, the received items are right, and reading only Quantity would
    draw a count different from what was actually received.
    """
    if not isinstance(value, dict):
        return []
    return list(value.get("Items") or [])


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft:
    # The CloudFront API is account-local and returns no owner field, so the
    # queried account is the owner (same as ASG).
    owner = ctx.account_id
    native = item["Id"]
    origins = _items(item.get("Origins"))
    node = Node(
        id=node_id("cloudfront", owner, GLOBAL, native),
        type="cloudfront",
        account_id=owner,
        region=None,
        native_id=native,
        arn=item.get("ARN"),
        # The label is the distribution domain. CloudFront responses have no
        # Name tag concept, and d....cloudfront.net is how people recognize a
        # distribution on screen (the renderer fixtures use it as the name).
        name=item.get("DomainName"),
        attributes={
            "domain_name": item.get("DomainName"),
            # Alternate domain names (CNAMEs). Which names lead into this
            # distribution is configuration.
            "aliases": _sorted(_items(item.get("Aliases"))),
            # Where the origins point, verbatim. LB forms are also carried by
            # the origin edges below (see the module docstring).
            "origin_domain_names": _sorted(o.get("DomainName") for o in origins),
            "price_class": item.get("PriceClass"),
            "enabled": item.get("Enabled"),
            "is_ipv6_enabled": item.get("IsIPV6Enabled"),
            "http_version": item.get("HttpVersion"),
            # WAF is this one field, not a kind of its own here. Distributions
            # without one return an empty string; falsy folds to None so that
            # "none" has a single shape (invariant 2).
            "web_acl_id": item.get("WebACLId") or None,
            # The console list Description: how people tell distributions
            # apart (the d....cloudfront.net domain alone is not enough, user
            # decision 2026-10-24). Empty becomes None.
            "comment": item.get("Comment") or None,
            "origins": _origin_rows(origins, item.get(_OAC_NAMES)),
            "behaviors": _behavior_rows(item, item.get(_CACHE_POLICY_NAMES)),
        },
    )
    return draft(
        node=node,
        ctx=ctx,
        parents=(node_id("account", owner),),
        parent_types=("account",),
        # VPC origin edges first. The domain of a real VPC origin is the DNS
        # name of that ALB, so it has the same id as the address-form edge.
        # The first one wins (collect._resolve_edges), so putting it last
        # would silently drop via: vpc_origin (ADR 0002 section 7-1).
        edges=_vpc_origin_edges(node.id, item) + _origin_edges(node.id, origins),
    )


def _origin_type(o: dict[str, Any]) -> str:
    """Input for the console Origin type column: vpc (VPC origin), s3 (S3
    origin config), custom (custom origin), or empty when unknown."""
    if (o.get("VpcOriginConfig") or {}).get("VpcOriginId"):
        return "vpc"
    if "S3OriginConfig" in o:
        return "s3"
    if "CustomOriginConfig" in o:
        return "custom"
    return ""


def _origin_rows(origins: list[Any], oac_names: Any) -> list[str]:
    """One row of the console Origins table, tab separated: origin name (Id),
    domain, type, origin path, origin access control id, its name. In
    configured order.

    If the names could not be read (ListOriginAccessControls denied, node
    partial), the name column is empty; the node carries the reason.
    """
    names = oac_names if isinstance(oac_names, dict) else {}
    rows = []
    for o in origins:
        if not isinstance(o, dict):
            continue
        oac = str(o.get("OriginAccessControlId") or "")
        rows.append(
            "\t".join(
                (
                    str(o.get("Id") or ""),
                    str(o.get("DomainName") or ""),
                    _origin_type(o),
                    str(o.get("OriginPath") or ""),
                    oac,
                    str(names.get(oac, "")) if oac else "",
                )
            )
        )
    return rows


def _behavior_rows(item: dict[str, Any], policy_names: Any) -> list[str]:
    """One row of the console Behaviors table, tab separated: precedence,
    path pattern, origin, viewer protocol policy, cache policy id, its name.

    Ordered by precedence (the order AWS matches). The default behavior is
    last with an empty path pattern ("Default (*)" is screen wording).
    Behaviors that use legacy ForwardedValues without a cache policy have an
    empty policy column.
    """
    names = policy_names if isinstance(policy_names, dict) else {}
    rows = []
    for n, b in enumerate(_behaviors(item)):
        policy = str(b.get("CachePolicyId") or "")
        rows.append(
            "\t".join(
                (
                    str(n),
                    str(b.get("PathPattern") or ""),
                    str(b.get("TargetOriginId") or ""),
                    str(b.get("ViewerProtocolPolicy") or ""),
                    policy,
                    str(names.get(policy, "")) if policy else "",
                )
            )
        )
    return rows


def _origin_edges(source: str, origins: list[Any]) -> list[EdgeDraft]:
    """CloudFront to origin LB, one per folded key in key order: origins
    that write the same LB in two forms give a single line."""
    keys = {
        dns_key(o["DomainName"])
        for o in origins
        if isinstance(o, dict) and isinstance(o.get("DomainName"), str)
    }
    return [
        EdgeDraft(
            type="origin",
            source=source,
            target_native=key,
            target_type="load_balancer",
            directed=True,  # requests go from the distribution to the origin
            attributes={},
            by_dns=True,
        )
        for key in sorted(keys)
        if _LB_DNS.search(key)
    ]


SERVICE = Service(spec=SPEC, build=build, enrich=enrich)
