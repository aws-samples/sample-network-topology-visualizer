"""State tier entry point: a thin Lambda handler invoked by EventBridge (ADR 0004 D2-1, five conditions).

Two things invoke it: the 5-minute schedule, and an S3 event: the page writing
the control key ("wake on press", 2026-10-06) or the structure tier publishing a
new structure pointer ("follow the structure", QA B P3, user decision 2026-10-14).

The handler does only four things (plus returning memory at the end of every
call; see "Memory of a warm container" at the end of the file):

1. Verify the bundle (condition 1): confirm the boto3 and botocore we packaged are
   the ones that were actually imported.
2. Build a time-versioned key (condition 2) from the EventBridge event's `time`,
   not from the wall clock at execution.
3. Run the observation by calling `nettopo observe` on local files only
   (condition 4: the engine knows nothing about S3).
4. Upload the result with `put_object`. Archive keys are never overwritten
   (ADR 0004 D1).

No observation logic lives here. Keeping `s3` and `put_object` out of
`engine/src/` (zero occurrences) is the purpose of condition 4; once that
boundary leaks, the check surface of the read-only engine (invariant 1) spills
outside the engine.

Failures are never turned into quiet successes. A mismatched bundle, an event
without `time`, or a non-zero exit from the observation raises, which sends the
invocation to the DLQ after the two automatic retries. Uploading a half-built
observation document, one that does not say what is missing, would be worse: the
page renders whatever it finds as the current state (invariant 4).
A document cut short by the time safety net (ADR 0011 D12, ADR 0006 O14 "partial
publish", plan §7) is not that half-built document: the engine finished it with
rc 0 inside the contract, and every missing part carries a reason (window
`unread`, layer 1 and layer 2 `coverage` with `error` plus
`timeout`/`nettopo:deadline`), so it is uploaded. A cycle that could not publish
at all (the backstop fired outside the engine, or the steps before the engine
used up the time) does not return normally; it ends with `CycleNotPublished`
(error metric, DLQ).
"""

from __future__ import annotations

import json
import os
import re
import resource
import shutil
import signal
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple

import boto3
import botocore

PACKAGE_ROOT = Path(__file__).resolve().parent
# Written into the zip by the packaging script (`build-state-lambda.sh`). It is a
# fact about the deployed artifact, so it is not a template parameter: a
# parameter someone forgets still deploys, a missing file here does not.
BUNDLED_VERSIONS = PACKAGE_ROOT / "bundled-versions.json"

# The only object the UI writes. Absent means live monitoring was never enabled.
CONTROL_KEY = "control/desired.json"
# Pointer that the structure tier (CodeBuild) overwrites at the end of every
# build, so finding the newest structure costs one GET instead of a listing.
STRUCTURE_LATEST_KEY = "structure-latest.json"
# The structure the pointer referred to before the current one. The structure
# tier copies it aside only when the content actually changed. It is used only to
# record what a deleted resource looked like; without it the history line still
# gets written, just without that detail.
STRUCTURE_PREVIOUS_KEY = "structure-previous.json"
# What the page polls is the previous observation document itself, which is why
# the history input (`--previous`) reads the same key.
STATE_LATEST_KEY = "state-latest.json"
# Utilization carry-over copy (ADR 0011 D13, 2026-12-02): the bytes, unchanged, of
# the last observation document that carried usage. A document from a cycle with
# utilization off carries no usage (engine `observe.build_observation`), so on the
# first cycle after re-enabling it, 1 week, 1 month and 3 months all showed
# "calculating" as if utilization had just been turned on for the first time.
# Written only on an on -> off cycle and read only on the first off -> on cycle
# (`utilization_carry`; zero requests otherwise).
# The page never reads this key (the only read the signing function signs is
# `state-latest.json`), so stale values cannot reach the page while it is off.
# It is not in the key list of the wake rule (`StateWakeRule`), so writing it does
# not wake this function.
UTILIZATION_LATEST_KEY = "state-utilization-latest.json"
STATE_PREFIX = "snapshots/state"
# Archive keys written by the structure tier
# (`snapshots/structure/YYYY/MM/DD/HHMMZ/topology.json`). We search here only
# when the structure paired with the previous observation is neither the current
# pointer nor the copy aside: if the structure changed more than once while live
# monitoring was off, the copy has already been overwritten, and a deleted
# resource would appear in the history with its id but no name.
STRUCTURE_ARCHIVE_PREFIX = "snapshots/structure"
# The timestamp in an archive key comes from the structure tier's post_build wall
# clock (`STAMP="$(date -u …)"` in `stack-a-collector.yaml`), which is later than
# the time collection started (`run.collected_at`, the observation's
# `topology_collected_at`). The key therefore cannot be derived exactly from that
# time: we list the date prefixes around it, take the keys inside
# [collection time floored to the minute, + window] oldest first, and confirm the
# match by content digest.
ARCHIVE_WINDOW = timedelta(hours=2)
ARCHIVE_TRIES = 3
_ARCHIVE_KEY = re.compile(
    r"^snapshots/structure/(\d{4})/(\d{2})/(\d{2})/(\d{2})(\d{2})Z/topology\.json$"
)

# Server-side ceiling applied to the `expiresAt` the browser sends.
MAX_TTL = timedelta(hours=8)
# On a wake-up (a control-key write), skip the run if the previous observation is
# this fresh and was taken with the same layers enabled. While live monitoring is
# on, the page rewrites the same key every 5 minutes to extend its lease. The 6
# minutes matches the page's `LIVE_FRESH_MS`, the age at which it still treats a
# document as current: inside that window the page is already showing the
# document, so running again would show the user the same thing while adding
# metric calls, which cost money.
WAKE_FRESH = timedelta(minutes=6)
WAKE_SOURCE = "aws.s3"
TRIGGER_WORD = {"schedule": "주기", "wake": "깨우기", "structure": "새 구조"}


def _tmp_root() -> Path:
    # A function rather than a constant: resolved at import time, tests would
    # write to the real `/tmp`.
    return Path(os.environ.get("NETTOPO_TMP", "/tmp"))  # noqa: S108


class BundleError(RuntimeError):
    """The bundle is not ours, so the read-only guard is running against a
    botocore we never verified."""


class ScheduleError(RuntimeError):
    """The event carries no timestamp (both the schedule and S3 events provide
    `time`), so no time-versioned key can be built."""


class ObserveError(RuntimeError):
    """The engine exited non-zero, so nothing is uploaded."""


class MissingInputError(RuntimeError):
    """The observation input (a structure snapshot) is missing: the structure
    tier has never completed successfully."""


class CycleNotPublished(RuntimeError):
    """This cycle could not be published: the backstop fired outside the engine,
    or the steps before the engine used up the time (plan §7.2, §7.3).

    It does not return normally: returning would erase the failure from the Lambda
    error metric and the DLQ (see "Failures are never turned into quiet successes"
    in the module docstring; independent review). The async retry is discarded once
    it outlives the 240-second event age and goes to the DLQ
    (`infra/stack-a-collector.yaml` EventInvokeConfig), so the same cycle is never
    rerun only to be cut short again. The previous document stays on the page, and
    if this goes on past 15 minutes the page's "stalled" verdict says so.
    """


# ── Time safety net (plan §7.1-§7.4, ADR 0011 D12) ─────────────────────────────────
# Handler reserve: two publish writes (a 5 MB size-S document) + logs + slack.
# Engine deadline = Lambda remaining time minus this value.
HANDLER_RESERVE_S = 20.0
# If the steps before the engine (S3 downloads, archive structure search) take
# abnormally long and leave the engine less than this, it does not run: a log line
# plus `CycleNotPublished`.
# This is not about a "retry that woke up late": a retry is a new invocation, so
# the remaining time always starts from the timeout (plan §18.1 #5).
MIN_ENGINE_S = 30.0
# Backstop (last resort; the primary mechanism is the engine's cooperative checks)
# = remaining time minus this value. It fires only if the engine has still not
# finished 10 seconds past its own reserve.
BACKSTOP_RESERVE_S = 12.0
# Prefix of the one-line log (the measurement tool reads only this line, plan §7.4).
# It carries no account IDs, ARNs or resource IDs (only counts, seconds and names).
CYCLE_TAG = "NETTOPO_CYCLE"
# Whether this is the container's first invocation (`max_rss_life_mb` is the
# lifetime maximum of the process; a warm container inherits the previous
# invocation's maximum).
_COLD = [True]


def _remaining_s(context: Any) -> float | None:
    get = getattr(context, "get_remaining_time_in_millis", None)
    return None if get is None else get() / 1000.0


def engine_deadline(context: Any) -> float | None:
    """Engine deadline (seconds) = Lambda remaining time minus the handler reserve.
    Without a `context` (local runs, tests) there is no deadline, as before
    (determinism)."""
    remaining = _remaining_s(context)
    return None if remaining is None else remaining - HANDLER_RESERVE_S


def install_args(env: dict[str, str] | Any) -> list[str]:
    """The two install facts (template parameter -> environment variable -> CLI,
    ADR 0011 D8, plan §4 `Install`): inputs to the usage budget.

    Note: when absent (older template) nothing is passed and the engine runs on
    its defaults (240, 2048 = the template defaults). These are not coefficients
    (the coefficients are engine constants).
    """
    out: list[str] = []
    timeout = str(env.get("STATE_TIMEOUT_SECONDS", "") or "")
    memory = str(env.get("STATE_MEMORY_MB", "") or "")
    if timeout:
        out += ["--install-timeout-seconds", timeout]
    if memory:
        out += ["--install-memory-mb", memory]
    return out


@contextmanager
def backstop(seconds: float | None) -> Iterator[bool]:
    """Backstop: after `seconds`, wake a call blocked on the main thread with
    `DeadlineReached` (plan §7.2). It is always disarmed on exit (`finally`): if it
    fired during publishing, the two keys (archive key and pointer) would end up
    out of step. Off the main thread (`ValueError`) it is not armed, only logged,
    and the engine's cooperative checks are all that remain (H5; to be confirmed on
    real Lambda that the Python runtime calls the handler on the main thread)."""
    if seconds is None:
        yield False
        return
    from nettopo.deadline import DeadlineReached

    def _ring(_signum: int, _frame: Any) -> None:
        raise DeadlineReached("백스톱 — 엔진 예비까지 넘겼다")

    try:
        previous = signal.signal(signal.SIGALRM, _ring)
    except ValueError as exc:
        print(f"백스톱을 걸 수 없다({exc}) — 엔진의 협력 검사만으로 돈다")
        yield False
        return
    try:
        signal.setitimer(signal.ITIMER_REAL, max(seconds, 0.001))
        yield True
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _int_or_none(raw: str | None) -> int | None:
    return int(raw) if raw and raw.isdigit() else None


def _max_rss_mb() -> float:
    used = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux (Lambda) reports KB, macOS (local tests) reports bytes
    return round(used / (1024 * 1024) if sys.platform == "darwin" else used / 1024, 1)


def _read_stats(path: Path) -> dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def cycle_line(
    *,
    stamp: str,
    trigger: str,
    layers: dict[str, bool],
    install: dict[str, Any],
    cold: bool,
    started: float | None,
    context: Any,
    stats: dict[str, Any],
    result: str,
    size: int | None = None,
    carry: str | None = None,
) -> str:
    """One `NETTOPO_CYCLE {...}` line (plan §7.4). Without engine stats
    (`--stats-out`; the engine ended before writing them) it carries only what is
    known. It is always exactly one line.

    `carry` = what was done with the utilization carry-over copy
    (`utilization_carry`, ADR 0011 D13); normally `None`."""
    left = _remaining_s(context)
    line: dict[str, Any] = {
        "stamp": stamp,
        "trigger": trigger,
        "layers": layers,
        "level": stats.get("level"),
        "round_cycles": stats.get("round_cycles"),
        "planned_s": stats.get("planned_s"),
        "budget_s": stats.get("budget_s"),
        "monitor_est_s": stats.get("monitor_est_s"),
        "points": stats.get("points"),
        "calls": stats.get("calls"),
        "long_new": stats.get("long_new"),
        "long_total": stats.get("long_total"),
        "pending": stats.get("pending"),
        "over_budget": stats.get("over_budget"),
        "timed_out": stats.get("timed_out"),
        "quota_read": stats.get("quota_read"),
        "quota_pending": stats.get("quota_pending"),
        "cut": stats.get("cut"),
        "phase_s": stats.get("phase_s"),
        "util_cpu_s": stats.get("util_cpu_s"),
        "duration_s": None
        if started is None or left is None
        else round(started - left, 1),
        "left_s": None if left is None else round(left, 1),
        **_memory_fields(),
        "cold": cold,
        "install": install,
        "refresh_unread": stats.get("refresh_unread"),
        "quota_failed": stats.get("quota_failed"),
        "quota_cut": stats.get("quota_cut"),
        "units": stats.get("units"),
        "units_done": stats.get("units_done"),
        "failure": stats.get("failure"),
        "carry": carry,
        "bytes": size,
        "result": result,
    }
    return f"{CYCLE_TAG} " + json.dumps(line, ensure_ascii=False, separators=(",", ":"))


def verify_bundle(
    *,
    package_root: Path,
    recorded: dict[str, str] | None,
    installed: dict[str, str],
    module_paths: dict[str, Path],
    in_lambda: bool,
) -> None:
    """Raise unless the bundle is the one we built.

    Why two version numbers matter this much: `awsguard.py` enforces read-only
    access at runtime by hooking two botocore events
    (`before-parameter-build` and `before-call`). Those event names and their
    ordering are botocore internals, and AWS upgrades the boto3 bundled with the
    Lambda runtime without notice. If the runtime copy wins the import, the hooks
    keep running against a different contract and nothing reports that the guard
    has loosened. So we refuse to run on a bundle we have not verified.

    Locally (`in_lambda=False`) there is no bundle to check, so this function only
    judges inside Lambda; tests should pass `in_lambda=True` to exercise it.
    """
    if not in_lambda:
        return
    if recorded is None:
        raise BundleError(
            f"{BUNDLED_VERSIONS.name} 이 없다 — 이 zip 은 패키징 스크립트가 만든 것이 아니다"
        )
    for name in ("boto3", "botocore"):
        want = recorded.get(name)
        got = installed.get(name)
        if want != got:
            raise BundleError(
                f"{name} 버전이 배포 기록과 다르다: 기록 {want!r} · 임포트된 것 {got!r} "
                "— 런타임 번들이 우리 것을 가렸다"
            )
    for name, path in module_paths.items():
        if not path.is_relative_to(package_root):
            raise BundleError(
                f"{name} 를 zip 밖에서 임포트했다({path}) — 번들이 빠졌다. "
                "런타임 제공 boto3 로는 돌지 않는다"
            )


def stamp_from_event_time(raw: Any) -> tuple[str, datetime]:
    """Build the key from the event time, never from the execution time.

    Asynchronous invocations are retried twice automatically. Keyed by execution
    time, a retry of the same cycle would land on a different key and produce two
    documents both claiming to be the current state, with no way to tell which is
    right. Keyed by event time, retries are idempotent.
    """
    if not isinstance(raw, str) or not raw:
        raise ScheduleError(
            "이벤트에 `time` 이 없다 — 벽시계로 대체하지 않는다(재시도가 멱등하지 않게 된다)"
        )
    text = raw.replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ScheduleError(f"이벤트 `time` 을 읽을 수 없다: {raw!r}") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y/%m/%d/%H%MZ"), moment


class Decision(NamedTuple):
    live: bool
    layer2: bool
    reason: str
    # Utilization is independent of the metric layer: someone who only wants
    # utilization can enable just that.
    utilization: bool = False


def decide(
    control: dict[str, Any] | None,
    *,
    control_modified: datetime | None,
    now: datetime,
) -> Decision:
    """Interpret the control key server-side rather than trusting the browser.

    The ceiling is measured from the control object's `LastModified`. Only the
    browser knows when the user pressed the button, and it can forge that value,
    whereas `LastModified` is written by S3. So however far in the future
    `expiresAt` claims to be, it cannot outlast the last PUT plus 8 hours.
    Extending the lease means writing the key again, which refreshes
    `LastModified`, and that removes the path where a closed tab keeps spending
    money.

    The default is off: if the control key is missing or unreadable, we never lean
    towards the option that costs money.
    """
    if control is None:
        return Decision(
            False, False, f"{CONTROL_KEY} 이 없다 — 실시간이 켜진 적이 없다"
        )
    if control.get("live") is not True:
        return Decision(False, False, "제어 키의 live 가 true 가 아니다")
    raw_expiry = control.get("expiresAt")
    if not isinstance(raw_expiry, str):
        return Decision(
            False, False, "제어 키에 expiresAt 이 없다 — 만료 없는 on 은 받지 않는다"
        )
    try:
        expiry = datetime.fromisoformat(raw_expiry.replace("Z", "+00:00"))
    except ValueError:
        return Decision(False, False, f"expiresAt 을 읽을 수 없다: {raw_expiry!r}")
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    effective = expiry.astimezone(timezone.utc)
    if control_modified is not None:
        ceiling = control_modified.astimezone(timezone.utc) + MAX_TTL
        if effective > ceiling:
            effective = ceiling
    if effective <= now:
        return Decision(
            False,
            False,
            f"만료됐다(유효 만료 {effective.isoformat()} ≤ 이벤트 시각 {now.isoformat()})",
        )
    layer2 = control.get("layer2") is True
    # A missing key means the control object was written by an older page, where
    # choosing the metric layer also turned utilization on. Treating "missing" as
    # "follow the metric layer" keeps those pages working. When the key is
    # present, only an explicit true enables it, because it costs money.
    raw_util = control.get("utilization")
    utilization = layer2 if raw_util is None else raw_util is True
    return Decision(True, layer2, "제어 키가 on · 만료 전", utilization)


def wake_is_redundant(
    previous: dict[str, Any] | None,
    decision: Decision,
    *,
    flow_logs: bool,
    now: datetime,
) -> str | None:
    """Return why a wake-up has nothing to do, or `None` if it should run.

    Nothing to do means the previous observation is within `WAKE_FRESH` and was
    taken with exactly the layers now being requested. If any layer differs (the
    user just enabled utilization, or turned the metric layer off) we run,
    because the point of this rule is to avoid redundant work, not to delay what
    the user just asked for. If the previous document is missing or unreadable we
    also run: when in doubt, favour the user.
    """
    if not isinstance(previous, dict):
        return None
    run = previous.get("run")
    layers = previous.get("layers")
    if not isinstance(run, dict) or not isinstance(layers, dict):
        return None
    raw = run.get("observed_at")
    if not isinstance(raw, str):
        return None
    try:
        observed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=timezone.utc)
    if observed < now - WAKE_FRESH:
        return None
    have = (
        layers.get("metric") is True,
        layers.get("flow_log") is True,
        layers.get("utilization") is True,
    )
    want = (decision.layer2, decision.layer2 and flow_logs, decision.utilization)
    if have != want:
        return None
    return f"직전 관측 {raw} 이 {int(WAKE_FRESH.total_seconds() // 60)}분 안이고 층이 같다(임대 연장 쓰기)"


def event_key(event: dict[str, Any]) -> str | None:
    """The object key from an S3-to-EventBridge "Object Created" event, or `None`
    for any other shape."""
    detail = event.get("detail")
    obj = detail.get("object") if isinstance(detail, dict) else None
    key = obj.get("key") if isinstance(obj, dict) else None
    return key if isinstance(key, str) else None


def pair_moved(
    previous: dict[str, Any] | None, structure: dict[str, Any] | None
) -> str | None:
    """Return why the previous observation does not pair with the current
    structure pointer, or `None` when it does pair (or when we cannot tell).

    Skipping a wake-up on freshness alone breaks this case: the structure has
    just changed, a page on the new structure turns monitoring on, and it
    receives a document describing the old structure, so it sits unpaired until
    the next 5-minute cycle. Pairing uses the same rule as the page: compare the
    content digests (`run.topology_content_digest` against the structure's
    `run.content_digest`) only when both sides have one. If either is missing the
    answer is "unknown", and the skip decision stands.
    """
    if not isinstance(previous, dict) or not isinstance(structure, dict):
        return None
    prun = previous.get("run")
    srun = structure.get("run")
    if not isinstance(prun, dict) or not isinstance(srun, dict):
        return None
    theirs = prun.get("topology_content_digest")
    ours = srun.get("content_digest")
    if (
        not isinstance(theirs, str)
        or not isinstance(ours, str)
        or not theirs
        or not ours
    ):
        return None
    if theirs == ours:
        return None
    return (
        "직전 관측이 지금 구조와 짝이 아니다(내용 지문이 다르다) — 새 구조로 다시 잰다"
    )


def _get_json(
    s3: Any, bucket: str, key: str
) -> tuple[dict[str, Any] | None, datetime | None]:
    """Return `(None, None)` when the key is absent. Other errors are not
    swallowed: turning a permission problem into "not there" would leave the page
    unable to tell "the user switched this off" from "we could not read it"."""
    try:
        response = s3.get_object(Bucket=bucket, Key=key)
    except s3.exceptions.NoSuchKey:
        return None, None
    body = response["Body"].read()
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return None, None
    if not isinstance(parsed, dict):
        return None, None
    return parsed, response.get("LastModified")


def _download(s3: Any, bucket: str, key: str, dest: Path) -> bool:
    try:
        response = s3.get_object(Bucket=bucket, Key=key)
    except s3.exceptions.NoSuchKey:
        return False
    dest.write_bytes(response["Body"].read())
    return True


def _download_optional(s3: Any, bucket: str, key: str, dest: Path) -> bool:
    """An optional input: a denied read must not kill the cycle, only log.

    Why this differs from `_download`: without a required input (the structure,
    or the previous observation) the observation would be wrong, whereas without
    this one the observation is still correct and a deleted resource simply has
    no "before" detail attached. Stopping every 5-minute observation on a stack
    deployed without the newer permission would cost far more than that.
    """
    try:
        return _download(s3, bucket, key, dest)
    except botocore.exceptions.ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "?")
        print(f"선택 입력 {key} 를 못 읽었다({code}) — 없어진 것의 모습 없이 관측한다")
        return False


def structure_pairs(previous: Any, structure: Any) -> bool:
    """Does the previous observation pair with that structure? Same rule as the
    engine's `history._paired_structure`.

    Compare content digests (`run.topology_content_digest` against
    `run.content_digest`) when both sides have one, otherwise compare collection
    times. If this rule drifts from the engine's, the cycles this function skips
    as "already paired" are the ones where the engine finds no pair, and history
    lines lose their "before" detail.
    """
    if not isinstance(previous, dict) or not isinstance(structure, dict):
        return False
    prun = previous.get("run")
    srun = structure.get("run")
    if not isinstance(prun, dict) or not isinstance(srun, dict):
        return False
    digest = prun.get("topology_content_digest")
    theirs = srun.get("content_digest")
    if digest and theirs:
        return bool(digest == theirs)
    collected = prun.get("topology_collected_at")
    return collected is not None and srun.get("collected_at") == collected


def archive_prefixes(collected_at: str) -> list[str]:
    """Date prefixes from that collection time to the end of the window: usually
    one, two when the window crosses midnight."""
    start = _minute_floor(collected_at)
    days = dict.fromkeys(
        t.strftime(f"{STRUCTURE_ARCHIVE_PREFIX}/%Y/%m/%d/")
        for t in (start, start + ARCHIVE_WINDOW)
    )
    return list(days)


def archive_candidates(collected_at: str, keys: list[str]) -> list[str]:
    """Archive keys inside [collection time floored to the minute, + window],
    oldest first so the result is deterministic, at most `ARCHIVE_TRIES` of
    them."""
    start = _minute_floor(collected_at)
    found: list[tuple[datetime, str]] = []
    for key in keys:
        m = _ARCHIVE_KEY.match(key)
        if not m:
            continue
        y, mo, d, hh, mm = (int(x) for x in m.groups())
        at = datetime(y, mo, d, hh, mm, tzinfo=timezone.utc)
        if start <= at <= start + ARCHIVE_WINDOW:
            found.append((at, key))
    return [key for _at, key in sorted(found)][:ARCHIVE_TRIES]


def _minute_floor(raw: str) -> datetime:
    at = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)
    return at.replace(second=0, microsecond=0)


def _archived_structure(
    s3: Any, bucket: str, previous: dict[str, Any], dest: Path
) -> bool:
    """Find the structure paired with the previous observation in the archive and
    write it to `dest`. Return `False` when there is none; the cycle continues
    either way.

    This is an optional input, for the same reason as `_download_optional`:
    without it the observation is still correct, only the "before" detail is
    missing. A downloaded candidate is used only after its digest confirms the
    pairing. Handing over some other structure from inside the window (a manual
    collection, say) merely leaves the engine without a pair today, but the day
    the two rules drift apart it would present names and connections from a
    different moment as "what it looked like then".
    """
    run = previous.get("run")
    collected = run.get("topology_collected_at") if isinstance(run, dict) else None
    if not isinstance(collected, str):
        return False
    try:
        _minute_floor(collected)
    except ValueError:
        return False
    try:
        keys: list[str] = []
        for prefix in archive_prefixes(collected):
            token: str | None = None
            while True:
                extra = {"ContinuationToken": token} if token else {}
                page = s3.list_objects_v2(Bucket=bucket, Prefix=prefix, **extra)
                keys += [o["Key"] for o in page.get("Contents", []) if "Key" in o]
                token = page.get("NextContinuationToken")
                if not page.get("IsTruncated") or not token:
                    break
        for key in archive_candidates(collected, keys):
            doc, _ = _get_json(s3, bucket, key)
            if structure_pairs(previous, doc):
                dest.write_text(json.dumps(doc), encoding="utf-8")
                print(f"직전 관측의 구조를 누적 스냅샷에서 찾았다 — {key}")
                return True
    except botocore.exceptions.ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "?")
        print(f"누적 구조를 못 읽었다({code}) — 없어진 것의 모습 없이 관측한다")
        return False
    print(
        "직전 관측의 구조가 누적 스냅샷에도 없다(창 안 · 지문 불일치) — 없어진 것의 모습 없이 관측한다"
    )
    return False


def _put_new_only(s3: Any, bucket: str, key: str, body: bytes) -> str:
    """Write to an archive key, leaving it alone if something is already there.

    A 412 from the conditional write (`IfNoneMatch="*"`) is not an error: it
    means a retry ended idempotently. This is the counterpart to keying by event
    time, since retries of one cycle aim at the same key and the document that
    landed first wins.
    """
    try:
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=body,
            ContentType="application/json",
            ServerSideEncryption="AES256",
            IfNoneMatch="*",
        )
    except botocore.exceptions.ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in ("PreconditionFailed", "412"):
            return "already-written"
        raise
    return "written"


def _read_local(path: Path) -> Any:
    """Read a downloaded input for the pairing check. Return `None` if it is
    corrupt: the engine makes the same judgement again, so we do not raise."""
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None


def _put(s3: Any, bucket: str, key: str, body: bytes) -> None:
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=body,
        ContentType="application/json",
        ServerSideEncryption="AES256",
    )


def has_utilization(doc: Any) -> bool:
    """Whether the observation document carries usage. The engine sets
    `layers.utilization = true` only on documents with utilization on (documents
    with it off have no such key).

    Same rule as the engine's `nettopo.utilization.has_utilization` (a test pins
    the two together); the handler does not import the engine before running it.
    """
    layers = doc.get("layers") if isinstance(doc, dict) else None
    return isinstance(layers, dict) and layers.get("utilization") is True


def usage_failed(doc: Any) -> bool:
    """Whether the document ended with a failed usage stage
    (`utilization_plan.level = failed`, ADR 0011 D13-2). Such a document does not
    carry the long windows of the rate measurement.

    Same rule as the engine's `nettopo.utilization.usage_failed` (a test pins the
    two together).
    """
    plan = doc.get("utilization_plan") if isinstance(doc, dict) else None
    return isinstance(plan, dict) and plan.get("level") == "failed"


def keep_before_failure(
    s3: Any,
    bucket: str,
    *,
    utilization: bool,
    stats: dict[str, Any],
    previous_doc: Any,
    previous_path: Path,
) -> str | None:
    """Usage-stage failure cycle (ADR 0011 D13-2). When the engine ended with
    `level = failed` and the previous document is a good usage document, write its
    bytes to the copy key before publishing overwrites it. A failed document does
    not carry the long windows of the rate measurement; once it overwrites
    `state-latest.json`, the next cycle has nothing to carry over.

    Runs after the engine, inside the handler reserve (one PUT, only on a failure
    cycle). Skipped if the previous document already failed (the copy keeps the
    last good document). A failure here does not kill the cycle.
    """
    if not utilization or stats.get("level") != "failed":
        return None
    if not has_utilization(previous_doc) or usage_failed(previous_doc):
        return None
    try:
        _put(s3, bucket, UTILIZATION_LATEST_KEY, previous_path.read_bytes())
    except botocore.exceptions.ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "?")
        print(
            f"사용량 이어받기 사본을 못 썼다({code}) — 결함 다음 주기는 1주·1달·3달이 처음부터 찬다"
        )
        return "keep_failed"
    print(
        "사용량 단계 결함 주기 — 마지막 좋은 사용량 문서를 남겼다(다음 주기가 긴 칸을 이어받는다)"
    )
    return "kept"


def utilization_carry(
    s3: Any,
    bucket: str,
    *,
    utilization: bool,
    previous_doc: Any,
    previous_path: Path,
    dest: Path,
) -> tuple[list[str], str | None]:
    """Utilization carry-over (ADR 0011 D13). Returns `(extra engine args, carry
    for the log line)`. In the usual cases (on -> on, off -> off) it makes zero
    requests and returns `([], None)`.

    - **on -> off** (utilization off this cycle, previous document carried usage):
      write those bytes unchanged to the copy key; once this cycle's document
      overwrites `state-latest.json`, the long-window carry-over material is gone.
      Written before the engine (the deadline is measured after this, so it does
      not eat the handler reserve). If the cycle fails to publish, the previous
      document is unchanged and the next cycle just writes the same bytes again.
    - **first off -> on cycle** (utilization on this cycle, previous document has
      no usage or there is no previous document): download the copy and pass it as
      `--utilization-previous`; the engine carries the long windows and limits over
      from it (long windows older than 24 hours are dropped by the engine; the
      history input stays `--previous`).
    - Only a good usage document becomes the copy (D13-2). A document with a failed
      usage stage (`level = failed`) has no long windows, so it does not overwrite
      the copy, and an on cycle whose previous document failed (failure continuing,
      or the first recovered cycle) is passed the copy. Keeping the good previous
      document on a failure cycle is done after the engine by
      `keep_before_failure`.
    - A failure to write or read the copy (older template without permission on
      this key, throttling) does not kill the cycle (optional input, invariant 4):
      one log line plus `carry`, and the cycle runs as before (after re-enabling,
      1 week, 1 month and 3 months fill from scratch).
    """
    good = has_utilization(previous_doc) and not usage_failed(previous_doc)
    if not utilization:
        if not good:
            return [], None
        try:
            _put(s3, bucket, UTILIZATION_LATEST_KEY, previous_path.read_bytes())
        except botocore.exceptions.ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "?")
            print(
                f"사용량 이어받기 사본을 못 썼다({code}) — 다시 켜면 1주·1달·3달이 처음부터 찬다"
            )
            return [], "keep_failed"
        print(
            "사용량을 끈 주기 — 사용량을 실은 마지막 문서를 남겼다(다시 켜면 긴 칸을 이어받는다)"
        )
        return [], "kept"
    if good:
        return [], None
    try:
        found = _download(s3, bucket, UTILIZATION_LATEST_KEY, dest)
    except botocore.exceptions.ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "?")
        print(f"사용량 이어받기 사본을 못 읽었다({code}) — 1주·1달·3달이 처음부터 찬다")
        return [], "read_failed"
    if not found:
        return [], "absent"
    print("사용량을 다시 켠 첫 주기 — 사용량을 실은 마지막 문서에서 긴 칸을 이어받는다")
    return ["--utilization-previous", str(dest)], "used"


def _observe(argv: list[str]) -> int:
    # Called in-process rather than through `subprocess`. A shell would add one
    # more layer of argument quoting rules, which has already bitten us in the
    # structure tier's buildspec, and it would lengthen cold starts.
    from nettopo.cli import main as nettopo_main

    return nettopo_main(argv)


def _handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    # Remaining time when the handler starts (the log line's `duration_s` = start
    # minus end; the handler does not read the clock separately)
    started = _remaining_s(context)
    cold, _COLD[0] = _COLD[0], False
    verify_bundle(
        package_root=PACKAGE_ROOT,
        recorded=json.loads(BUNDLED_VERSIONS.read_text())
        if BUNDLED_VERSIONS.exists()
        else None,
        installed={"boto3": boto3.__version__, "botocore": botocore.__version__},
        module_paths={
            "boto3": Path(boto3.__file__).resolve(),
            "botocore": Path(botocore.__file__).resolve(),
        },
        in_lambda=bool(os.environ.get("AWS_LAMBDA_FUNCTION_NAME")),
    )
    stamp, event_time = stamp_from_event_time(event.get("time"))
    bucket = os.environ["ARTIFACT_BUCKET"]
    role_name = os.environ["MEMBER_ROLE_NAME"]
    # This is the `FlowLogReading` stack parameter verbatim, `DISABLED` by
    # default. Only the exact value `ENABLED` turns it on, because the permission
    # policy is created from the same value: reading anything else as "on" would
    # pile up permission errors every cycle instead.
    flow_logs = os.environ.get("FLOW_LOGS", "DISABLED") == "ENABLED"
    s3 = boto3.client("s3")

    control, modified = _get_json(s3, bucket, CONTROL_KEY)
    decision = decide(control, control_modified=modified, now=event_time)
    if not decision.live:
        # Upload nothing. A document written during a cycle where monitoring is
        # off would still be read by the page as the current state; the page
        # conveys "this is off" from the age of the last document instead.
        print(f"실시간 꺼짐 — {decision.reason} · 주기 {stamp}")
        return {"stamp": stamp, "live": False, "reason": decision.reason}
    # Three ways in: the 5-minute cycle (`schedule`), a control-key write
    # (`wake`), and a new structure pointer (`structure`). A structure-pointer
    # event is never skipped, because the very reason it arrived is that the
    # previous observation now describes an old structure, and a page that has
    # just moved to the new diagram should find the matching state already there.
    trigger = "schedule"
    if event.get("source") == WAKE_SOURCE:
        trigger = "structure" if event_key(event) == STRUCTURE_LATEST_KEY else "wake"
    if trigger == "wake":
        previous_doc, _ = _get_json(s3, bucket, STATE_LATEST_KEY)
        redundant = wake_is_redundant(
            previous_doc, decision, flow_logs=flow_logs, now=event_time
        )
        if redundant is not None:
            # Fresh, same layers, but still run if the document describes an old
            # structure. We only read the structure at the moment we are about to
            # skip (once per 5-minute lease renewal); when we do run, the same key
            # is downloaded below anyway.
            structure_doc, _ = _get_json(s3, bucket, STRUCTURE_LATEST_KEY)
            moved = pair_moved(previous_doc, structure_doc)
            if moved:
                print(f"깨우기 건너뛰지 않음 — {moved} · 주기 {stamp}")
                redundant = None
        if redundant:
            # Upload nothing: the page is already showing that document, and the
            # next observation comes from the 5-minute cycle.
            print(f"깨우기 건너뜀 — {redundant} · 주기 {stamp}")
            return {
                "stamp": stamp,
                "live": True,
                "trigger": trigger,
                "skipped": redundant,
            }

    # `/tmp` on a warm container survives until the next invocation, so each
    # cycle gets its own directory and removes it afterwards. A leftover file
    # from the previous cycle could end up uploaded as the current document.
    workdir = _tmp_root() / f"nettopo-{stamp.replace('/', '-')}"
    if workdir.exists():
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True)
    try:
        topology = workdir / "topology.json"
        if not _download(s3, bucket, STRUCTURE_LATEST_KEY, topology):
            raise MissingInputError(
                f"s3://<bucket>/{STRUCTURE_LATEST_KEY} 가 없다 — 구조 단(CodeBuild)이 한 번도 "
                "성공하지 않았다. 관측은 구조 스냅샷 기준이므로 추측으로 대체하지 않는다"
            )
        out = workdir / "observation.json"
        argv = [
            "observe",
            "--topology",
            str(topology),
            "--out",
            str(out),
            "--role-name",
            role_name,
        ]
        # A member role created with an `ExternalId` only admits callers passing
        # the same value (Stack A's `MemberExternalId`). Empty means send none.
        external_id = os.environ.get("MEMBER_EXTERNAL_ID", "")
        if external_id:
            argv += ["--external-id", external_id]
        if decision.layer2:
            argv.append("--metrics")
            # Flow-log evidence is only judged within the same window as the
            # metric layer; passing it on a cycle without metrics makes the
            # engine reject the run.
            if flow_logs:
                argv.append("--flow-logs")
        if decision.utilization:
            # Utilization (#27, ADR 0011) is enabled separately from the metric
            # layer (observation schema 1.5.0: the engine accepts it without layer 2).
            # Long-window values and the carry-over of service quotas are read from
            # `--previous` below (the previous observation document, or
            # `--utilization-previous` when it has no usage, D13). An older stack
            # without the quota-read permission keeps running against default limits.
            argv.append("--utilization")
        previous_topology = workdir / "previous-topology.json"
        if _download_optional(s3, bucket, STRUCTURE_PREVIOUS_KEY, previous_topology):
            # Optional input. A deletion is usually seen by the 5-minute
            # observation before the hourly structure collection, so the "before"
            # detail is already in `--topology`. This file is needed only when a
            # new structure was collected in between.
            argv += ["--previous-topology", str(previous_topology)]
        previous = workdir / "previous.json"
        prev_doc: Any = None
        if _download(s3, bucket, STATE_LATEST_KEY, previous):
            # History takes exactly one input: the previous observation document.
            # Without it this observation becomes the baseline, which is not an
            # error; on the first cycle the file does not exist yet.
            argv += ["--previous", str(previous)]
            # If the structure paired with the previous observation is neither the
            # current pointer nor the copy aside, pass one more from the archive.
            # When either of those two pairs, we do not even list the bucket, so
            # the usual 5-minute cycle costs nothing extra.
            prev_doc = _read_local(previous)
            have = [_read_local(p) for p in (topology, previous_topology) if p.exists()]
            if isinstance(prev_doc, dict) and not any(
                structure_pairs(prev_doc, d) for d in have
            ):
                archived = workdir / "archived-topology.json"
                if _archived_structure(s3, bucket, prev_doc, archived):
                    argv += ["--previous-topology", str(archived)]
        # Utilization carry-over (ADR 0011 D13): on an on -> off cycle keep the last
        # document that carried usage; on the first off -> on cycle pass it on.
        # This runs before the engine and before the deadline is measured
        # (`engine_deadline` below measures the time left after this download).
        extra, carry = utilization_carry(
            s3,
            bucket,
            utilization=decision.utilization,
            previous_doc=prev_doc,
            previous_path=previous,
            dest=workdir / "utilization-previous.json",
        )
        argv += extra
        # The two install facts (template -> environment variable -> CLI, H10).
        # Absent (older template) means nothing is passed (engine defaults = the
        # template defaults).
        argv += install_args(os.environ)
        stats_path = workdir / "stats.json"
        argv += ["--stats-out", str(stats_path)]
        line = {
            "stamp": stamp,
            "trigger": trigger,
            "layers": {
                "metric": decision.layer2,
                "flow_log": decision.layer2 and flow_logs,
                "utilization": decision.utilization,
            },
            "install": {
                "timeout_s": _int_or_none(os.environ.get("STATE_TIMEOUT_SECONDS")),
                "memory_mb": _int_or_none(os.environ.get("STATE_MEMORY_MB")),
            },
            "cold": cold,
            "started": started,
            "context": context,
            "carry": carry,
        }
        # Time safety net (plan §7.1): deadline = remaining time minus the handler
        # reserve, measured after the S3 downloads, right before the engine
        deadline = engine_deadline(context)
        if deadline is not None and deadline < MIN_ENGINE_S:
            print(cycle_line(**line, stats={}, result="skipped_low_time"))
            raise CycleNotPublished(
                f"engine budget {deadline:.1f} s is under {MIN_ENGINE_S:.0f} s (the steps before the engine used up the time) — "
                f"not run, not published / 엔진 몫이 {deadline:.1f}초 — {MIN_ENGINE_S:.0f}초 미만이라 돌지 않는다(엔진 앞 단계가 시간을 다 썼다) · 올리지 않는다"
            )
        if deadline is not None:
            argv += ["--deadline-seconds", f"{deadline:.1f}"]
        remaining = _remaining_s(context)
        from nettopo.deadline import DeadlineReached

        try:
            with backstop(
                None if remaining is None else remaining - BACKSTOP_RESERVE_S
            ):
                code = _observe(argv)
        except DeadlineReached as exc:
            # The backstop fired outside the engine (layer 1 thread pool, between
            # stages): the engine did not finish (even if a file exists, it is not
            # a finished document). Nothing is uploaded.
            print(cycle_line(**line, stats=_read_stats(stats_path), result="backstop"))
            raise CycleNotPublished(
                "backstop fired outside the engine — this cycle is not published / 백스톱이 엔진 밖으로 나왔다 — 이 주기는 게시하지 않는다"
            ) from exc
        except Exception:
            # The engine ended with an exception (a defect): still leave one line (the measuring tool counts that cycle) and re-raise (error metric, DLQ)
            print(
                cycle_line(
                    **line, stats=_read_stats(stats_path), result="engine_failed"
                )
            )
            raise
        if code != 0:
            print(
                cycle_line(
                    **line, stats=_read_stats(stats_path), result="engine_failed"
                )
            )
            raise ObserveError(f"nettopo observe 가 {code} 로 끝났다 — 올리지 않는다")
        body = out.read_bytes()
        stats = _read_stats(stats_path)
        # Usage-stage failure cycle (ADR 0011 D13-2): before publishing overwrites
        # it, keep the good previous document as the copy (before the work folder
        # is removed; only on a failure cycle)
        line["carry"] = (
            keep_before_failure(
                s3,
                bucket,
                utilization=decision.utilization,
                stats=stats,
                previous_doc=prev_doc,
                previous_path=previous,
            )
            or line["carry"]
        )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    key = f"{STATE_PREFIX}/{stamp}/observation.json"
    written = _put_new_only(s3, bucket, key, body)
    # The pointer the page polls. Byte-for-byte the same as the archive key, so
    # it doubles as the history input (`--previous`).
    _put(s3, bucket, STATE_LATEST_KEY, body)
    print(cycle_line(**line, stats=stats, result=written, size=len(body)))
    print(
        f"관측 {len(body)}바이트 · 키 {key} · {written} · 2층 {'on' if decision.layer2 else 'off'}"
        f" · 흐름 로그 {'on' if decision.layer2 and flow_logs else 'off'}"
        f" · 사용률 {'on' if decision.utilization else 'off'}"
        f" · {TRIGGER_WORD[trigger]}"
    )
    return {
        "stamp": stamp,
        "live": True,
        "trigger": trigger,
        "layer2": decision.layer2,
        "flow_logs": decision.layer2 and flow_logs,
        "utilization": decision.utilization,
        "key": key,
        "result": written,
        "bytes": len(body),
    }


# ── Memory of a warm container (measured 2026-12-02) ────────────────────────────────
# The engine runs inside this process (`_observe`, not a subprocess), so the next
# invocation starts with the allocator still holding memory the previous one used
# and released. Measured (recorded replay, Lambda Python 3.12 image, cycles run
# back to back in one process): resident memory at the end of each invocation grew
# every cycle, and the growth was not live objects. glibc in-use
# (`mallinfo2().uordblks`) and pymalloc in-use blocks stayed flat; only the memory
# glibc holds while free (`fordblks`) and empty slots in pymalloc arenas piled up
# (fragmentation). This matches real Lambda (size L, 1024 MB), where
# `max_rss_life_mb` kept climbing from 579 to 784 MB over 15 cycles.
# So at the end of every invocation we (1) collect the cyclic garbage the call
# left behind (botocore sessions and clients; reference cycles that only a full
# generational GC collection reclaims) and (2) return the free memory glibc holds
# to the OS (`malloc_trim(0)`: every arena, including free regions in the middle
# of the heap).
# This never touches the output bytes; the next invocation just starts from a
# clean heap. If releasing fails, the cycle's result is unchanged (one log line).
# Outside Linux glibc (local Mac, tests) there is no `malloc_trim`; only
# `gc.collect` runs.
# A pymalloc arena (1 MiB) cannot be returned while any live block remains, so
# that share stays (replay S: about 240 MiB of arenas holding 35 MB in use). It
# did not grow over 40 cycles, though: what remains after the fix is a floor that
# does not rise.

# Resident memory when this invocation starts = what a warm container carried over
# from the previous invocation (the one-line log's `rss_start_mb`; on the first
# invocation, only the runtime's share)
_CARRIED_MB: list[float | None] = [None]


def _rss_now_mb() -> float | None:
    """Resident memory right now (MB). Unlike `max_rss_life_mb` (lifetime maximum,
    never goes down) it drops by what was released. Linux only (`/proc`)."""
    try:
        with open("/proc/self/statm", encoding="ascii") as f:
            pages = int(f.read().split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return round(pages * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024), 1)


# ── Low memory headroom warning (user approval 2026-12-02; the measured value was
#    corrected 2026-12-04): if the cycle's peak is 85% or more of the installed
#    memory (`STATE_MEMORY_MB` = stack parameter `StateMemoryMb`), print one extra
#    line. Below that nothing extra is printed. The one-line log always carries
#    `mem_warn` (true/false).
# The peak is `mem_used_mb`, a value that tracks Lambda REPORT's `Max Memory Used`
# (`vm_memory_used_mb` below), not `max_rss_life_mb` (this process's share).
#   Why it was changed (2026-12-04, real Lambda, size L about 4,000 resources,
#   1024 MB, 4 hours and 42 cycles): REPORT peaked at 956 MB (93.4%) while
#   `max_rss_life_mb` peaked at 776 MB (75.8%). That is about 180 MB lower, so the
#   warning never fired once, 70 MB short of the limit. Lambda is a micro VM and
#   REPORT counts the whole sandbox (runtime, extensions and the kernel's share), so
#   process resident memory warns too late. On 2026-12-01 it was off in the same
#   direction too, 784 vs 885.
# Sources (the first one that can be read; the one-line log's `mem_src` says which
# was used):
#   1. `meminfo`: MemTotal - MemAvailable from `/proc/meminfo` (what the whole VM
#      uses, excluding reclaimable page cache), read once at the end of the cycle,
#      plus how far this process has dropped from its peak (`max_rss_life_mb` minus
#      current resident memory) = "the VM's share when this process was at its
#      peak". There is no sampling thread.
#   2. `cgroup`: if 1 is unavailable, the cgroup's kernel peak (`memory.peak` in v2,
#      `memory.max_usage_in_bytes` in v1). Whether Lambda has it needs checking: if
#      present it is always carried in the one-line log's `mem_cg_peak_mb` so it can
#      be compared with REPORT on real Lambda (when 1 is available it is not used for
#      the warning, because page cache is mixed in).
#   3. `rss+180`: if neither can be read (a local Mac, no `/proc`),
#      `max_rss_life_mb` + 180 MB (the difference measured above, the largest gap
#      measured so far).
# It keeps the container's lifetime maximum (`_MEM_USED_LIFE_MB`, the same sense as
# `max_rss_life_mb`). How well 1 matches REPORT has to be checked on real Lambda by
# comparing `mem_used_mb` with REPORT (`mem_total_mb`, the MemTotal the VM sees, is
# carried too).
# Limit: it is a lifetime maximum, so once a warm container crosses the line it
#    warns every cycle. That container did get close to the limit, and a new (cold)
#    container starts counting again.
MEM_WARN_PCT = 85
MEMINFO_PATH = "/proc/meminfo"
CGROUP_PEAK_PATHS = (
    "/sys/fs/cgroup/memory.peak",  # cgroup v2
    "/sys/fs/cgroup/memory/memory.max_usage_in_bytes",  # cgroup v1
)
# Fallback margin for source 3 (MB): from the 2026-12-04 real Lambda measurement,
# REPORT 956 - `max_rss_life_mb` 776 = 180 (on 2026-12-01 it was 885 - 784 = 101)
RSS_MARGIN_MB = 180
# Lifetime maximum of `mem_used_mb` in this container (a cold start begins again at 0)
_MEM_USED_LIFE_MB: list[float] = [0.0]
# Warning sentence decided by this invocation's one-line log (`None` if none). The
# entry point prints it once at the end of the cycle (same verdict as the one-line
# log's `mem_warn`)
_MEM_WARNING: list[str | None] = [None]


def read_meminfo_mb(path: str = MEMINFO_PATH) -> tuple[float, float] | None:
    """`/proc/meminfo` to (used share = MemTotal - MemAvailable, MemTotal) in MB.
    `None` if it cannot be read or either of the two lines is missing."""
    try:
        with open(path, encoding="ascii") as f:
            text = f.read()
    except (OSError, ValueError):
        return None
    kb: dict[str, int] = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if name in ("MemTotal", "MemAvailable") and parts and parts[0].isdigit():
            kb[name] = int(parts[0])
    if "MemTotal" not in kb or "MemAvailable" not in kb or kb["MemTotal"] <= 0:
        return None
    used = max(0, kb["MemTotal"] - kb["MemAvailable"])
    return round(used / 1024, 1), round(kb["MemTotal"] / 1024, 1)


def read_cgroup_peak_mb(paths: tuple[str, ...] = CGROUP_PEAK_PATHS) -> float | None:
    """The cgroup's kernel peak (one line of bytes) in MB, from the first file that
    can be read. `None` if there is none."""
    for path in paths:
        try:
            with open(path, encoding="ascii") as f:
                raw = f.read().strip()
        except (OSError, ValueError):
            continue
        if raw.isdigit() and int(raw) > 0:
            return round(int(raw) / (1024 * 1024), 1)
    return None


def vm_memory_used_mb(
    rss_peak_mb: float,
    rss_now_mb: float | None,
    meminfo: tuple[float, float] | None,
    cgroup_peak_mb: float | None,
) -> tuple[float, str]:
    """This cycle's value that tracks REPORT's `Max Memory Used`, and its source
    (`meminfo`, `cgroup` or `rss+180`): sources 1, 2 and 3 in the header above."""
    if meminfo is not None:
        gap = 0.0 if rss_now_mb is None else max(0.0, rss_peak_mb - rss_now_mb)
        return round(meminfo[0] + gap, 1), "meminfo"
    if cgroup_peak_mb is not None:
        return cgroup_peak_mb, "cgroup"
    return round(rss_peak_mb + RSS_MARGIN_MB, 1), f"rss+{RSS_MARGIN_MB}"


def memory_warning(used_mb: float, limit_mb: int | None) -> str | None:
    """A warning sentence if the peak is `MEM_WARN_PCT`% of the limit or more, else
    `None`. An unknown limit (older template, not a number, 0) gives `None`; it
    never raises."""
    if not limit_mb or limit_mb <= 0:
        return None
    if used_mb * 100 < MEM_WARN_PCT * limit_mb:
        return None
    pct = int(used_mb * 100 // limit_mb)
    return (
        f"Low memory headroom — used {used_mb:.0f} MB of {limit_mb} MB ({pct}%) · consider raising StateMemoryMb"
        f" / 메모리 여유 부족 — 사용 {used_mb:.0f} MB / 한도 {limit_mb} MB({pct}%) · StateMemoryMb 증설 검토"
    )


def _memory_fields() -> dict[str, Any]:
    """Memory fields of the one-line log: the process's lifetime maximum, the VM
    share's lifetime maximum (the value the warning uses) and its source, what this
    invocation carried in, now (before this invocation releases), and the headroom
    warning (above)."""
    peak = _max_rss_mb()
    now = _rss_now_mb()
    meminfo = read_meminfo_mb(MEMINFO_PATH)
    cgroup_peak = read_cgroup_peak_mb(CGROUP_PEAK_PATHS)
    used, source = vm_memory_used_mb(peak, now, meminfo, cgroup_peak)
    _MEM_USED_LIFE_MB[0] = max(_MEM_USED_LIFE_MB[0], used)
    _MEM_WARNING[0] = memory_warning(
        _MEM_USED_LIFE_MB[0], _int_or_none(os.environ.get("STATE_MEMORY_MB"))
    )
    return {
        "max_rss_life_mb": peak,
        "mem_used_mb": _MEM_USED_LIFE_MB[0],
        "mem_src": source,
        "mem_total_mb": None if meminfo is None else meminfo[1],
        "mem_cg_peak_mb": cgroup_peak,
        "rss_start_mb": _CARRIED_MB[0],
        "rss_end_mb": now,
        "mem_warn": _MEM_WARNING[0] is not None,
    }


def _malloc_trim() -> bool:
    """Return the free memory glibc holds to the OS. Outside glibc (Mac, musl)
    return `False` and do nothing."""
    if not sys.platform.startswith("linux"):
        return False
    import ctypes

    try:
        trim = ctypes.CDLL("libc.so.6").malloc_trim
    except (OSError, AttributeError):
        return False
    trim.argtypes = [ctypes.c_size_t]
    trim.restype = ctypes.c_int
    return bool(trim(0))


def release_memory() -> None:
    """End of invocation: collect cyclic garbage (`gc.collect`), then return the
    free memory the allocator holds (`_malloc_trim`).

    The order is the contract: releasing before collecting would not return the
    slots still held by garbage, because they are not free yet."""
    import gc

    gc.collect()
    _malloc_trim()


def handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    """Lambda entry point (`handler.handler`). Runs the cycle (`_handler`) and,
    however it ends (published, off, skipped, exception), releases memory (see
    "Memory of a warm container" above). If releasing fails, the cycle's result
    (return value or exception) is unchanged.
    If the one-line log decided a headroom warning (`mem_warn`), that sentence is
    printed here once. Invocations that did not run the engine (off, skipped) have
    no line and so no warning."""
    _CARRIED_MB[0] = _rss_now_mb()
    _MEM_WARNING[0] = None
    try:
        return _handler(event, context)
    finally:
        if _MEM_WARNING[0]:
            print(_MEM_WARNING[0])
        try:
            release_memory()
        except Exception as exc:  # noqa: BLE001 — releasing memory is best effort (not the success or failure of the cycle)
            print(
                f"메모리 돌려주기 실패({type(exc).__name__}) — 다음 호출은 앞 호출의 빈 칸을 쥔 채 시작한다"
            )
