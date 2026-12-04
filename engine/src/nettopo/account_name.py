"""Read account display names through each account's AWS client.

The diagram labels each account box as "name (masked id)" (user decision
2026-10-28); this module supplies the name.

Omit AccountId from GetAccountInformation to read the calling account's
name. That is why each account is queried with its own session: the hub
uses its read session, a member uses the assumed member role
(cli._SessionCache keeps one session per account, so this adds no extra
assumes). Neither organization management permissions nor the AccountId
argument are used, so a member role never gains a way to ask for the name
of another account.

Denial is a normal path (invariant 4). The developer read permission set
lacks this action (measured AccessDenied 2026-10-28), and so do member roles
deployed before stack B was updated. Therefore:

- The run does not fail. The name is just null and the diagram keeps
  showing the id.
- Name lookups do not mark the network data as partially read: neither
  the node partial flag nor any coverage row is touched. Both paint that
  account and region as "could not confirm" in the renderer (the partial
  failure section of renderer/adapt-core.js), and doubting a VPC that was
  read fine because one name failed would mislead the reader.
- Instead, the account node records the failure in the attributes
  name_unread (a Reason.code value such as access_denied) and
  name_unread_api (the failed API: account:GetAccountInformation, or
  sts:AssumeRole when the session itself could not be created). The raw
  error message is not stored, because the denial text contains the caller
  ARN, which includes the account ID.

ReadOnlyViolation is not caught: it is a bug (same rule as the collect.py
module docstring). A missing or blank name in the response means there is
no name, not a failure: name is null and name_unread is absent.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace

from botocore.exceptions import BotoCoreError, ClientError

from .model import Node, Reason
from .services import base

# The literal service:Action string below is a contract: stack A and B permissions and
# infra/tests/test_stack_template.py read this name.
API = "account:GetAccountInformation"
SERVICE = "account"
# Account Management is a global endpoint signed in us-east-1, so the policy
# statement is also pinned to aws:RequestedRegion = us-east-1.
API_REGION = "us-east-1"


@dataclass(frozen=True, slots=True)
class Read:
    """Store an account name lookup result and its failure reason.

    name: Account name (None if absent or the lookup fails)
    reason: Lookup failure Reason (None on success)

    name and reason are never both set: the name was read, the lookup
    failed, or the name was empty.
    """

    name: str | None = None
    reason: Reason | None = None


def read(
    account_ids: Sequence[str], client_factory: base.ClientFactory
) -> dict[str, Read]:
    """Read account names with per-account sessions and return results
    by ID.

    account_ids: Account IDs whose names to read
    client_factory: Function that creates Account clients by account and
        region

    Call GetAccountInformation without AccountId to query the session's
    own
    account. Record lookup failures in Read.reason.

    Calls run once per account, sequentially in scope order (call count =
    account count). Results are keyed by account ID, so nothing depends on
    order.
    """
    out: dict[str, Read] = {}
    for account_id in dict.fromkeys(account_ids):
        try:
            client = client_factory(account_id, API_REGION, SERVICE)
        except (ClientError, BotoCoreError) as exc:
            # Entering the member role failed, so the failed API is
            # sts:AssumeRole (same rule as step 1 of collect._fetch).
            operation = getattr(exc, "operation_name", None)
            out[account_id] = Read(
                reason=base.classify(
                    exc, f"sts:{operation}" if operation else "nettopo:client_factory"
                )[1]
            )
            continue
        try:
            got = client.get_account_information()
        except (ClientError, BotoCoreError) as exc:
            out[account_id] = Read(reason=base.classify(exc, API)[1])
            continue
        name = got.get("AccountName")
        out[account_id] = Read(
            name=(name.strip() or None) if isinstance(name, str) else None
        )
    return out


def apply(nodes: Iterable[Node], names: dict[str, Read]) -> list[Node]:
    """Return nodes with account name lookup results applied.

    nodes: Resources, including account nodes
    names: Name lookup results by account ID

    Record failures in the account node's attributes.name_unread and
    name_unread_api. Other nodes and the partial flag stay unchanged (see
    the module docstring).
    """
    out: list[Node] = []
    for node in nodes:
        got = names.get(node.account_id) if node.type == "account" else None
        if got is None:
            out.append(node)
        elif got.reason is not None:
            out.append(
                replace(
                    node,
                    attributes={
                        **node.attributes,
                        "name_unread": got.reason.code,
                        "name_unread_api": got.reason.api,
                    },
                )
            )
        else:
            out.append(replace(node, name=got.name))
    return out
