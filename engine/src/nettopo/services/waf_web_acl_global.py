"""Collect CloudFront-scope WAF web ACLs in us-east-1.

Reuse the regional node builder with global IDs and account parents.
Build protection links from CloudFront distribution details.

The node type is the same `waf_web_acl` as the regional scope (attribute
`scope` = `cloudfront`) and the build logic lives in `waf_web_acl.py`. Only the
scope and the API region differ here.

The API region is pinned to us-east-1 (`Spec.region`). AWS requires CloudFront
scope web ACLs to be read from the us-east-1 endpoint with `Scope=CLOUDFRONT`
(WAF developer guide, ARN section). Building the client in the collection
region would make every CloudFront web ACL fail with
`WAFInvalidParameterException` for a customer who only collects, for example,
Seoul. IAM adds `ListWebACLs` and `GetWebACL` to the same us-east-1 pinned
statement used for CloudFront distributions (`aws:RequestedRegion` =
us-east-1), so this card does not turn into "no permission" when the customer
leaves us-east-1 out of the collection regions. Actions were added to the
existing statement instead of a new one because of the stack A template size
limit (same treatment as issue #42).

Global conventions (same as CloudFront and Global Accelerator): the region slot
of the id is `global`, region is null, the parent is the account. Every
collection pair produces the same id, so the first one seen wins
(`collect._resolve`). Protected resources are not queried here:
`ListResourcesForWebACL` does not support the CloudFront scope, so the third
pass links them from the `web_acl_id` of each distribution
(`relations.waf_protections`).
"""

from __future__ import annotations

from typing import Any

from .base import Ctx, NodeDraft, Service, Spec
from .waf_web_acl import LIST_API, build_for, enrich_for

API_REGION = "us-east-1"
SPEC = Spec(
    "wafv2",
    "list_web_acls",
    "WebACLs",
    LIST_API,
    params=(("Scope", "CLOUDFRONT"),),
    region=API_REGION,
)

_BUILD = build_for("CLOUDFRONT")


def build(item: dict[str, Any], ctx: Ctx) -> NodeDraft:
    # The builder must live in this file (one file = one collected type,
    # `test_registry_module_matches_type`). The build logic is the same as the
    # regional scope.
    return _BUILD(item, ctx)


SERVICE = Service(
    spec=SPEC,
    build=build,
    enrich=enrich_for("CLOUDFRONT", resources=False),
)
