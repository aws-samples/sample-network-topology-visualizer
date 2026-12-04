"""Convert collected data to JSON and calculate comparison SHA-256
hashes.

Store the content digest in topology JSON at run.content_digest. The
renderer uses it to check that observations match the current topology.
cli.py prints the collection comparison hash to the terminal.

Invariant 2 (determinism): this file is the only place that produces
output bytes. run.collected_at is the single wall-clock exception, so the
hash that compares two runs excludes that field
(digest_excluding_collected_at).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .model import Snapshot

# Use a fixed value to exclude collection time from comparisons.
# Replace the value instead of deleting the key: if the key disappeared, an
# output that never wrote the field and an output that differs only in time
# would hash the same.
_FIXED_TIME = "<collected_at>"


def to_json(snapshot: Snapshot) -> str:
    """Return a topology JSON string with its content digest."""
    document = snapshot.to_document()
    document["run"]["content_digest"] = content_digest(document)
    return dumps(document)


def dumps(document: dict[str, Any]) -> str:
    """Return JSON with sorted keys and two-space indentation.

    sort_keys removes any dependence on dict insertion order.
    ensure_ascii=False keeps non-ASCII values as they are.
    """
    return json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def digest(text: str) -> str:
    """Return the SHA-256 hash of UTF-8 text as a hexadecimal string."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(value: Any) -> str:
    """Return JSON with sorted keys and no separator whitespace.

    Keep exactly one canonical form. If the two digests (the determinism
    check and the structure pairing) each carried their own rules, a rule
    added to only one side would make test_determinism and the pairing
    digest silently diverge.
    """
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest_excluding_collected_at(text: str) -> str:
    """Return a whole-topology comparison hash excluding collection
    time.

    Replace run.collected_at with a fixed value before hashing the
    entire
    JSON document. Include scope and coverage in the comparison.
    json.loads already returns a new object, so the caller data is not
    touched and no copy is needed.
    """
    document = json.loads(text)
    if "run" in document and isinstance(document["run"], dict):
        document["run"]["collected_at"] = _FIXED_TIME
    return digest(_canonical(document))


def content_digest(document: dict[str, Any]) -> str:
    """Calculate the content digest of resource configuration and links.

    Hash schema_version, run.tool_version, nodes, and edges. Exclude
    collection
    time, scope, and coverage. Equal included fields produce the same
    digest
    even when collection time or coverage differs.

    The observation document names the structure it was built against with
    this value (run.topology_content_digest). Pairing by time alone breaks on
    every hourly re-collection with identical content. Measured 2026-09-27
    in the dev account: four consecutive collections were byte-identical
    outside run, yet the screen refused to overlay at minute 34 of every
    hour, so anyone with live monitoring on had to download the file again
    each hour.

    coverage (what was read) and scope (what was asked for) are left out
    (review 2026-09-28): when one hourly re-collection hits throttling or
    AccessDenied on an empty resource type (the normal path of invariant 4),
    the cards and lines stay the same, but the digest would change. The
    screen then reported the failure as "the configuration changed, download
    again" and structure-previous.json was rotated one extra time. The
    pairing only guards whether the target ids of the observation still land
    on the cards and lines of this picture, and that is decided by cards and
    lines alone. A run that could not read something and so lost a card
    still gets a different digest, because the picture really differs (the
    screen text does not claim a cause).

    tool_version is included: even for the same account, a different tool
    version is not assumed to produce the same structure.
    """
    run = document.get("run")
    content = {
        "schema_version": document.get("schema_version"),
        "tool_version": run.get("tool_version") if isinstance(run, dict) else None,
        "nodes": document.get("nodes"),
        "edges": document.get("edges"),
    }
    canonical = _canonical(content)
    return "sha256:" + digest(canonical)
