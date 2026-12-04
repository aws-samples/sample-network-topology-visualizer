"""Define topology data structures for collected resources and links.

Node holds resource details; Edge holds relationships between resources.
Scope defines the collection scope, and CoverageEntry stores collection
status by resource type. Snapshot.to_document() builds a topology
document
dictionary from these objects.

The schema (schema/topology.schema.json) is the source of truth: to add a
field here, change the schema first (invariant 3). Sorting happens only in
to_document(). Sorting in several places means one missed place silently
breaks determinism (invariant 2).

Since v2.0.0, partial, directed and item_count may not be omitted. A JSON
Schema default is only an annotation and validators do not fill it in, so
allowing omission would (1) give one fact two byte representations
(invariant 2) and (2) make the engine and the renderer each hardcode the
default, leaking knowledge outside the contract (invariant 3). So these are
always written, even when false.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = "2.13.0"

# The two container types are hierarchy levels, not collected resource types
# (they never appear in scope.resource_types).
CONTAINER_TYPES = ("account", "region")

# Node types created only from other resources' collection results.
# external_ip: External target IP registered with ELB
# s3_bucket: Bucket specified as a CloudFront S3 origin (S3 itself is not
#   collected, see origins.py)
# They have no list API and are not a unit of a collection request.
# lambda_function became a collected type in 2.8.0. LB target resolution still
# builds a minimal node for it, but only when that type was not collected or
# could not be read (DERIVABLE_TYPES). The id is the same, so the two never
# produce duplicates.
DERIVED_TYPES = ("external_ip", "s3_bucket")
DERIVABLE_TYPES = ("lambda_function", "external_ip", "s3_bucket")

# Use "global" in Node.id's region component and output region as null.
# A global resource (for example a Direct Connect gateway) must get the same id
# no matter which region it was queried from, so that the keep-first-seen rule
# in _resolve works as deduplication (ADR 0010). The literal is used only
# inside the id syntax; the node region field stays null.
GLOBAL = "global"


def node_id(
    node_type: str,
    account_id: str,
    region: str | None = None,
    native_id: str | None = None,
) -> str:
    """Build a string for Node.id.

    Pattern: <type>/<account_id>[/<region>[/<native_id>]]
    Global resources pass GLOBAL as region (schema node.id description).
    """
    parts = [node_type, account_id]
    if region is not None:
        parts.append(region)
    if native_id is not None:
        if region is None:
            raise ValueError("native_id 를 쓰려면 region 이 있어야 한다")
        parts.append(native_id)
    return "/".join(parts)


def split_node_id(value: str) -> tuple[str, str, str | None, str | None]:
    """Split Node.id into (type, account_id, region, native_id).

    Return None for omitted region and native_id components. Return
    region as
    None when the region component is "global". Preserve "/" in
    native_id.

    The inverse lives here on purpose. Observation history (history.py) must
    know which (account, region, type) cell a target belongs to, but older
    observation documents only carry the id. Splitting that syntax again in
    another file would let building (node_id) and splitting silently drift
    apart, so both stay in one file and test_model.py checks the round trip
    (build, split, same value).
    """
    parts = value.split("/")
    if len(parts) < 2 or not all(parts):
        raise ValueError(f"노드 id 가 아니다: {value!r}")
    region = parts[2] if len(parts) > 2 else None
    # Global resources carry the literal "global" in the region slot while the
    # node region is null (schema node.id description, ADR 0010). Fold it back
    # to the same value or the round trip breaks.
    if region == GLOBAL:
        region = None
    native_id = "/".join(parts[3:]) if len(parts) > 3 else None
    return parts[0], parts[1], region, native_id


def split_edge_id(value: str) -> tuple[str, str, str, str | None]:
    """Split Edge.id into (type, source, target, disc).

    disc distinguishes relationships between the same resource pair. For
    example, security group references use ingress or egress. Return None
    when disc is omitted.

    Node ids never use `|`, so parsing is unambiguous (the comment at
    `collect.py:354` is that guarantee).
    """
    parts = value.split("|")
    if len(parts) not in (3, 4) or not all(parts[:3]):
        raise ValueError(f"엣지 id 가 아니다: {value!r}")
    return parts[0], parts[1], parts[2], parts[3] if len(parts) == 4 else None


@dataclass(frozen=True, slots=True)
class Reason:
    code: str
    api: str | None = None
    message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "api": self.api, "message": self.message}


@dataclass(frozen=True, slots=True)
class Node:
    id: str
    type: str
    account_id: str
    region: str | None = None
    native_id: str | None = None
    arn: str | None = None
    name: str | None = None
    parent_id: str | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    tags: dict[str, str] = field(default_factory=dict)
    partial: bool = False
    partial_reasons: tuple[Reason, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "id": self.id,
            "type": self.type,
            "account_id": self.account_id,
            "region": self.region,
            "native_id": self.native_id,
            "arn": self.arn,
            "name": self.name,
            "parent_id": self.parent_id,
            "attributes": dict(self.attributes),
            "partial": self.partial,
        }
        if self.tags:
            doc["tags"] = dict(self.tags)
        if self.partial:
            # A partial node always carries reasons (enforced by the schema allOf).
            doc["partial_reasons"] = [r.to_dict() for r in self.partial_reasons]
        return doc


@dataclass(frozen=True, slots=True)
class Edge:
    id: str
    type: str
    source: str
    target: str
    directed: bool = True
    attributes: dict[str, Any] = field(default_factory=dict)
    partial: bool = False
    partial_reasons: tuple[Reason, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "id": self.id,
            "type": self.type,
            "source": self.source,
            "target": self.target,
            "directed": self.directed,
            "attributes": dict(self.attributes),
            "partial": self.partial,
        }
        if self.partial:
            doc["partial_reasons"] = [r.to_dict() for r in self.partial_reasons]
        return doc


@dataclass(frozen=True, slots=True)
class CoverageEntry:
    account_id: str
    region: str | None
    resource_type: str
    status: str
    reason: Reason | None = None
    item_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "region": self.region,
            "resource_type": self.resource_type,
            "status": self.status,
            "reason": self.reason.to_dict() if self.reason else None,
            # Zero and "collection failed" are different facts. Do not turn
            # null into 0.
            "item_count": self.item_count,
        }

    @property
    def sort_key(self) -> tuple[str, str, str]:
        return (self.account_id, self.region or "", self.resource_type)


@dataclass(frozen=True, slots=True)
class Scope:
    account_ids: tuple[str, ...]
    regions: tuple[str, ...]
    resource_types: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_ids": list(self.account_ids),
            "regions": list(self.regions),
            "resource_types": list(self.resource_types),
        }


@dataclass(frozen=True, slots=True)
class Snapshot:
    collected_at: str
    tool_version: str
    scope: Scope
    nodes: tuple[Node, ...]
    edges: tuple[Edge, ...]
    coverage: tuple[CoverageEntry, ...]

    def to_document(self) -> dict[str, Any]:
        """Return a dict that satisfies the schema.

        Array sorting happens only here (invariant 2).
        """
        return {
            "schema_version": SCHEMA_VERSION,
            "run": {
                "collected_at": self.collected_at,
                "tool_version": self.tool_version,
            },
            "scope": self.scope.to_dict(),
            "nodes": [n.to_dict() for n in sorted(self.nodes, key=lambda n: n.id)],
            "edges": [e.to_dict() for e in sorted(self.edges, key=lambda e: e.id)],
            "coverage": [
                c.to_dict() for c in sorted(self.coverage, key=lambda c: c.sort_key)
            ],
        }
