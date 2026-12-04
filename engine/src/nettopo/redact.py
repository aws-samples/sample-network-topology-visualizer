"""Pre-publish mask: removes uncollected account numbers and human session names from the
observation document (ADR 0006 O15, user approved 2026-12-02).

Note: why mask in the engine. Anyone who has the page link can fetch the observation document
(`state-latest.json`) AS A FILE through the signed URL. Masking in the renderer only hides it on
screen; the file still has it. So it is masked in ONE place right before the document is written
(`cli._run_observe`, after history). CLI `observe` and the state function (which calls the same
`nettopo observe`, `infra/state-lambda/handler.py`) pass through the same point.

Rules (canonical = ADR 0006 O15):
- **Account number** = 12 digits not preceded by a letter, digit, underscore or hyphen and not
  followed by a letter, digit or underscore. Same rule as the renderer's `maskForeign`
  (`ACCT_RE` in `renderer/adapt-core.js`): 12 digits after a hyphen are the last group of a UUID
  (DX gateway id, etc.), not an account number.
- **Fixed form "first4...last4"**, no collision avoidance. The same number becomes the same text in
  every cycle, so carried-over history lines and carried-over quota reasons are byte-stable
  (invariant 2). Masked text has no 12-digit run, so masking again gives the same result
  (idempotent); lines carried over from old documents are cleaned on every publish.
- Numbers kept = the document's `scope.account_ids` (collected accounts). Without a scope,
  everything is masked (fail-closed).
- **Session name** (also masked earlier at the collect stage in `classify`, for the structure
  document and HTML) = `assumed-role/<role>/<session>`, `federated-user/<name>`,
  `user/<path/name>`, `AROA...:<session>` in AWS error sentences. The role name is kept (where a
  person fixes permissions); only session and user names become "...".
- Every string **value and key**. Numeric values are untouched. The schema shape is unchanged.

Logs (`cli` stderr) use the same function with no numbers kept (empty `keep`), masking everything.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Set
from typing import Any

# Same rule as the renderer's `ACCT_RE` = /(?<![0-9A-Za-z_-])\d{12}(?![0-9A-Za-z_])/g
# (JS `\d` = ASCII digits -> [0-9] here).
ACCOUNT_IN_TEXT = re.compile(r"(?<![0-9A-Za-z_-])[0-9]{12}(?![0-9A-Za-z_])")

# IAM name characters = [\w+=,.@-]; `.` and `,` are excluded from the last character (so a
# sentence-ending period or comma is not eaten as part of the name).
_NAME = r"[\w+=,.@-]*[\w+=@-]"
SESSION_IN_TEXT = re.compile(
    rf"(:assumed-role/[\w+=,.@-]+/){_NAME}"  # keep the role name, mask only the session
    rf"|(:federated-user/){_NAME}"
    rf"|(:user/)[\w+=,.@/-]*[\w+=@-]"  # IAM user = a person's name (path included)
    rf"|\b(AROA[0-9A-Z]{{16,}}:){_NAME}",  # role unique id + session name
    re.ASCII,
)
HIDDEN = "…"


def mask_account(account_id: str) -> str:
    """Fixed form "first4...last4" of one account number, the same text as the screen
    (`renderer/flow.js` `acctMask`). "?" if it is not 12 digits."""
    return (
        f"{account_id[:4]}{HIDDEN}{account_id[-4:]}" if len(account_id) == 12 else "?"
    )


def mask_sessions(text: str) -> str:
    """Mask only session and user names (keep role names). Called by the collect stage
    `services.base.classify` when it records an AWS error sentence.

    Note: **why mask at the source**: error sentences in the structure document are baked into the
    HTML (coverage and partial reasons in `renderer/adapt-core.js` -> title tips), and the
    renderer's mask only hides numbers. Account numbers are not masked here: the structure
    document is an input that carries other accounts' numbers as they are (O15 5)."""
    return SESSION_IN_TEXT.sub(
        lambda m: next(g for g in m.groups() if g is not None) + HIDDEN, text
    )


def mask_text(text: str, keep: Set[str] = frozenset()) -> str:
    """One text: mask account numbers outside `keep` and session/user names. Logs call it with
    an empty `keep`."""
    text = mask_sessions(text)
    return ACCOUNT_IN_TEXT.sub(
        lambda m: m.group() if m.group() in keep else mask_account(m.group()), text
    )


def _walk(value: Any, keep: Set[str]) -> Any:
    if isinstance(value, str):
        return mask_text(value, keep)
    if isinstance(value, list):
        return [_walk(item, keep) for item in value]
    if isinstance(value, dict):
        # Keys are masked too. If two keys become the same text the later one wins; the same
        # input order gives the same result (invariant 2).
        return {
            mask_text(k, keep) if isinstance(k, str) else k: _walk(v, keep)
            for k, v in value.items()
        }
    return value


def collected_accounts(document: dict[str, Any]) -> frozenset[str]:
    scope = document.get("scope")
    ids: Iterable[Any] = (
        (scope.get("account_ids") or ()) if isinstance(scope, dict) else ()
    )
    return frozenset(a for a in ids if isinstance(a, str))


def mask_foreign(document: dict[str, Any]) -> dict[str, Any]:
    """The whole observation document; returns a new document (input unchanged). Numbers kept =
    that document's `scope.account_ids`."""
    return _walk(document, collected_accounts(document))
