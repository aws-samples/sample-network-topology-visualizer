"""Create AWS sessions and clients with read-only API checks.

Check operation names at before-parameter-build and before-call events.
Allow only resource APIs starting with Describe, Get, List, or Search.
Resolve and refresh credentials in a separate session. Allow only
AssumeRole on the dedicated STS client.

Invariant 1: this module is the runtime enforcement point of the read-only
engine and the only place that creates clients. Calling boto3.client,
boto3.Session or BaseClient directly elsewhere would create an unguarded
client, so the AST check in tests/test_readonly.py forbids it.

Three design reasons:

1. Hook the session, not each client. Per-client hooks get lost on the
   paginator and client re-creation paths. Note that boto3.Session has no
   .events attribute; only the botocore session does.
2. before-call alone is not enough. The presign path
   (generate_presigned_url) sends no request, so it never fires before-call
   and only fires before-parameter-build. The same hook is registered on
   both events, and tests/test_readonly.py::test_presigned_write_is_blocked
   measures this instead of assuming it.
3. The allowlist is verb prefixes only, with no per-service exception list,
   because exception lists are where holes appear. sts:AssumeRole is allowed
   only in the separate assume_only_client() session, and the target account
   session obtained through it inherits the read-only hook unchanged.
"""

from __future__ import annotations

import weakref
from datetime import datetime, timezone
from typing import Any

import boto3
import botocore.session
from botocore.config import Config
from botocore.parsers import ResponseParserFactory
from botocore.utils import parse_timestamp

from . import __version__

# Allow resource API operations only with these prefixes.
READ_VERBS = ("Describe", "Get", "List", "Search")

# Allow AssumeRole only in a separate STS session. This is the one explicit
# exception to invariant 1; it is not part of the global allowlist.
ASSUME_ONLY_OPERATIONS = frozenset({"AssumeRole"})

_GUARD_EVENTS = ("before-parameter-build", "before-call")

# boto3 session created by this module -> the (guarded) botocore session under it. To avoid
# touching boto3's private `Session._session`, the creator keeps the pair (weak keys: when the
# session is dropped the pair goes too). Used by the fast timestamp parser of the metrics
# client (below).
_BOTOCORE_OF: weakref.WeakKeyDictionary[boto3.Session, Any] = (
    weakref.WeakKeyDictionary()
)
_RESPONSE_PARSERS = "response_parser_factory"


class ReadOnlyViolation(RuntimeError):
    """A resource API call violated the read-only allowlist.

    Fail-closed: never swallow this exception.
    """


def default_config() -> Config:
    """Return boto3 client settings with standard retries and the tool
    version.
    """
    return Config(
        retries={"max_attempts": 5, "mode": "standard"},
        user_agent_extra=f"nettopo/{__version__}",
    )


# Client configuration for the state function only (plan §3.5, §6.4, ADR 0011 D12; changed
# in M1). Only runs that received a deadline use it. The layer-1 pair batch runs in a thread
# pool, so the backstop cannot cut it (see the `deadline.DeadlineReached` header). This bounds
# the worst case of one worker call running past the deadline (connect 5 s, read 20 s,
# 3 attempts; the default is 5 attempts and botocore's default timeout is 60 s).
# Note: the structure build (`nettopo collect`) and the local CLI keep `default_config`.
STATE_CONNECT_TIMEOUT_S = 5
STATE_READ_TIMEOUT_S = 20
STATE_MAX_ATTEMPTS = 3


def state_function_config() -> Config:
    return Config(
        connect_timeout=STATE_CONNECT_TIMEOUT_S,
        read_timeout=STATE_READ_TIMEOUT_S,
        retries={"max_attempts": STATE_MAX_ATTEMPTS, "mode": "standard"},
        user_agent_extra=f"nettopo/{__version__}",
    )


def is_read_only(operation: str) -> bool:
    """Check whether an API operation starts with a READ_VERBS prefix.

    operation: AWS API operation name (for example, DescribeVpcs)

    This checks operation names, not IAM permissions.
    """
    return operation.startswith(READ_VERBS)


def _utc_timestamp(value: Any) -> Any:
    """Fast timestamp parser for metrics responses. A number (epoch seconds, as a
    JSON number or CBOR tag 1) becomes a UTC datetime directly; anything else
    goes to the botocore default.

    The botocore default (`botocore.utils.parse_timestamp`) builds a new
    `tzlocal()` for every timestamp, which is a large share of CPU usage across
    millions of 1-minute points (plan §1.2). The instant is the same: default =
    `fromtimestamp(v, tzlocal())`, here = `fromtimestamp(v, UTC)`, and the engine
    converts to UTC anyway (`metrics._stamp`). Out-of-range numbers fall through
    to the default so they take the same exception and fallback path.
    """
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, timezone.utc)
        except (OverflowError, OSError, ValueError):
            pass
    return parse_timestamp(value)


def _utc_parsers() -> ResponseParserFactory:
    factory = ResponseParserFactory()
    factory.set_parser_defaults(timestamp_parser=_utc_timestamp)
    return factory


def _operation_name(model: Any, event_name: str) -> str:
    name = getattr(model, "name", None)
    if name:
        return str(name)
    # The last segment of the event name is the operation (fallback for the
    # path without a model).
    return event_name.rsplit(".", 1)[-1]


def _deny_writes(model: Any = None, event_name: str = "", **_: Any) -> None:
    operation = _operation_name(model, event_name)
    if not is_read_only(operation):
        raise ReadOnlyViolation(
            f"읽기 전용 엔진이 {operation} 를 호출하려 했다 — "
            f"허용 verb 는 {', '.join(READ_VERBS)} 뿐이다(불변식 ①)."
        )


def _deny_all_but_assume_role(
    model: Any = None, event_name: str = "", **_: Any
) -> None:
    operation = _operation_name(model, event_name)
    if operation not in ASSUME_ONLY_OPERATIONS:
        raise ReadOnlyViolation(
            f"assume 전용 클라이언트가 {operation} 를 호출하려 했다 — "
            "이 클라이언트에는 AssumeRole 만 허용된다."
        )


def _no_head_bucket_redirect(
    request_dict: Any = None, response: Any = None, **_: Any
) -> None:
    """Limit S3 redirect retries to prevent an additional HeadBucket
    call.

    Keep normal redirect handling when the response includes a region.
    Otherwise, skip HeadBucket so the original API error reaches the
    caller.

    The botocore redirector (botocore.utils.S3RegionRedirectorv2,
    get_bucket_region) looks for the new region on a wrong-region response
    (301 and similar) first in the x-amz-bucket-region header, then in the
    Region field of the error body. When both are missing it calls
    head_bucket by itself. The guard is right to block that call
    (invariant 1), but the ReadOnlyViolation then escapes the reader and one
    unreadable log turns into the death of the whole run (invariant 4;
    reproduced with real botocore 2026-09-30). So for responses with no
    region hint this marks the redirect as already done, the original error
    surfaces as a ClientError, and the caller records it as unread. When a
    hint exists nothing is touched, since the redirect is a read path.
    tests/test_readonly.py::test_s3_redirect_never_calls_head_bucket measures
    this against real botocore.
    """
    if response is None or not isinstance(request_dict, dict):
        return
    parsed = response[1] or {}
    headers = parsed.get("ResponseMetadata", {}).get("HTTPHeaders", {})
    if "x-amz-bucket-region" in headers or parsed.get("Error", {}).get("Region"):
        return
    redirect = request_dict.get("context", {}).get("s3_redirect")
    if isinstance(redirect, dict):
        redirect["redirected"] = True


def _credential_source(
    profile_name: str | None = None, region_name: str | None = None
) -> Any:
    """Resolve and refresh credentials outside the resource API guard.

    Allow the APIs needed for SSO token refresh and role-based
    credential
    resolution. Reuse this session's credential providers in the
    read-only
    resource session.

    The auth flow itself does not use read verbs. Measured 2026-09-14 with a
    read-only IdC profile:

    - An IdC/SSO profile calls sso-oidc:CreateToken when it refreshes the
      cached token, and the guard killed the collection on CreateToken.
    - Role credentials call sso:GetRoleCredentials and a role-chaining
      profile calls sts:AssumeRole. In the assume-only session only the
      latter passed, so the former was blocked.

    The guard protects resource APIs of the target account, not the path by
    which the tool obtains its own credentials. So only credential
    resolution is done by this session, and service clients are never
    created here. That rule is what keeps this exception narrow.
    """
    session = botocore.session.get_session()
    if profile_name:
        session.set_config_variable("profile", profile_name)
    if region_name:
        session.set_config_variable("region", region_name)
    return session


def _guarded_botocore_session(
    handler: Any, profile_name: str | None = None, region_name: str | None = None
) -> Any:
    session = botocore.session.get_session()
    if profile_name:
        session.set_config_variable("profile", profile_name)
    for event in _GUARD_EVENTS:
        session.register(event, handler)
    # Must run before the redirector: a client copies the session handlers
    # and only then attaches the redirector.
    session.get_component("event_emitter").register_first(
        "needs-retry.s3", _no_head_bucket_redirect
    )
    # Credential resolution and refresh are done by a provider outside the
    # guard (see _credential_source). The whole provider is handed over, so
    # refreshes during a long run take the same path.
    session.register_component(
        "credential_provider",
        _credential_source(profile_name, region_name).get_component(
            "credential_provider"
        ),
    )
    return session


def read_only_session(
    *, profile_name: str | None = None, region_name: str | None = None
) -> boto3.Session:
    """Return a boto3.Session with read-only API checks.

    Every client on the collection path comes from here.
    """
    botocore_session = _guarded_botocore_session(
        _deny_writes, profile_name, region_name
    )
    session = boto3.Session(botocore_session=botocore_session, region_name=region_name)
    _BOTOCORE_OF[session] = botocore_session
    return session


def read_only_client(
    service: str,
    *,
    session: boto3.Session | None = None,
    profile_name: str | None = None,
    region_name: str | None = None,
    endpoint_url: str | None = None,
    config: Config | None = None,
    utc_timestamps: bool = False,
) -> Any:
    """Create a boto3 service client from the specified session.

    service: boto3 service name (for example, ec2)
    session: Session to use (create a guarded session if omitted)
    profile_name: AWS profile for a new session
    region_name: Client region
    endpoint_url: API endpoint for the client
    config: Client configuration (use default_config() if omitted)
    utc_timestamps: Give only this one client the fast timestamp parser
        (`_utc_timestamp`). Used for the metrics (`cloudwatch`) client.

    Use a supplied session as-is. Its read-only API checks must already be
    installed.

    botocore picks up the session component `response_parser_factory` once when
    it creates a client and hands it to the endpoint (`Session.create_client`).
    So we swap that component only while creating the client and restore it in
    **`finally`**. If it were not restored, the fast parser would leak into the
    layer-1, source and flow-log clients created later from the same session
    (structure document bytes may depend on the timezone of datetime objects in
    places, so we do not widen its use). Warning: do not create clients on the
    same session concurrently (a client created while the component is swapped
    gets the fast parser; `cli._SessionCache` creates clients inside its lock). The guard hook is
    registered on session events and is unaffected by the component swap
    (invariant 1 still holds). For a session this module did not create, the
    default parser is used (no pair is registered; same result, only slower).
    """
    session = session or read_only_session(
        profile_name=profile_name, region_name=region_name
    )
    kwargs: dict[str, Any] = {
        "region_name": region_name,
        "endpoint_url": endpoint_url,
        "config": config or default_config(),
    }
    botocore_session = _BOTOCORE_OF.get(session) if utc_timestamps else None
    if botocore_session is None:
        return session.client(service, **kwargs)
    original = botocore_session.get_component(_RESPONSE_PARSERS)
    botocore_session.register_component(_RESPONSE_PARSERS, _utc_parsers())
    try:
        client = session.client(service, **kwargs)
    finally:
        botocore_session.register_component(_RESPONSE_PARSERS, original)
    return client


def _set_credentials(botocore_session: Any, credentials: dict[str, str]) -> None:
    botocore_session.set_credentials(
        credentials["AccessKeyId"],
        credentials["SecretAccessKey"],
        credentials.get("SessionToken"),
    )


def session_from_credentials(
    credentials: dict[str, str], *, region_name: str | None = None
) -> boto3.Session:
    """Return a read-only boto3.Session using the supplied credentials.

    Used for temporary credentials received from AssumeRole.
    """
    botocore_session = _guarded_botocore_session(_deny_writes)
    _set_credentials(botocore_session, credentials)
    session = boto3.Session(botocore_session=botocore_session, region_name=region_name)
    _BOTOCORE_OF[session] = botocore_session
    return session


def assume_only_client(
    *,
    profile_name: str | None = None,
    region_name: str | None = None,
    endpoint_url: str | None = None,
    config: Config | None = None,
) -> Any:
    """Create an STS client that allows only AssumeRole.

    This is the only exception to invariant 1. Credential resolution does
    not pass through this hook (see _credential_source).
    """
    botocore_session = _guarded_botocore_session(
        _deny_all_but_assume_role, profile_name, region_name
    )
    session = boto3.Session(botocore_session=botocore_session, region_name=region_name)
    return session.client(
        "sts",
        region_name=region_name,
        endpoint_url=endpoint_url,
        config=config or default_config(),
    )


def assume_role_session(
    *,
    role_arn: str,
    session_name: str,
    region_name: str,
    profile_name: str | None = None,
    duration_seconds: int = 3600,
    external_id: str | None = None,
    config: Config | None = None,
) -> boto3.Session:
    """Enter another account. The session built from the returned
    credentials is read-only again.

    `external_id`: pass only when the member role (stack B `ExternalId`) puts an
    `sts:ExternalId` condition on its trust policy. When empty, the argument is
    not sent at all, so roles without the condition are entered exactly as
    before.
    `config`: client configuration for that AssumeRole call (the state function
    uses `state_function_config`; `default_config` when omitted).
    """
    sts = assume_only_client(
        profile_name=profile_name, region_name=region_name, config=config
    )
    extra = {"ExternalId": external_id} if external_id else {}
    response = sts.assume_role(
        RoleArn=role_arn,
        RoleSessionName=session_name,
        DurationSeconds=duration_seconds,
        **extra,
    )
    return session_from_credentials(response["Credentials"], region_name=region_name)
