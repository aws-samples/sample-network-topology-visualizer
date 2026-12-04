"""Compare observations, add changes, and limit history age and count.

History is the diff (`changes[]`, `history`) between **two observation documents**,
the previous one and this one. The canon is ADR 0004 **D4** (what counts as a
"change", the two caps) and ADR 0006 **decisions 5, 7, 8, 9, 12, 13**.

**Taking only two documents as input is the design.** It does not call AWS APIs
again and does not read `now()`, so "same snapshot pair -> identical bytes"
(decision 5) is a property of the function. Every time comes from the input: the
`at` of a new change is **this document's `run.observed_at`** (= the time the
change was **seen**, `observation.schema.json:418`), and `baseline_at` is carried
over from the previous document. Only the flow `live <-> up` transition records
the **minute the flow actually stopped or started** in `occurred_at`; that minute
also comes from the document (`evidence.first_flow_at`, `last_flow_at`;
`_occurred_at`).

**Half of this file is about not recording non-changes as changes.** A plain set
diff turns each of the cases below into a configuration or state change. This repo
has hit every one of them in real runs.

| What actually happened | What a naive diff records | Why it is false |
|---|---|---|
| A permission was lost and that type could not be read | N `resource_removed` | `observe` **does not create** entries for unread types (`observe.py:681`, `:613`), so the bytes equal a deletion |
| The layer-2 toggle was turned off (or on) | N `status_changed live->up` | The flow did not stop; we **stopped asking**. The session toggle defaults to +4 hours, so this **always** happens (ADR 0006 §O8) |
| An account, region or **type** was removed from scope (or the engine newly supports a type) | all `resource_removed` (or `resource_added`) | We just did not look there (accounts can grow and shrink in the UI, ADR 0005; the engine version adds types, measured 2026-09-24) |
| A layer-2-only link (endpoint link, LB placement, attachment) had no value this time | `resource_removed` (or `resource_added`) | That row exists **only when measured** (`observe.py:821`); the link is still in the topology. 17 rows on every live on/off and 1-2 rows whenever a flow stopped (measured on the deployed build 2026-09-27) |

**A removed resource cannot be drawn from an id alone** (user feedback
2026-09-27: clicking a history row must draw "how it looked then", but the removed
card's name, container and links are not in the current topology). So a new
`resource_removed` row copies that card and its attached links into `was` from the
**topology the previous observation was drawn on** (`_Shapes`). If that topology
cannot be found, the row is **not shaped but counted** (`unshaped`); a shape taken
from a topology of another time is not "how it looked then". Deleted resource
details always come from the topology paired with the previous observation.

**Cards without state (CloudFront, API Gateway, Elastic IP and others,
`observe.PRESENCE_ONLY_NODES`) have no observation entries.** While only two
observation documents were compared, the appearance or removal of these 8 types
left no history row at all (#133, QA C 2026-10-21). So only when the two
observations are based on **different topologies** do we compare the card lists
of those two topologies (`_presence_rows`, ADR 0006 decision 14). The topologies
are inputs too, so "no AWS calls, same input -> identical bytes" still holds. If
either paired topology cannot be found, nothing is recorded and a warning says so.

So before judging, **we first ask "was that cell read this time and last time?"**.
This applies decision 4's "unknown" -> "broken" order to history: query failures
and scope changes are never treated as resource deletions. The silence of unread
cells does not go into `changes`; it is reported as the **"excluded" count** of
the report. Note: without that count, "a quiet screen because nothing was read"
and "a screen with really no changes" look the same. That is **the same pattern**
as the defect the real account caught in S3 (the fourth number of the layer-2
summary, "unread").
"""

from __future__ import annotations

from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import ceil
from typing import Any

from .model import GLOBAL, split_edge_id, split_node_id
from .observe import (
    EDGE_RESOURCE_FROM_SOURCE,
    EDGE_SOURCE_RESOURCE,
    FLOW_LOG_METRIC,
    FLOW_LOG_ONLY_EDGES,
    METRIC_ONLY_EDGES,
    PRESENCE_ONLY_NODES,
    SCHEMA_VERSION,
)

_DESCRIBE = "describe"
_METRIC = "metric"

# (account, region, type): one cell of coverage. This is the unit of "was that
# target read" (ADR 0006 O10).
Cell = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class HistoryReport:
    """Store counts of entries added or excluded while processing
    history.

    Zero is a value too: without a count, "none happened" cannot be told
    apart from "not counted".

    diffed: Whether the previous observation was compared
    new_rows: Change entries added by this comparison
    carried: Previous history entries retained within the retention
        period
    dropped: Entries removed after the retention period
    collapsed: Entries removed by grouping repeated state changes
    capped: Entries removed to meet the maximum count (max_changes); a
        different cause from dropped, which is outside the window
    unread: Targets not compared because of query failures
    layer_changed: Targets not compared after metric or flow log mode
        changes
    out_of_scope: Targets outside the observations' shared collection
        scope
    unknown_cell: Targets with unknown account, region, or resource type
    unmeasured: Targets with insufficient traffic measurement evidence
    deleting: Targets whose transition to deleting was excluded (user
        decision 2026-10-21, QA C); the only row is one removal when the
        resource leaves the topology
    shaped: Entries with pre-deletion resource details in was
    unshaped: Deletion entries without pre-deletion resource details. Not
        an exclusion, the row stays. Without this count, removed items
        that cannot be drawn would grow silently (the screen can only list
        them as text)
    presence_rows: Resource additions or deletions found by topology
        comparison (cards without state, ADR 0006 decision 14). Already
        included in new_rows; counted separately so that zero can be told
        apart from "the topology changed but could not be compared"
        (presence_unpaired)
    presence_unpaired: Whether unpaired topology prevented structure
        comparison
    warnings: Warnings from comparison and retention
    """

    diffed: bool = False
    new_rows: int = 0
    carried: int = 0
    dropped: int = 0
    collapsed: int = 0
    capped: int = 0
    unread: int = 0
    layer_changed: int = 0
    out_of_scope: int = 0
    unknown_cell: int = 0
    unmeasured: int = 0
    deleting: int = 0
    shaped: int = 0
    unshaped: int = 0
    presence_rows: int = 0
    presence_unpaired: bool = False
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def excluded(self) -> int:
        return (
            self.unread
            + self.layer_changed
            + self.out_of_scope
            + self.unknown_cell
            + self.unmeasured
            + self.deleting
        )


def _at(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


# Publication delay allowance (seconds). Metrics are published a few minutes
# late, so the previous observation may have treated the last few minutes of
# its window as "not there yet". This window must reach back over those
# minutes so there is no gap between two observations. 300 covers the longest
# measured publication delay of 246 seconds (PrivateLink, ADR 0006 O8).
_PUBLISH_ALLOWANCE_SECONDS = 300


def _minute(value: Any) -> str | None:
    """Only validate a time string from the previous document and return it
    unchanged. Drop it if it has no time zone."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if moment.tzinfo is not None else None


def _occurred_at(
    before: dict[str, Any], after: dict[str, Any], before_at: str, after_at: str
) -> str | None:
    """The minute a flow actually stopped or started (user decision
    2026-09-27, ADR 0008 D6). None when unknown.

    - live -> up (stopped) = last_flow_at of the previous document. This
      window has no flow point at all, so any flow after that minute would
      have been seen by this window.
    - up -> live (started) = first_flow_at of this document. The previous
      window had no flow, so there was none before it.

    Both rest on one condition: gap <= this window - publication allowance.
    With a longer gap there is a stretch between the two observations that
    nobody saw, and the last flow of the previous document is only "the last
    minute we saw", not "the minute it stopped"; after a 3-hour gap we would
    record a minute from 3 hours ago as the stop time. With the default
    window and allowance (900 and 300) the limit is 10 minutes, and normal
    5-minute runs are always inside it.

    If either side is partial, do not record it. "No flow" on a row missing
    one series may be under-observation. The transition itself is still
    recorded (existing rule), but pinning the minute would add one more
    claim.
    """
    if (before["status"], after["status"]) == ("live", "up"):
        source, key = before, "last_flow_at"
    elif (before["status"], after["status"]) == ("up", "live"):
        source, key = after, "first_flow_at"
    else:
        return None
    if before.get("partial") or after.get("partial"):
        return None
    window = (after.get("evidence") or {}).get("window_seconds")
    if not isinstance(window, int) or isinstance(window, bool):
        return None
    gap = (_at(after_at) - _at(before_at)).total_seconds()
    if gap > window - _PUBLISH_ALLOWANCE_SECONDS:
        return None
    return _minute((source.get("evidence") or {}).get(key))


def _node_cell(value: str) -> Cell | None:
    """The cell of a node. A global node (DXGW) uses GLOBAL in the region slot
    (2026-10-13).

    The old version treated every region-less id as an account container and
    returned None, so DXGW state changes and VIF -> DXGW lines all fell into
    unknown_cell and left no history row. A global cell is judged by "was
    that type read ok in any region of that account" (_Run.covers; the same
    rule as observe.global_home: the list is the same from any region, ADR
    0010 section 2).
    """
    node_type, account_id, region, native = split_node_id(value)
    if region is None:
        if native is None:
            # Account container: belongs to no cell (and has no state).
            return None
        return account_id, GLOBAL, node_type
    return account_id, region, node_type


def target_cells(target_id: str, target_kind: str) -> tuple[Cell, ...] | None:
    """All cells that had to be read for the target to **appear** in the document.
    The first cell is the target's own place.

    Note: an edge's type is **the response that produced the edge, not its
    endpoints** (the same rule as `observe.EDGE_SOURCE_RESOURCE`; if the two
    diverge, history misjudges "was read"). The place is the source node's
    (account, region), which also matches `observe`'s `place[edge] = place[source]`.

    Note: **an edge is not one cell.** It is the response that produced the edge
    plus **the cells of both end nodes** (overlaps merge: a `route`'s source is a
    route_table, so usually 2 cells). `collect._resolve_edges` (`collect.py:385`)
    draws an edge **only when both end nodes were collected this time**; an
    endpoint that cannot be found stays in the source node's `unresolved`, not as
    an edge. So if only the NAT type is denied, the route_table is read but the
    route to that NAT disappears from the document. A real run caught this
    (2026-09-24, `test_losing_permission_is_not_recorded_as_deletion`): when only
    the edge's producing response was checked, losing the NAT permission was
    listed as **"1 route deleted"**, the exact falsehood this file exists to
    prevent.
    """
    try:
        if target_kind == "node":
            cell = _node_cell(target_id)
            return None if cell is None else (cell,)
        edge_type, source, target, _disc = split_edge_id(target_id)
        source_cell = _node_cell(source)
        target_cell = _node_cell(target)
    except ValueError:
        return None
    if source_cell is None or target_cell is None:
        return None
    if edge_type in EDGE_RESOURCE_FROM_SOURCE:
        # The source node type is itself the response that produced the
        # edge. Use the observe set as is: while only association was
        # hard-coded here, every TGW attachment line fell into "unknown cell"
        # and flow stops and starts left no history row (found 2026-09-27).
        origin = source_cell
    else:
        mapped = EDGE_SOURCE_RESOURCE.get(edge_type)
        if mapped is None:
            return None
        origin = (source_cell[0], source_cell[1], mapped)
    return tuple(dict.fromkeys((origin, source_cell, target_cell)))


def _ok_cells(document: dict[str, Any], layer: str) -> set[Cell]:
    return {
        (row["account_id"], row["region"], row["resource_type"])
        for row in document["coverage"]
        if row.get("layer") == layer and row.get("status") == "ok"
    }


class _Run:
    """Hold only "what was read" from one observation document."""

    def __init__(self, document: dict[str, Any]) -> None:
        self.observed_at: str = document["run"]["observed_at"]
        self.by_id: dict[str, dict[str, Any]] = {
            o["target_id"]: o for o in document["observations"]
        }
        self._ok = _ok_cells(document, _DESCRIBE)
        self.metric_ok = _ok_cells(document, _METRIC)
        # Whether the flow log reader was on (S5). Off = the key is absent
        # (schema layers.flow_log).
        self.flow_log: bool = document["layers"].get("flow_log") is True
        self._reached = {(account, region) for account, region, _t in self._ok}
        self._requested = set(document["scope"]["resource_types"])
        self.pairs = {
            (account, region)
            for account in document["scope"]["account_ids"]
            for region in document["scope"]["regions"]
        }

    def observable(self, cells: tuple[Cell, ...]) -> bool:
        """Return whether collection results permit history comparison.

        Could that run see this target? Every required cell must have been
        read.

        Check coverage success for requested resource types. For
        unrequested types, use other successful queries in the same account
        and region.

        Note: the two branches match `observe`. The 20 re-queried types need
        that type's describe to be `ok` (O10). Types that are not queried (SG,
        NACL, which can only produce `none`) have their existence told by the
        topology once that **place was reached** (the rule at `observe.py:741`).
        Dropping the latter means security group additions never reach history;
        widening the former to the place level turns a denied subnet listing
        into "all subnets gone".
        """
        return all(
            self.covers(cell)
            or (cell[2] not in self._requested and (cell[0], cell[1]) in self._reached)
            for cell in cells
        )

    def covers(self, cell: Cell) -> bool:
        """Return query success for an account, region, and resource
        type.

        For global resources (GLOBAL), success in any region for the same
        account and type is sufficient.
        """
        if cell[1] != GLOBAL:
            return cell in self._ok
        return any(
            (account, kind) == (cell[0], cell[2]) for account, _region, kind in self._ok
        )


def _row(
    at: str,
    kind: str,
    target_id: str,
    target_kind: str,
    before: str | None = None,
    after: str | None = None,
) -> dict[str, Any]:
    # from and to are always written, as null, even for configuration
    # changes. Omitting them would give the same fact two byte forms (the
    # same reason as "always write it, even when false" in the model.py
    # header).
    return {
        "at": at,
        "kind": kind,
        "target_id": target_id,
        "target_kind": target_kind,
        "from": before,
        "to": after,
        "repeat_count": 1,
    }


class _Shapes:
    """Extract the shape of a removed item from one topology document
    (schema change.was).

    Shape = that card object plus every link attached to it (or, when the
    target is a link, that one link). The topology schema shape is copied as
    is, so the screen can redraw it with the same layout function. Parent
    cards are not copied: if the parent was removed too, the parent leaves
    its shape in its own row (the 20 observed types include VPCs and
    subnets, observe.OBSERVED_RESOURCE_TYPES).
    """

    def __init__(self, structure: dict[str, Any]) -> None:
        self.nodes: dict[str, dict[str, Any]] = {}
        self.edges: dict[str, dict[str, Any]] = {}
        for node in structure.get("nodes") or ():
            if isinstance(node, dict) and isinstance(node.get("id"), str):
                self.nodes[node["id"]] = node
        for edge in structure.get("edges") or ():
            if isinstance(edge, dict) and isinstance(edge.get("id"), str):
                self.edges[edge["id"]] = edge
        self.touching: dict[str, list[dict[str, Any]]] = {}
        # Attach in id order (invariant 2): the same two documents give
        # was.edges in byte-identical order.
        for edge_id in sorted(self.edges):
            edge = self.edges[edge_id]
            for end in dict.fromkeys((edge.get("source"), edge.get("target"))):
                if isinstance(end, str):
                    self.touching.setdefault(end, []).append(edge)

    def of(self, target_id: str, target_kind: str) -> dict[str, Any] | None:
        if target_kind == "node":
            node = self.nodes.get(target_id)
            if node is None:
                return None
            return {
                "nodes": [deepcopy(node)],
                "edges": [deepcopy(edge) for edge in self.touching.get(target_id, ())],
            }
        edge = self.edges.get(target_id)
        return None if edge is None else {"nodes": [], "edges": [deepcopy(edge)]}


def _paired_structure(
    previous: dict[str, Any], structures: Sequence[dict[str, Any]]
) -> dict[str, Any] | None:
    """Return the topology document paired with the previous
    observation.

    Compare the observation's run.topology_content_digest with the
    topology's
    run.content_digest. Fall back to collection time if either digest is
    missing. Return None if no document matches.

    The shape of a removed item exists only there. An observation document
    contains only targets present in its topology (dropped in observe.py),
    so every target of the previous observation is certainly in the
    topology of the previous observation. Taking the same id from another
    topology (older or newer) could give a name or links from another time,
    so only the paired topology is used. Pairing prefers the content digest
    (run.topology_content_digest: hourly re-collections with identical
    content are the same pair); if either side has no digest, the
    collection times must match.
    """
    run = previous["run"]
    digest = run.get("topology_content_digest")
    collected = run.get("topology_collected_at")
    for structure in structures:
        srun = structure.get("run") if isinstance(structure, dict) else None
        if not isinstance(srun, dict):
            continue
        theirs = srun.get("content_digest")
        if digest and theirs:
            if theirs == digest:
                return structure
        elif collected is not None and srun.get("collected_at") == collected:
            return structure
    return None


def _same_structure(previous: dict[str, Any], document: dict[str, Any]) -> bool:
    """Were the two observations based on the same topology document? Same
    key as the pairing rule (_paired_structure).

    The digest if both have one, otherwise the collection time. If equal,
    cards without state cannot have changed (the card list comes from the
    same document), so the normal 5-minute run never opens a topology
    document.
    """
    a, b = previous["run"], document["run"]
    da, db = a.get("topology_content_digest"), b.get("topology_content_digest")
    if da and db:
        return bool(da == db)
    return a.get("topology_collected_at") == b.get("topology_collected_at")


class _Drawn:
    """Hold only the list of cards without state and "was that type read"
    from one topology document (ADR 0006 decision 14)."""

    def __init__(self, structure: dict[str, Any]) -> None:
        self.ids: set[str] = {
            node["id"]
            for node in structure.get("nodes") or ()
            if isinstance(node, dict)
            and node.get("type") in PRESENCE_ONLY_NODES
            and isinstance(node.get("id"), str)
        }
        # The region of topology coverage can be null (single-call global
        # services, topology coverage_entry.region).
        self._ok = {
            (row.get("account_id"), row.get("region"), row.get("resource_type"))
            for row in structure.get("coverage") or ()
            if isinstance(row, dict) and row.get("status") == "ok"
        }
        scope = structure.get("scope") or {}
        self.requested = {
            t for t in scope.get("resource_types") or () if isinstance(t, str)
        }

    def covers(self, account: str, region: str, resource_type: str) -> bool:
        """Return query success for an account, region, and resource
        type.

        For global cards, any row of that account is enough (including
        rows whose region is null), the same rule as _Run.covers.
        """
        if region != GLOBAL:
            return (account, region, resource_type) in self._ok
        return any((a, t) == (account, resource_type) for a, _r, t in self._ok)


def _presence_rows(
    before: _Drawn,
    after: _Drawn,
    shared: set[tuple[str, str]],
    shared_accounts: set[str],
    skip: set[str],
    observed_at: str,
) -> tuple[list[dict[str, Any]], int, int]:
    """Appearance and removal of cards without state: the difference of the
    card lists of two topologies. Return (rows, out of scope, unread cells).

    Ask the same questions in the same order as the observation entry
    branch: (1) did both observations look at that place (scope), (2) did
    both topologies ask for that type (on the day the engine newly supports
    a type, every existing card would pour in as "added"), (3) did the
    topology on the missing side read that cell ok (a lost permission is not
    a deletion). If any answer is no, do not write a row but count it; the
    count goes out as "excluded".
    """
    rows: list[dict[str, Any]] = []
    out_of_scope = unread = 0
    for target_id in sorted(before.ids ^ after.ids):
        if target_id in skip:
            # Targets with observation entries were already judged by the
            # branch above (do not write the same row twice).
            continue
        try:
            cell = _node_cell(target_id)
        except ValueError:
            cell = None
        if cell is None:
            # The id in the topology document is broken; the schema check of
            # that document catches it (do not invent anything here).
            continue
        account, region, node_type = cell
        if (
            (account not in shared_accounts)
            if region == GLOBAL
            else ((account, region) not in shared)
        ):
            out_of_scope += 1
            continue
        sources = PRESENCE_ONLY_NODES[node_type]
        asked = {s for s in sources if s in before.requested}
        if not asked or asked != {s for s in sources if s in after.requested}:
            out_of_scope += 1
            continue
        added = target_id in after.ids
        blind = before if added else after
        if not all(blind.covers(account, region, s) for s in sorted(asked)):
            unread += 1
            continue
        rows.append(
            _row(
                observed_at,
                "resource_added" if added else "resource_removed",
                target_id,
                "node",
            )
        )
    return rows, out_of_scope, unread


# Only the nested keys this module indexes directly: (array name, (key,
# expected type) pairs). Keys not listed here must be read with .get(). If you
# add a new row["x"], add it to this table too. Types are listed because the
# code below still crashes when the key exists but the value is shifted
# (measured 2026-09-24, six spots with real account bytes): a string
# repeat_count breaks the sum in _collapse, a non-string kind or target_id
# breaks the final sorted, and unhashable coverage or scope elements break
# set.
_ROW_CONTRACT: tuple[tuple[str, tuple[tuple[str, type], ...]], ...] = (
    ("observations", (("target_id", str), ("target_kind", str), ("status", str))),
    ("coverage", (("account_id", str), ("region", str), ("resource_type", str))),
    (
        "changes",
        (("at", str), ("kind", str), ("target_id", str), ("repeat_count", int)),
    ),
)
_SCOPE_KEYS = ("account_ids", "regions", "resource_types")


def _typed(where: str, value: Any, expected: type) -> str | None:
    """Is the value of that type? bool is not accepted as int; it is not a
    schema integer."""
    if not isinstance(value, expected) or (expected is int and isinstance(value, bool)):
        return f"{where} 가 {expected.__name__} 이 아니다"
    return None


def _shape_refusal(previous: dict[str, Any]) -> str | None:
    """Is the previous document the same major but a different shape?

    Checking only the major promises "same major means readable", but no
    code kept that promise (measured 2026-09-24: deleting just
    scope.resource_types from a 2.x document made apply_history die with a
    KeyError, traceback and rc != 0, the opposite of the "warn and start
    fresh from this observation" that invariant 4 asks for). This is a path
    this repo actually hit, not an assumption: one older output with the
    same 1.0.0 had a two-key scope while other 1.0.0 outputs had three keys,
    so our writer had already changed the shape within one major. It only
    did not crash then because the major was bumped afterwards.

    "Is the key there" is not enough: six spots were reproduced with real
    account bytes (2026-09-24, second round). When value types shift, the
    sum in _collapse, the final sorted, set() and int() crash in turn even
    with every key present. So _ROW_CONTRACT holds (key, type) pairs and the
    scope elements and resolution_seconds are checked too.

    What a person sees: even if an old-format (or hand-edited) file is
    passed as --previous, the periodic batch keeps running and only says
    "history restarts from this observation". The status screen does not
    stop on a Python error.

    Values are never put in the message: warnings go to stderr unmasked and
    could contain account ids or resource ids. Only key paths and row
    numbers are written.
    """
    # layers is read with .get by _Run (was the flow log reader on); if it is
    # not an object it would crash there.
    for key in ("run", "scope", "layers", "history"):
        if not isinstance(previous[key], dict):
            return f"{key} 가 객체가 아니다"
    for key in _SCOPE_KEYS:
        values = previous["scope"].get(key)
        if not isinstance(values, list):
            return f"scope.{key} 가 배열이 아니다"
        for index, value in enumerate(values):
            bad = _typed(f"scope.{key}[{index}]", value, str)
            if bad is not None:
                return bad
    for name, keys in _ROW_CONTRACT:
        rows = previous[name]
        if not isinstance(rows, list):
            return f"{name} 가 배열이 아니다"
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                return f"{name}[{index}] 가 객체가 아니다"
            missing = [key for key, _type in keys if key not in row]
            if missing:
                return f"{name}[{index}] 에 {'·'.join(missing)} 가 없다"
            for key, expected in keys:
                bad = _typed(f"{name}[{index}].{key}", row[key], expected)
                if bad is not None:
                    return bad
    # The resolution competes with the value of this document through max
    # (apply_history), so a non-number would crash that line. Absence is
    # allowed; or 0 handles it.
    resolution = previous["history"].get("resolution_seconds")
    if resolution is not None:
        bad = _typed("history.resolution_seconds", resolution, int)
        if bad is not None:
            return bad
    # Parse every string that goes into _at() here first: the retention
    # window filter (kept) and the truncated calculation use these values as
    # is. The type of changes[].at was already checked by the table above.
    bad = _typed("history.baseline_at", previous["history"].get("baseline_at"), str)
    if bad is not None:
        return bad
    stamps = [("history.baseline_at", previous["history"]["baseline_at"])]
    stamps += [
        (f"changes[{i}].at", row["at"]) for i, row in enumerate(previous["changes"])
    ]
    for name, value in stamps:
        try:
            _at(value)
        except ValueError:
            return f"{name} 이 RFC3339 가 아니다"
    return None


def _refusal(previous: dict[str, Any], observed_at: str) -> str | None:
    """Is the previous document impossible to carry over? Returning a reason
    starts a new baseline.

    Do not die with rc=1 here: the first run of a periodic batch has no
    previous document at all, and dropping the observation of the day
    because one carry-over failed would also stop the status screen
    (invariant 4). Instead tell a person the reason and record
    baseline_at == observed_at so the document says "the record starts
    here".
    """
    version = str(previous.get("schema_version", ""))
    if version.split(".")[0] != SCHEMA_VERSION.split(".")[0]:
        return f"schema_version={version or '없음'} 은 이 엔진이 읽는 계약이 아니다"
    for key in (
        "run",
        "scope",
        "layers",
        "observations",
        "coverage",
        "history",
        "changes",
    ):
        if key not in previous:
            return f"필수 키 {key} 가 없다"
    shape = _shape_refusal(previous)
    if shape is not None:
        return shape
    previous_at = previous["run"].get("observed_at")
    if not isinstance(previous_at, str):
        return "run.observed_at 이 없다"
    try:
        if _at(previous_at) >= _at(observed_at):
            # The same file was given twice, or the order was reversed.
            # Diffing as is would put the time of new changes (at = this
            # observation) before the previous observation, making the list
            # order false.
            return f"이전 관측 시각 {previous_at} 이 이번 관측보다 앞서지 않는다"
    except ValueError:
        return "관측 시각이 RFC3339 가 아니다"
    return None


# The "quiet day" that ends one episode (ADR 0006 decision 13, QA B round 2
# N-04, 2026-10-17). If two state changes of the same target are further apart
# than this, they are not the same episode but separate events on different
# days. It only means something if shorter than the retention window (7 days,
# retention_seconds), since rows outside the window drop anyway. One day is
# chosen so that a batch paused for hours (7 hours measured in QA round 2)
# does not split an episode. This is a folding rule of the engine, not a
# contract: the screen draws rows as received (one target can have several
# folded rows).
FLAP_JOIN_GAP_SECONDS = 86400


def _collapse(
    rows: list[dict[str, Any]], threshold: int
) -> tuple[list[dict[str, Any]], int]:
    """Group repeated state changes for a target into one history entry.

    Merge the repeated episode if it meets threshold or contains an
    already
    grouped entry. Return grouped entries and the number removed.

    Flap deduplication (ADR 0004 D4 cap 1). One episode = consecutive
    changes with no lifetime boundary (added or removed) and no gap over a
    day (_episodes, ADR 0006 decision 13).

    A folded row cannot be undone (the schema has no place for individual
    times; change has additionalProperties: false). So raising the
    threshold can leave already folded rows with a repeat_count smaller
    than the new threshold (the mismatch of decision 9). Changing the
    threshold follows the section 12 procedure, and restarting the baseline
    then is the honest choice.

    A folded row also keeps the start of the episode (ADR 0006 decision 12,
    schema 1.7.0): first_at = the earliest at among folded rows, first_from
    = the from of that row (the state before the episode). Keeping only the
    last from made the screen trace earlier times back with the last from,
    so a VPN flipped an even number of times was drawn as abnormal before
    it (found 2026-10-15 while building a customer demo). If any row with
    an unknown start (folded before 1.7.0) is mixed in, both keys are left
    out: absence means "unknown" (an invented start would falsely claim "it
    was normal then").
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    lifetimes: dict[str, list[str]] = {}
    out: list[dict[str, Any]] = []
    for row in rows:
        if row["kind"] == "status_changed":
            groups.setdefault(row["target_id"], []).append(row)
        else:
            out.append(row)
            # Added and removed are lifetime boundaries of the target (an ALB
            # recreated with the same name gets the same id).
            lifetimes.setdefault(row["target_id"], []).append(row["at"])
    collapsed = 0
    for group in _episodes(groups, lifetimes):
        total = sum(row["repeat_count"] for row in group)
        if total < threshold and all(row["repeat_count"] == 1 for row in group):
            # Up to three times, people want to see the individual times.
            out.extend(group)
            continue
        # Keep the before and after of the last change: "repeated N times,
        # last was down->up" is the sentence a person reads.
        latest = max(group, key=lambda row: (row["at"], row["target_id"]))
        folded = {
            key: value
            for key, value in latest.items()
            if key not in ("first_at", "first_from")
        }
        folded["repeat_count"] = total
        start = _fold_start(group)
        if start is not None:
            folded["first_at"], folded["first_from"] = start
        out.append(folded)
        collapsed += len(group) - 1
    return out, collapsed


def _episodes(
    groups: dict[str, list[dict[str, Any]]], lifetimes: dict[str, list[str]]
) -> list[list[dict[str, Any]]]:
    """Split target state changes into episodes by gaps and presence
    changes. Folding happens only inside one episode (ADR 0006 decision 13).

    Two split points: (1) an added or removed row of the same target lies
    between them (lifetime boundary), (2) the gap between the last at of the
    previous episode and the start of the next row (first_at for a folded
    row, at if unknown) is longer than FLAP_JOIN_GAP_SECONDS.

    What a person hit (QA B round 2 N-04): the new episode of an ALB deleted
    days earlier and recreated with the same name merged with the old row
    (folded before 1.7.0, so without a start) into "8 repeats" = first plus
    second episode, and the start was lost, so comparisons at earlier times
    became "state unknown at that time". Splitting keeps the old row as it
    is and gives the new episode its own start. Measuring the start of a row
    with an unknown start by its at makes the gap longer, so the rule leans
    only toward splitting (a wrong split leaves one extra row; a wrong join
    loses the start). Order is decided by at and the whole row, never by
    input order (invariant 2).
    """
    episodes: list[list[dict[str, Any]]] = []
    for target_id in sorted(groups):
        bounds = lifetimes.get(target_id, [])
        current: list[dict[str, Any]] = []
        for row in sorted(
            groups[target_id],
            key=lambda row: (
                row["at"],
                row["repeat_count"],
                str(row.get("from")),
                str(row.get("to")),
            ),
        ):
            if current:
                end = current[-1]["at"]
                start = row.get("first_at") if row["repeat_count"] > 1 else None
                start = start if isinstance(start, str) else row["at"]
                if any(end < at < row["at"] for at in bounds) or (
                    (_at(start) - _at(end)).total_seconds() > FLAP_JOIN_GAP_SECONDS
                ):
                    episodes.append(current)
                    current = []
            current.append(row)
        episodes.append(current)
    return episodes


def _fold_start(group: list[dict[str, Any]]) -> tuple[str, str] | None:
    """Start of a folded episode (first_at, first_from): the time of the
    earliest row and the state before it. None when unknown.

    A single row (repeat_count == 1) starts at its own at and from. An
    already folded row uses its first_at and first_from. If any row lacks
    both (folded before 1.7.0), the part before it is empty, so the start
    is unknown. min picks by the whole tuple, never by input order
    (invariant 2).
    """
    starts: list[tuple[str, str]] = []
    for row in group:
        if row["repeat_count"] == 1:
            at, before = row["at"], row.get("from")
        else:
            at, before = row.get("first_at"), row.get("first_from")
        if not isinstance(at, str) or not isinstance(before, str):
            return None
        starts.append((at, before))
    return min(starts)


def apply_history(
    document: dict[str, Any],
    previous: dict[str, Any] | None,
    structures: Sequence[dict[str, Any]] = (),
) -> HistoryReport:
    """Update history and changes in an observation and return a report.

    document: Current observation JSON whose history is updated
    previous: Previous observation JSON (skip comparison if absent)
    structures: Topology documents for configuration and pre-deletion
        details

    Fill history and changes of document in place. Without a previous
    document, keep the baseline that build_observation set (this
    observation is the baseline). structures = candidate topology documents
    to find the shape of removed items (this topology and the previous
    one). Only the one paired with the previous observation is used
    (_paired_structure). If empty, removed rows get no was.
    """
    history = document["history"]
    observed_at: str = document["run"]["observed_at"]
    retention: int = history["retention_seconds"]
    threshold: int = history["flap_collapse_threshold"]

    if previous is None:
        return HistoryReport()
    refusal = _refusal(previous, observed_at)
    if refusal is not None:
        return HistoryReport(
            warnings=(f"{refusal} — 이력을 이번 관측부터 새로 시작한다",)
        )

    current, before_run = _Run(document), _Run(previous)
    shared = current.pairs & before_run.pairs
    shared_accounts = {account for account, _region in shared}
    # Types are scope too. A type asked for on only one side is "a place we
    # did not look", not "removed or added" (same module, so _requested is
    # read directly; it must stay next to the place rule so the two do not
    # diverge). Types asked on neither side (SG, NACL) are not in the
    # symmetric difference, so this line does not touch them.
    drifted_types = current._requested ^ before_run._requested
    rows: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    unread = layer_changed = out_of_scope = unknown_cell = unmeasured = deleting = 0

    for target_id in sorted(set(current.by_id) | set(before_run.by_id)):
        after = current.by_id.get(target_id)
        before = before_run.by_id.get(target_id)
        target_kind = (after or before)["target_kind"]
        cells = target_cells(target_id, target_kind)
        if cells is None:
            # A defect on our side (a new type or a mistyped id). Count it
            # instead of letting it pass as "no change".
            unknown_cell += 1
            continue
        if any(
            # A global cell has no region: if the account is in both runs,
            # it is the same place (the list is the same from any region).
            (cell[0] not in shared_accounts)
            if cell[1] == GLOBAL
            else (cell[0], cell[1]) not in shared
            for cell in cells
        ):
            # Ask about the scope difference first: a removed region is "a
            # place we did not look", not "a cell we could not read".
            out_of_scope += 1
            continue
        if any(cell[2] in drifted_types for cell in cells):
            # The most frequent case this blocks is the day the engine newly
            # supports a type (more resource types are planned,
            # product-architecture.md section 11). The previous document has
            # no rows of that type at all, so without this check every
            # existing resource would pour into the list as "added".
            # Measured 2026-09-24 with real account bytes: pushing one type
            # both ways gave 30 rows each (30 resource_added, 30
            # resource_removed) while all four exclusion counters were 0.
            out_of_scope += 1
            continue
        cell = cells[0]
        if before is None or after is None:
            if target_id.split("|")[0] in METRIC_ONLY_EDGES:
                # Note: **a layer-2-only link is not a configuration change candidate.** That
                # row exists only when the metric returned a value (`observe.py:821-822`), so
                # its absence on one side means "no value at that time", not "the link appeared
                # or disappeared". If the link itself really goes away, the owning resource's
                # row (endpoint, LB, attachment) says so. Flow stop/start is also told by that
                # resource row's `live <-> up`.
                # What people saw (measured on the deployed build 2026-09-27): turning live on
                # flooded the list with 17 "appeared" rows, turning it off with 17
                # "disappeared" rows, and every flow stop added 1-2 more.
                if (cell in current.metric_ok) != (cell in before_run.metric_ok):
                    layer_changed += 1
                else:
                    unmeasured += 1
                continue
            if target_id.split("|")[0] in FLOW_LOG_ONLY_EDGES:
                # Flow-log-only links (peering) are the same: that row exists
                # only when a round-trip pair was found (ADR 0008 D4b
                # revision 5-2). Absence on one side means "no round-trip
                # record in that window", not that the peering appeared or
                # disappeared. If the peering itself goes away, the pcx- node
                # row says so.
                if current.flow_log != before_run.flow_log:
                    layer_changed += 1
                else:
                    unmeasured += 1
                continue
            # Configuration change candidate: ask whether the run on the
            # missing side could see it. If not, it is "could not read", not
            # "appeared or disappeared", and coverage already says that.
            blind = before_run if before is None else current
            if not blind.observable(cells):
                unread += 1
                continue
            kind = "resource_added" if before is None else "resource_removed"
            row = _row(observed_at, kind, target_id, target_kind)
            if kind == "resource_removed":
                removed.append(row)
            rows.append(row)
            continue
        if before["status"] == after["status"]:
            continue
        if after.get("deleting") is True:
            # Transitions caused by a deletion are not recorded (user
            # decision 2026-10-21, QA C). A deliberately deleted endpoint
            # left "normal -> not observable" (QA B B-12) and "connection
            # normal -> abnormal" (QA C) before its removal row, and
            # customers read that as an outage. When the resource leaves the
            # topology, the branch above writes one removal row. If it was
            # already abnormal, that row is still in the previous list
            # (carried over); only the new transition made by the deletion
            # is hidden. The reverse (deleting -> failed) does not hit this
            # branch and is recorded.
            deleting += 1
            continue
        if "live" in (before["status"], after["status"]) and (
            (cell in current.metric_ok) != (cell in before_run.metric_ok)
        ):
            # Turning layer 2 on or off shakes every live <-> up. The flow
            # did not change; the question did (the layer 1 verdict stays,
            # invariant 4).
            layer_changed += 1
            continue
        if {before["status"], after["status"]} == {
            "live",
            "up",
        } and FLOW_LOG_METRIC in (
            (before.get("evidence") or {}).get("metric"),
            (after.get("evidence") or {}).get("metric"),
        ):
            # The flow log up means "no round-trip record in this window",
            # not "the flow stopped" (ADR 0008 D4b revision 2 and 5-2).
            # Writing this flip as a row would make history say the "no
            # flow" that step 1 forbids. live <-> down is a layer 1 change,
            # so it does not hit this branch and is recorded.
            if current.flow_log != before_run.flow_log:
                layer_changed += 1
            else:
                unmeasured += 1
            continue
        row = _row(
            observed_at,
            "status_changed",
            target_id,
            target_kind,
            before["status"],
            after["status"],
        )
        occurred = _occurred_at(before, after, before_run.observed_at, observed_at)
        if occurred is not None:
            # at stays "the time seen": it is the sort key and the identity
            # of the screen row. The minute goes beside it.
            row["occurred_at"] = occurred
        rows.append(row)

    # Appearance and removal of cards without state (CloudFront, API Gateway,
    # Elastic IP, ...), ADR 0006 decision 14, #133. They have no observation
    # entries, so the branch above never yields a row for them. Their
    # existence is told by the topology document, so compare the card lists
    # of the two topologies the two observations were drawn on. With the
    # same topology nothing can change, so it is not even opened (the
    # normal 5-minute run, zero cost).
    warnings: list[str] = []
    presence_rows = 0
    presence_unpaired = False
    if not _same_structure(previous, document):
        drawn_before = _paired_structure(previous, structures)
        drawn_after = _paired_structure(document, structures)
        if drawn_before is None or drawn_after is None:
            # Do not invent: comparing with a topology of another time mixes
            # in or drops the changes in between. Say so instead.
            presence_unpaired = True
            warnings.append(
                "구조가 바뀌었는데 두 관측이 그려진 구조 문서를 다 찾지 못했다 — 상태 없는 카드"
                f"({len(PRESENCE_ONLY_NODES)}종 · CloudFront·API Gateway 등)의 생김·없어짐을 이번에는 비교하지 않았다"
            )
        else:
            more, skipped_scope, skipped_unread = _presence_rows(
                _Drawn(drawn_before),
                _Drawn(drawn_after),
                shared,
                shared_accounts,
                set(current.by_id) | set(before_run.by_id),
                observed_at,
            )
            out_of_scope += skipped_scope
            unread += skipped_unread
            presence_rows = len(more)
            rows.extend(more)
            removed.extend(row for row in more if row["kind"] == "resource_removed")

    # Shape of removed items: only on new rows. Carried rows stay as written
    # (their topology is gone, and taking it from the current topology would
    # give the shape of another time).
    shaped = 0
    if removed:
        paired = _paired_structure(previous, structures)
        shapes = _Shapes(paired) if paired is not None else None
        for row in removed:
            was = shapes.of(row["target_id"], row["target_kind"]) if shapes else None
            if was is not None:
                # Absent = "unknown". No `null` (two byte forms for one fact).
                row["was"] = was
                shaped += 1
        if paired is None:
            warnings.append(
                f"직전 관측이 그려진 구조 문서를 못 찾았다 — 없어진 {len(removed)}개를 "
                "모습 없이 적는다(화면은 이름 없이 글자로만 말한다)"
            )

    # Retention window (ADR 0004 D4 cap 2): changes beyond it drop only from
    # the output (snapshots remain).
    horizon = _at(observed_at) - timedelta(seconds=retention)
    kept = [row for row in previous["changes"] if _at(row["at"]) >= horizon]
    combined, collapsed = _collapse(kept + rows, threshold)
    # Sort only here, in one place (invariant 2). The screen re-sorts newest first
    # (`flow.js:4052`).
    ordered = sorted(
        combined, key=lambda row: (row["at"], row["kind"], row["target_id"])
    )
    # Entry count cap (ADR 0006 O4): after the window, after folding. Drop
    # from the front of the sort (the oldest side).
    cap: int = history["max_changes"]
    capped = max(0, len(ordered) - cap)
    document["changes"] = ordered[capped:]

    baseline_at = previous["history"]["baseline_at"]
    history["baseline_at"] = baseline_at
    # The resolution is the coarsest value (max of the requested interval,
    # the actual gap this time, and the previous value). Comparing two files
    # 3 hours apart and still writing 300 would make the screen say "only
    # things that appeared and vanished within 5 minutes are missed", which
    # is false. The previous value is included because the list speaks for
    # the whole span since baseline_at: one 3-hour gap anywhere in it makes
    # the resolution of the whole list 3 hours. Overstating density misleads
    # people, so the value never shrinks.
    gap = ceil((_at(observed_at) - _at(before_run.observed_at)).total_seconds())
    history["resolution_seconds"] = max(
        history["resolution_seconds"],
        int(previous["history"].get("resolution_seconds") or 0),
        gap,
    )
    # The function relation of ADR 0006 O4: "when the record started" and
    # "the record dropped rows" are different facts. Dropping by the cap is
    # carried over: the dropped rows are inside the window, so they are
    # still missing next time.
    history["truncated"] = (
        _at(baseline_at) < horizon
        or capped > 0
        or previous["history"].get("truncated") is True
    )

    return HistoryReport(
        diffed=True,
        new_rows=len(rows),
        carried=len(kept),
        dropped=len(previous["changes"]) - len(kept),
        capped=capped,
        collapsed=collapsed,
        unread=unread,
        layer_changed=layer_changed,
        out_of_scope=out_of_scope,
        unknown_cell=unknown_cell,
        unmeasured=unmeasured,
        deleting=deleting,
        shaped=shaped,
        unshaped=len(removed) - shaped,
        presence_rows=presence_rows,
        presence_unpaired=presence_unpaired,
        warnings=tuple(warnings),
    )
