#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""Secret redaction for hook event payloads and agent-produced text.

Uses re.search() (not match) for pattern detection to find secrets
anywhere in the text, not just at the start.

Part of OMN-1889: Emit injection metrics + utilization signal.
Extended under OMN-15062 (prose-form credential mentions in agent report
text) — see subagent_secret_leak_guard.py for the SubagentStop hook that
applies these patterns to a subagent's final message.

KNOWN COVERAGE LIMIT (OMN-15062): a bare, unlabeled high-entropy string
(e.g. a raw Postgres password quoted with no "password:"/"password="/
"password is" context and no connection-string prefix) is NOT reliably
distinguishable from a hash, a UUID, a git SHA, or a correlation ID by
pattern matching alone -- this codebase's own logs are full of legitimate
high-entropy strings. Adding a blanket entropy/length heuristic to this
SHARED module would mass-false-positive on those and break every other
consumer of SECRET_PATTERNS. This module therefore only catches credentials
that are prefixed (sk-, AKIA, ghp_, AIza, ...), embedded in a connection
string, or mentioned in prose near a label word (password/secret/token/
credential/api_key). An agent that pastes a bare secret with zero
surrounding label text will not be caught here -- that gap is a detection
limit, not a bug, and needs a different control (e.g. do not put agents in
a position where they read a raw secret and then narrate it back at all;
see the OMN-15062 PR body for the read-vs-emit boundary discussion).

SECOND COVERAGE LIMIT (OMN-18827): the prose-form rule requires the value to
be VALUE-SHAPED -- a digit, a non-word special, or a lowercase-to-uppercase
transition -- on top of its 10-character floor. This is what stops ordinary
English from being rewritten: "the token mint is fail-closed" names a token
and is followed by an 11-character word, and the pre-OMN-18827 matcher
redacted it in both the delegate's echoed prompt and every Bash tool result
the PostToolUse guard touched. The cost of the floor is that an all-lowercase
alphabetic passphrase narrated in prose ("the password is correcthorsestaple")
is no longer caught here. That is deliberate: such a value is not
distinguishable from prose by shape, and the alternative -- matching any long
word after the copula -- silently rewrites the artifacts this codebase
produces. Labeled values with an "=" or tight ":" separator are unaffected
and are still matched on length alone.

The hook capture path masks every event with :func:`mask_secret_values` before
it is queued (OMN-19551).

THIRD COVERAGE LIMIT: the generic label rule now applies the same value-shape
floor after colon-space (or colon-tab), so ordinary prose such as
"auth: credential" and "password: required" is not treated as a leak. An
all-lowercase alphabetic passphrase after "label: " is therefore no longer
matched by that rule. As with the prose limit above, shape alone cannot
distinguish that passphrase from an ordinary word. The "=" and tight-colon
forms are unaffected and continue to match on length alone.
"""

from __future__ import annotations

import json
import re
from typing import Any, NamedTuple

# Secret redaction patterns.
#
# PERFORMANCE FIX (OMN-5138): These patterns were previously imported from
# omniclaude.hooks.schemas, but that module transitively imports omnibase_infra
# (~2.7s).  Since these are simple regex tuples with no runtime dependency on
# schemas.py, they are defined inline here.  schemas.py's _SECRET_PATTERNS is
# the canonical list — the two are the same text, and
# tests/unit/hooks/test_hook_secret_mask_omn19551.py refuses a difference.
# Building blocks of the patterns below (OMN-19551).
# A token starts at a word boundary, or right after a written \n, \r, \t or a
# terminal colour code: those end in a letter and hide the boundary.
_START = r"(?:\b|(?<=\\[nrt])|(?<=\dm))"
# Not a credential, whatever its length: a value masked already, a dotted code
# expression (settings.api_key), a call (get_password(), os.getenv(...)), or a
# shell reference ($DB_PASSWORD, ${db_password}, $(cat file)).
_NOT_CODE = (
    r"(?!(?i:\*\*\*REDACTED\*\*\*|[\[(<]redacted))"
    r"(?!(?-i:[a-z_]+(?:\.[a-z_]+)+)(?![A-Za-z0-9_.\-]))"
    r"(?!(?-i:[A-Za-z_]+(?:\.[A-Za-z_]+)*\())"
    r"(?!\$\(|(?-i:\$(?:[A-Z_][A-Z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\}))(?![^\s'\"\\;,)]))"
)
# Shape floor: a digit, a special, or a lowercase-to-uppercase step.
_SHAPED = r"(?=[^\s'\"]*(?:[0-9!@#$%^&*()+]|(?-i:[a-z][A-Z])))"
# Eight characters or more, up to a blank or a quote (also a written \").
_VALUE = r"(?:(?!\\+['\"])[^\s'\"]){8,}"
# Between the lines of a private key: blanks, written newlines, and what a diff,
# a quoted string list, a YAML block or a numbered listing puts there.
_KEY_GAP = r"(?:\s|\\+[nrt]|[>|+\"',]|\d{1,6}(?=\t|\\t))"

SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # OpenAI, Anthropic (sk-ant-) and OpenRouter (sk-or-) API keys
    (
        re.compile(
            _START + r"sk-(?:[a-z0-9]{20,}"
            r"|(?:ant|or|proj|svcacct|admin|none)-[a-z0-9_\-]{20,})",
            re.IGNORECASE,
        ),
        "sk-***REDACTED***",
    ),
    # AWS access key ids: long-lived, and temporary (upper case only, because
    # "asia" also starts ordinary region names)
    (re.compile(_START + r"AKIA[A-Z0-9]{16}", re.IGNORECASE), "AKIA***REDACTED***"),
    (re.compile(_START + r"ASIA[A-Z0-9]{16}\b"), "ASIA***REDACTED***"),
    # GitHub tokens (personal, OAuth, user, server, refresh, fine-grained)
    (
        re.compile(
            _START + r"gh([pousr])_[a-z0-9][a-z0-9._\-]{34,}[a-z0-9]", re.IGNORECASE
        ),
        r"gh\1_***REDACTED***",
    ),
    (
        re.compile(_START + r"github_pat_[a-z0-9_]{36,}", re.IGNORECASE),
        "ghpat_***REDACTED***",
    ),
    # Linear API keys, OAuth tokens and webhook secrets
    (
        re.compile(_START + r"lin_(?:api|oauth|wh)_[a-z0-9]{32,}", re.IGNORECASE),
        "lin_***REDACTED***",
    ),
    # Webhook signing secrets (Stripe, Svix)
    (re.compile(_START + r"whsec_[A-Za-z0-9+/=_\-]{24,}"), "whsec_***REDACTED***"),
    # Slack tokens, app tokens and incoming webhook addresses
    (
        re.compile(
            _START + r"(?:xox[a-z]-[a-z0-9%\-]{10,}|xapp-\d-[a-z0-9\-]{10,})",
            re.IGNORECASE,
        ),
        "xox*-***REDACTED***",
    ),
    (
        re.compile(r"(hooks\.slack\.com/(?:services|workflows|triggers)/)[\w/\-]{20,}"),
        r"\1***REDACTED***",
    ),
    # Stripe API keys (publishable, secret, and restricted)
    (
        re.compile(
            _START + r"(?:sk|pk|rk)_(?:live|test)_[a-zA-Z0-9]{24,}", re.IGNORECASE
        ),
        "stripe_***REDACTED***",
    ),
    # Google Cloud Platform API keys
    (re.compile(_START + r"AIza[0-9A-Za-z\-_]{35}"), "AIza***REDACTED***"),
    # JWT tokens. The header is bounded: unbounded, a long run of "eyJ-" costs
    # the square of its length.
    (
        re.compile(
            _START + r"eyJ[a-zA-Z0-9_-]{0,2048}\.eyJ[a-zA-Z0-9_-]*\.[a-zA-Z0-9_-]*"
        ),
        "jwt_***REDACTED***",
    ),
    # Private keys (PEM and PGP armour), header, body and footer (OMN-19551).
    # With a footer within 20,000 characters and no other header before it,
    # everything between goes. Without one (a key cut off by a limit) only the
    # lines that look like key material go: runs of 40 base64 characters or more
    # and the one shorter run that ends the key, so prose after a quoted header
    # stays.
    (
        re.compile(
            r"-----BEGIN (?:[A-Z0-9]+ ){0,4}PRIVATE KEY(?: BLOCK)?-----"
            r"(?:(?:(?!-----BEGIN )[\s\S]){0,20000}?"
            r"-----END (?:[A-Z0-9]+ ){0,4}PRIVATE KEY(?: BLOCK)?-----"
            r"|(?:" + _KEY_GAP + r"*(?:Proc-Type|DEK-Info|Version|Comment):"
            r"[^\n\\]{0,200})*"
            r"(?:(?:" + _KEY_GAP + r"*[A-Za-z0-9+/=]{40,})+"
            r"(?:" + _KEY_GAP + r"+[A-Za-z0-9+/]+={0,2}(?=[\s\\\"']|\Z))?)?)"
        ),
        "-----BEGIN ***REDACTED*** PRIVATE KEY-----",
    ),
    # Bearer tokens
    (
        re.compile(
            r"(Bearer\s+)(?!(?i:\*\*\*REDACTED\*\*\*|[\[(<]redacted))"
            r"[a-zA-Z0-9._~+/=-]{20,}",
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # Basic authorization headers: base64 of user:password
    (
        re.compile(
            r"(Authorization\\*[\"']?\s*[:=]\s*\\*[\"']?Basic\s+)[a-z0-9+/=]{8,}",
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # Password in URLs. Bounded to a URL authority -- no whitespace, `/`, `@`
    # or quote inside the userinfo (OMN-15462 fix). The prior unbounded classes
    # (`[^:]+` / `[^@]+`) matched "any later colon, any later @" across
    # whitespace and newlines, so two ordinary lines of prose containing a
    # URL, a later colon, and a later @dev/@main ref-pin were treated as one
    # giant userinfo match. The user may be empty (redis://:pw@host).
    (
        re.compile(
            r"(://[^:/\s@\"']*:)(?!(?i:\*\*\*REDACTED\*\*\*|[\[(<]redacted))"
            r"[^@/\s\"']+(@)"
        ),
        r"\1***REDACTED***\2",
    ),
    # Generic secret patterns in key=value format
    (
        re.compile(
            r"(\b(?:password|passwd|secret|token|api[_-]?key|auth"
            r"|secret_?access_?key)"
            # A quoted name takes a quoted value. Colon-space needs credential
            # shape; '=' and tight ':' only need length. Separator whitespace
            # cannot consume a newline.
            r"(?:\\*['\"]\s*:\s*\\*['\"]" + _SHAPED + r"|\s*(?:=[ \t]*|:(?!\s)|:[ \t]+"
            r"(?=['\"]?" + _SHAPED + r"))(?:\\*['\"])?))" + _NOT_CODE + _VALUE,
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # Password under a longer name (DB_PASSWORD=...) or a quoted one, with any
    # character in it.
    (
        re.compile(
            r"((?<![A-Za-z0-9_\-])[A-Za-z0-9_\-]*(?:password|passwd|passphrase)"
            r"(?:\\*['\"]\s*[:=]\s*\\*['\"]"
            r"|\s*[:=][ \t]*(?:\\*['\"])?" + _SHAPED + r"))"
            r"(?!(?:true|false|null|none)\b)" + _NOT_CODE + _VALUE,
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # Command-line flags: --password VALUE, --api-key VALUE
    (
        re.compile(
            r"((?<![\w-])--(?:[a-z0-9]+-)*(?:password|passwd|token|secret|api-?key)"
            r"[ \t]+['\"]?)" + _NOT_CODE + _SHAPED + _VALUE,
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # Secret-bearing key NAMES with no word boundary before the label root
    # (OMN-16277): JSON/map/env keys like "clientSecret", "client_secret",
    # "dbApiKey" are not caught by the \b-anchored pattern above -- \b never
    # fires between "client" and "Secret" in camelCase (both are word
    # characters), so a `kubectl -o json`/jsonpath dump of a k8s Secret
    # object (2026-08-19 morning incident) passed through untouched. This
    # pattern anchors on KEY SHAPE instead: an identifier ending in one of
    # the label roots, immediately followed (optionally quoted) by `:`/`=`
    # and a token-shaped value with no embedded whitespace. Deliberately
    # broader than a word-boundary match. Plural 'tokens' keys represent
    # counts, and lowercase dotted values represent code attributes.
    (
        re.compile(
            r"((?<![A-Za-z0-9_])[A-Za-z0-9_]+(?:secret|token|passwd|password|"
            r"apikey|api_key|credential)[A-Za-z0-9_]{0,64}(?<!tokens)"
            r"(?:\\*['\"])?\s*[:=][ \t]*(?:\\*['\"])?)"
            + _NOT_CODE
            + r"[A-Za-z0-9+/=_.\-]{8,}",
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # Prose-form credential mentions (OMN-15062): catches free-text agent
    # report language like "the Postgres password is <token>" or
    # "credential: `<token>`" that the strict key=value pattern above misses
    # because there is no literal "=" or ":" immediately before the value in
    # some phrasings, or the value is wrapped in backticks/quotes with
    # intervening words ("password for the db is"). Still requires a label
    # word within a few tokens of the value -- a bare unlabeled high-entropy
    # string is not caught.
    (
        re.compile(
            # The LABEL half is case-insensitive. The VALUE half deliberately
            # is not: the mixed-case branch of the shape floor below needs
            # real case, and a module-level re.IGNORECASE would make
            # ``[a-z][A-Z]`` match any two letters and nullify it.
            r"((?i:\b(?:password|passwd|secret|credential|api[_ ]?key|token)\b"
            r"(?:\s+\S+){0,4}?\s+(?:is|was|[=:])\s*)[`'\"]?)" + _NOT_CODE +
            # OMN-18827: the value must be VALUE-SHAPED, not merely long.
            # Same charset and the same 10-character floor as before, plus a
            # shape floor -- the token must carry a digit, a non-word special,
            # or a lowercase-to-uppercase transition. An ordinary hyphenated
            # English word ("fail-closed", "rotation-pending") carries none of
            # the three, and was being redacted out of ordinary prose.
            r"(?=[A-Za-z0-9!@#$%^&*()_+\-.]*(?:[0-9!@#$%^&*()+]|[a-z][A-Z]))"
            r"([A-Za-z0-9!@#$%^&*()_+\-.]{10,})"
        ),
        r"\1***REDACTED***",
    ),
]


class RedactionResult(NamedTuple):
    """Result of secret redaction."""

    text: str
    redacted_count: int


def redact_secrets(text: str) -> str:
    """Redact secrets from text using search() pattern matching.

    Uses re.search() semantics to find secrets anywhere in text,
    not just at the start (unlike re.match()).

    Args:
        text: Text that may contain secrets.

    Returns:
        Text with secrets redacted.

    Example:
        >>> redact_secrets("My key is sk-1234567890abcdefghij")
        'My key is sk-***REDACTED***'
    """
    result = text
    for pattern, replacement in SECRET_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact_secrets_with_count(text: str) -> RedactionResult:
    """Redact secrets and return count of redactions made.

    Uses subn() for accurate counting. Note: Some patterns have capturing groups
    for backreference replacements (e.g., "Bearer " prefix preservation). Using
    subn() is correct here because it counts SUBSTITUTIONS, not matches.

    DO NOT use findall() with SECRET_PATTERNS - capturing groups would cause
    findall() to return only the captured portions, not full matches.

    Args:
        text: Text that may contain secrets.

    Returns:
        RedactionResult with redacted text and count.

    Example:
        >>> result = redact_secrets_with_count("key=sk-1234567890abcdefghij12345 password=secretpass123")
        >>> result.redacted_count >= 2
        True
    """
    result = text
    redacted_count = 0

    for pattern, replacement in SECRET_PATTERNS:
        # subn() returns (new_string, number_of_substitutions_made)
        # This count is accurate regardless of capturing groups in the pattern
        result, count = pattern.subn(replacement, result)
        redacted_count += count

    return RedactionResult(text=result, redacted_count=redacted_count)


def contains_secrets(text: str) -> bool:
    """Check if text contains any detectable secrets.

    Uses search() to find secrets anywhere in text.

    Args:
        text: Text to check.

    Returns:
        True if any secret patterns are found.
    """
    for pattern, _ in SECRET_PATTERNS:
        if pattern.search(text):
            return True
    return False


class SecretMaskError(RuntimeError):
    """The mask failed. The message names the fault's type, never a value."""


# A field whose NAME says that its value is a credential (OMN-19551). The rules
# are those of the text patterns: a password needs length only, the rest shape too.
_PASSWORD_FIELD = re.compile(
    r"(?:password|passwd|passphrase|authorization)$", re.IGNORECASE
)
_SECRET_FIELD = re.compile(
    r"(?:secret|token|api[_-]?key|access[_-]?key|credential|auth)$", re.IGNORECASE
)
_FIELD_NOT_CODE = re.compile(_NOT_CODE)
_FIELD_VALUE = re.compile(_SHAPED + _VALUE)


def _mask_text(text: str) -> str:
    # JSON written by a hook is masked value by value and written back the same
    # way: its escapes (\n, \") would otherwise read as part of a value.
    if text[:1] in ("{", "["):
        try:
            parsed = json.loads(text)
            for separators in ((", ", ": "), (",", ":")):
                if text == json.dumps(
                    parsed, ensure_ascii=False, separators=separators
                ):
                    return json.dumps(
                        _mask(parsed), ensure_ascii=False, separators=separators
                    )
        except (ValueError, RecursionError):
            pass  # not JSON, or nested too deep: plain text
    return redact_secrets(text)


def _mask(value: Any, field: str = "") -> Any:
    if isinstance(value, dict):
        masked: dict[Any, Any] = {}
        for key, item in value.items():
            name = redact_secrets(key) if isinstance(key, str) else key
            while name in masked:  # two masked names must not drop a value
                name = f"{name}_"
            masked[name] = _mask(item, key if isinstance(key, str) else "")
        return masked
    if isinstance(value, (list, tuple)):
        return [_mask(item) for item in value]
    if not isinstance(value, str):
        return value
    text = _mask_text(value)
    if "***REDACTED***" in text or len(text) < 8 or not _FIELD_NOT_CODE.match(text):
        return text
    if _PASSWORD_FIELD.search(field) or (
        _SECRET_FIELD.search(field) and _FIELD_VALUE.fullmatch(text)
    ):
        return "***REDACTED***"
    return text


def mask_secret_values(value: Any) -> Any:
    """``value`` with the keys and passwords in its strings masked, the rest as it was.

    The one mask of the hook capture path (OMN-19551): the operator's yes of 2026-12-31
    in the group DM, for keys and passwords only. Goes through dicts, lists and
    dict names. Raises :class:`SecretMaskError` on any fault: an event that
    cannot be masked is not queued.
    """
    try:
        return _mask(value)
    except Exception as exc:  # noqa: BLE001 -- the fault may quote the value
        raise SecretMaskError(f"masking failed ({type(exc).__name__})") from None


__all__ = [
    "SECRET_PATTERNS",
    "SecretMaskError",
    "RedactionResult",
    "redact_secrets",
    "redact_secrets_with_count",
    "contains_secrets",
    "mask_secret_values",
]
