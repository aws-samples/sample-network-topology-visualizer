"""Collect regional WAF web ACLs and API Gateway protection links.

Resolve ALB and CloudFront associations from collected attributes. Keep
rules in evaluation priority order. Leave associations unknown if queries
fail.

Schema 2.12.0, ADR 0014. User decision 2026-10-23: looking only at the
canvas, WAF seemed absent, so web ACLs became nodes. Before that they were
one attribute line on ALB and CloudFront cards (`load_balancer.web_acl_arn`,
`cloudfront.web_acl_id`). Those two stay as they are: they feed the info
panel line and the pass 3 linking below.

Two scopes mean two collection kinds (same shape as `api_gateway` and
`api_gateway_v2`: same listing API, different arguments and region, and
denials show up separately):
- this file = `Scope=REGIONAL`, every collected region, parent = region node
  (shown in the region resource row).
- `waf_web_acl_global.py` = `Scope=CLOUDFRONT`, pinned to us-east-1
  (`Spec.region`; AWS only serves CloudFront scope web ACLs there), with the
  global convention (region slot `global` in the id, region null, parent =
  account, shown in the global row).
Both are node type `waf_web_acl`, told apart by attribute `scope`
(`regional`, `cloudfront`).

Edge `waf_protection` goes from the web ACL to the protected resource,
directed ("filters in front of this"). Each target has exactly one source
of truth; if two paths disagreed, two places on screen would say different
things (ADR 0014 decision 3):
- ALB: pass 3 links the ALB side `web_acl_arn` (`GetWebACLForResource`,
  permissions and response measured 2026-10-04) via
  `relations.waf_protections`. `ListResourcesForWebACL
  (APPLICATION_LOAD_BALANCER)` is not called: under the AWS new permission
  setup it also requires `elasticloadbalancing:DescribeWebACLAssociation`
  (WAF developer guide, "Permissions for ListResourcesForWebACL"), a
  permission not yet measured in a real account. We also do not ask for the
  same fact twice.
- CloudFront: pass 3 links the distribution side `web_acl_id` (comes with
  the listing response, zero extra calls). `ListResourcesForWebACL` does not
  support CloudFront scope (botocore model docs: "For Amazon CloudFront,
  do not use this call"; measured 2026-10-23).
- API Gateway (REST stages): here, one `ListResourcesForWebACL
  (ResourceType=API_GATEWAY)` per web ACL. A stage ARN
  (`arn:aws:apigateway:<region>::/restapis/<id>/stages/<stage>`) maps to
  that REST API node in the same account and region (web ACL association
  only works within one account and region). Several stages of one API are
  one edge (`stages` sorted). APIs not in this snapshot are not invented:
  `unresolved_protected` = "<API id> not_collected" (pass 3).
- AppSync, Cognito, App Runner, Verified Access, Amplify and AgentCore are
  not queried (kinds we do not draw, each with its own permissions). So a
  web ACL with no edges must not be described as attached to nothing. The
  fact is "not attached to any resource we draw (CloudFront, ALB, API
  Gateway)"; the screen wording belongs to the renderer (ADR 0014
  decision 5).

Follow-up call `GetWebACL` (already allowed: it comes with
`GetWebACLForResource` in the hub read permission set and stack B): default
action, rule count, rule names (priority order), managed rule groups,
Firewall Manager management, WCU. Only configuration is stored:
`LockToken` (new value on every change), rule bodies, `VisibilityConfig` and
custom response bodies are not. On denial the web ACL gets the reason
(`partial`) and those attribute keys are absent (not invented, invariant 4).
"""

from __future__ import annotations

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
    draft,
)

LIST_API = "wafv2:ListWebACLs"
GET_API = "wafv2:GetWebACL"
RESOURCES_API = "wafv2:ListResourcesForWebACL"
EDGE = "waf_protection"
WHY_ATTR = "unresolved_protected"
SPEC = Spec(
    "wafv2", "list_web_acls", "WebACLs", LIST_API, params=(("Scope", "REGIONAL"),)
)
_DETAIL = "_WebAcl"
_STAGES = "_ApiStages"
# AWS `Scope` -> node attribute `scope` (lower case; the screen says
# "Regional" or "CloudFront")
_SCOPE_ATTR = {"REGIONAL": "regional", "CLOUDFRONT": "cloudfront"}


def acl_node_id(arn: str) -> str | None:
    """Convert a web ACL ARN to Node.id.

    Return None if the ARN is not a web ACL (for example a WAF Classic id
    or an empty value). For global scope, use global in the region
    component of Node.id.

    `arn:aws:wafv2:<region>:<account>:regional/webacl/<name>/<id>` ->
    `waf_web_acl/<account>/<region>/<id>`;
    `...:global/webacl/<name>/<id>` (CloudFront scope, region slot is always
    us-east-1) -> `waf_web_acl/<account>/global/<id>`.
    """
    parts = str(arn or "").split(":", 5)
    if len(parts) != 6 or parts[0] != "arn" or parts[2] != "wafv2":
        return None
    res = parts[5].split("/")
    if len(res) != 4 or res[1] != "webacl" or res[0] not in ("regional", "global"):
        return None
    region = GLOBAL if res[0] == "global" else parts[3]
    return node_id("waf_web_acl", parts[4], region, res[3])


def _api_of(stage_arn: str) -> tuple[str, str] | None:
    # API Gateway stage ARN -> (REST API id, stage name), or None if the
    # shape does not match.
    parts = str(stage_arn).split(":", 5)
    if len(parts) != 6 or parts[2] != "apigateway":
        return None
    res = parts[5].split("/")
    # `/restapis/<id>/stages/<stage>` -> ["", "restapis", id, "stages", stage]
    if len(res) != 5 or res[1] != "restapis" or res[3] != "stages":
        return None
    return res[2], res[4]


def enrich_for(scope: str, *, resources: bool) -> Any:
    """Return a detail-query function for the web ACL scope.

    scope: WAF query scope (REGIONAL or CLOUDFRONT)
    resources: Whether to query API Gateway protected resources too

    Same follow-up calls for each scope: `GetWebACL`, plus
    `ListResourcesForWebACL(API_GATEWAY)` for the regional scope.
    """

    def enrich(client: Any, items: list[Fetched]) -> list[Fetched]:
        out: list[Fetched] = []
        for it in items:
            p = it.payload
            reasons = list(it.reasons)
            payload = dict(p)
            try:
                got = client.get_web_acl(
                    Name=str(p.get("Name")), Scope=scope, Id=str(p.get("Id"))
                )
                payload[_DETAIL] = got.get("WebACL") or {}
            except (ClientError, BotoCoreError) as exc:
                reasons.append(classify(exc, GET_API)[1])
            if resources:
                try:
                    arns = client.list_resources_for_web_acl(
                        WebACLArn=str(p.get("ARN")), ResourceType="API_GATEWAY"
                    ).get("ResourceArns")
                    payload[_STAGES] = sorted(str(a) for a in arns or [])
                except (ClientError, BotoCoreError) as exc:
                    # Could not read is not the same as not attached: do not
                    # create the key (reason only, no edge, invariant 4).
                    reasons.append(classify(exc, RESOURCES_API)[1])
            out.append(Fetched(payload, tuple(reasons)))
        return out

    return enrich


def _action(a: dict[str, Any] | None) -> str | None:
    # `DefaultAction` = {"Allow": {...}} or {"Block": {...}} -> "allow" or
    # "block". None when unknown.
    keys = sorted(k for k in (a or {}) if k in ("Allow", "Block"))
    return keys[0].lower() if len(keys) == 1 else None


_RULE_ACTIONS = ("Allow", "Block", "Count", "Captcha", "Challenge")


def _rule_action(r: dict[str, Any]) -> str:
    # Material for the "Action" column of the console rules table. A rule
    # action (`Action`) gives its name. A rule group gives `OverrideAction`:
    # `None` (use the group actions) -> "none", `Count` (override to count)
    # -> "override:count". Empty when unknown.
    action = r.get("Action") or {}
    keys = [k for k in _RULE_ACTIONS if k in action]
    if keys:
        return keys[0].lower()
    override = r.get("OverrideAction") or {}
    if "Count" in override:
        return "override:count"
    if "None" in override:
        return "none"
    return ""


def _detail_attrs(detail: dict[str, Any]) -> dict[str, Any]:
    rules = sorted(
        detail.get("Rules") or [],
        key=lambda r: (int(r.get("Priority") or 0), str(r.get("Name") or "")),
    )
    managed = {
        f"{m.get('VendorName')}/{m.get('Name')}"
        for r in rules
        for m in [(r.get("Statement") or {}).get("ManagedRuleGroupStatement")]
        if m and m.get("VendorName") and m.get("Name")
    }
    attrs: dict[str, Any] = {
        "rule_count": len(rules),
        # Priority order (the order AWS evaluates), shown in that order by the
        # info panel. Do not switch to name order.
        "rule_names": [str(r.get("Name")) for r in rules if r.get("Name")],
        # One console rules table row = "priority TAB name TAB action"
        # (priority order, user decision 2026-10-24); action is `_rule_action`.
        "rules": [
            "\t".join(
                (
                    str(int(r.get("Priority") or 0)),
                    str(r.get("Name") or ""),
                    _rule_action(r),
                )
            )
            for r in rules
        ],
        "managed_rule_groups": sorted(managed),
        "firewall_manager": bool(detail.get("ManagedByFirewallManager")),
    }
    action = _action(detail.get("DefaultAction"))
    if action is not None:
        attrs["default_action"] = action
    if isinstance(detail.get("Capacity"), int):
        attrs["capacity"] = detail["Capacity"]
    return attrs


def build_for(scope: str) -> Any:
    """Return a node-building function for the web ACL scope.

    scope: WAF query scope (REGIONAL or CLOUDFRONT)
    """

    def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft:
        owner = ctx.account_id
        native = str(item["Id"])
        glob = scope == "CLOUDFRONT"
        nid = node_id("waf_web_acl", owner, GLOBAL if glob else ctx.region, native)
        attributes: dict[str, Any] = {"scope": _SCOPE_ATTR[scope]}
        if _DETAIL in item:
            attributes.update(_detail_attrs(item[_DETAIL]))
        edges: list[EdgeDraft] = []
        stages = item.get(_STAGES)
        if stages is not None:
            per: dict[str, set[str]] = {}
            for arn in stages:
                got = _api_of(arn)
                if got is not None:
                    per.setdefault(got[0], set()).add(got[1])
            for api in sorted(per):
                edges.append(
                    EdgeDraft(
                        EDGE,
                        nid,
                        node_id("api_gateway", owner, ctx.region, api),
                        None,
                        True,  # the web ACL filters in front of that API
                        {"stages": sorted(per[api])},
                        by_id=True,
                        ref=api,
                        why_attr=WHY_ATTR,
                    )
                )
        node = Node(
            id=nid,
            type="waf_web_acl",
            account_id=owner,
            region=None if glob else ctx.region,
            native_id=native,
            arn=item.get("ARN"),
            name=item.get("Name") or native,
            attributes=attributes,
        )
        return draft(
            node=node,
            ctx=ctx,
            parents=(node_id("account", owner),) if glob else (ctx.region_node(owner),),
            parent_types=("account",) if glob else ("region",),
            edges=edges,
        )

    return build


SERVICE = Service(
    spec=SPEC,
    build=build_for("REGIONAL"),
    enrich=enrich_for("REGIONAL", resources=True),
)
