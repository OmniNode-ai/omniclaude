# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""ONEX-compliant event schemas for Claude Code hooks.

ONEX-compatible event payload models for Claude Code hooks,
following the registration events pattern from omnibase_infra. These models
are designed for event sourcing with proper causation tracking.

IMPORTANT: Timestamp fields (emitted_at) have NO default_factory (no datetime.now()).
This is intentional per ONEX architecture - producers must explicitly inject timestamps.
This ensures:
    - Deterministic testing (fixed time in tests)
    - Consistent ordering (no clock skew between services)
    - Explicit time injection (no hidden time dependencies)

Key Design Decisions:
    - entity_id: Used as partition key for Kafka ordering guarantees.
      For Claude Code hooks, entity_id equals session_id (UUID form).
    - causation_id: Links events in a causal chain. For session.started,
      this may be a synthetic ID; for subsequent events, it references
      the previous event's message_id.
    - correlation_id: Groups all events in a logical workflow for tracing.

Privacy Considerations:
    Potentially sensitive data from user sessions. Key
    privacy-sensitive fields and their handling:

    - **prompt_preview**: User prompt content, truncated to 100 chars and
      automatically sanitized to redact common secret patterns (API keys,
      passwords, tokens). Despite sanitization, treat as potentially sensitive.
      See _sanitize_prompt_preview() and PROMPT_PREVIEW_MAX_LENGTH.

    - **working_directory**: File system path that may reveal usernames,
      project names, or organizational structure. Consider anonymizing in
      aggregated analytics.

    - **git_branch**: Branch names may contain ticket IDs, feature names,
      or developer identifiers. Treat as potentially identifying.

    - **summary** (tool execution): May contain file paths, code snippets,
      or error messages with sensitive data. Limited to 500 chars.

    - **session_id / entity_id**: Tracking identifiers that link user activity.
      Implement appropriate data retention policies.

    Data Retention Recommendations:
        - Raw events: 30-90 days (operational needs)
        - Aggregated metrics: Longer retention acceptable
        - Prompt previews: Shortest possible retention
        - Apply GDPR/CCPA deletion requirements as applicable

    Access Control Recommendations:
        - Limit access to raw events to authorized operators
        - Anonymize data for analytics and ML training
        - Audit access to privacy-sensitive fields

See Also:
    - omnibase_infra/models/registration/events/ for pattern reference
"""

from __future__ import annotations

import hashlib
import re
import warnings
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID, uuid4

from omnibase_core.enums import EnumClaudeCodeSessionOutcome
from omnibase_infra.utils import ensure_timezone_aware
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.functional_validators import BeforeValidator

# =============================================================================
# Event Types
# =============================================================================


class HookEventType(StrEnum):
    """Event types for Claude Code hooks.

    Using StrEnum for type safety and IDE autocompletion.
    Values are used as Kafka message type identifiers.
    """

    SESSION_STARTED = "hook.session.started"
    SESSION_ENDED = "hook.session.ended"
    PROMPT_SUBMITTED = "hook.prompt.submitted"
    TOOL_EXECUTED = "hook.tool.executed"
    CONTEXT_INJECTED = "hook.context.injected"
    CONTEXT_UTILIZATION = "hook.context.utilization"
    AGENT_MATCH = "hook.agent.match"
    LATENCY_BREAKDOWN = "hook.latency.breakdown"
    MANIFEST_INJECTED = "hook.manifest.injected"
    STATIC_CONTEXT_EDIT_DETECTED = "hook.static.context.edit.detected"
    DECISION_RECORDED = "hook.decision.recorded"
    CORRELATION_TRACE_SPAN = "hook.correlation.trace.span"


class HookSource(StrEnum):
    """Sources that can trigger a session start.

    Using StrEnum for type safety, IDE autocompletion, and consistent
    serialization in Kafka events.

    Values:
        STARTUP: Initial Claude Code session launch.
        RESUME: Session resumed after being suspended.
        CLEAR: Session restarted via /clear command.
        COMPACT: Session compacted (context window management).
    """

    STARTUP = "startup"
    RESUME = "resume"
    CLEAR = "clear"
    COMPACT = "compact"


class SessionEndReason(StrEnum):
    """Reasons for session termination.

    Using StrEnum for type safety, IDE autocompletion, and consistent
    serialization in Kafka events.

    Values:
        CLEAR: User issued /clear command.
        LOGOUT: User logged out or closed session explicitly.
        PROMPT_INPUT_EXIT: User exited via prompt input (Ctrl+C, etc.).
        OTHER: Any other termination reason.
    """

    CLEAR = "clear"
    LOGOUT = "logout"
    PROMPT_INPUT_EXIT = "prompt_input_exit"
    OTHER = "other"


class ContextSource(StrEnum):
    """Sources for context injection during session enrichment.

    Using StrEnum for type safety, IDE autocompletion, and consistent
    serialization in Kafka events.

    Values:
        DATABASE: Context loaded from PostgreSQL database (primary source).
        SESSION_AGGREGATOR: Context aggregated from session history.
        RAG_QUERY: Context retrieved via RAG query from vector database.
        MEMORY_FABRIC: Context from cross-agent memory fabric (agent learnings).
        SESSION_RESUME: Context from agent session projector (last session snapshot).
        PERSONA: Inferred user persona for output adaptation (technical level, tone).
        FALLBACK_STATIC: Static fallback context when other sources unavailable.
        NONE: No context injection performed.
    """

    DATABASE = "database"
    SESSION_AGGREGATOR = "session_aggregator"
    RAG_QUERY = "rag_query"
    MEMORY_FABRIC = "memory_fabric"
    SESSION_RESUME = "session_resume"
    PERSONA = "persona"
    FALLBACK_STATIC = "fallback_static"
    NONE = "none"


# =============================================================================
# Constants
# =============================================================================

# Privacy: Maximum length for prompt preview to limit exposure of sensitive data
PROMPT_PREVIEW_MAX_LENGTH: int = 100

# Privacy: Patterns that may indicate secrets (compiled for performance)
# These patterns are intentionally simple to avoid false negatives
#
# KNOWN FALSE POSITIVES (intentionally not matched):
#   - Short passwords: "password=short" (a plain word under 8 chars) - not matched to reduce  # pragma: allowlist secret
#     false positives on common non-secret patterns like "password=placeholder"
#   - URL parameters: "reset_password=true" - the boolean "true" is only 4 chars
#     so it won't match the 8+ char requirement
#   - Base64 strings that happen to start with "eyJ" but aren't JWT tokens -
#     we require the full three-part JWT structure to minimize false positives
#
# PATTERN DESIGN PRINCIPLES:
#   1. All patterns are compiled at module load time for O(1) lookup
#   2. Patterns use word boundaries (\b) where appropriate to avoid partial matches
#   3. Minimum length requirements reduce false positives
#   4. Capturing groups (parentheses) are ONLY used when the replacement needs
#      backreferences like \1 or \2. Otherwise, use non-capturing groups (?:...)
#      for alternation.
#
# IMPORTANT: These patterns are designed for use with sub()/subn(), NOT findall().
#   - subn() correctly counts substitutions regardless of capturing groups
#   - findall() with capturing groups returns ONLY captured groups, not full matches,
#     which would cause incorrect counts or unexpected behavior
#   - If you need to count matches without replacing, use sum(1 for _ in pattern.finditer(text))
#
# The same text as SECRET_PATTERNS in plugins/onex/hooks/lib/secret_redactor.py: the
# hooks cannot afford this module's import. A test refuses a difference (OMN-19551).
# Building blocks of the patterns below (OMN-19551). Every repetition that can
# start at many places is bounded: an unbounded one costs the square of the text.
# A key starts where no letter or digit stands before it, or right after an escape
# that ends in one: a written \n, \u0026 or \x1b, a percent code, a colour code.
# Each pattern looks at its first letters before it asks for this: that is cheaper.
_START = (
    r"(?:(?<![A-Za-z0-9])|(?<=\\[abfnrtv])|(?<=\\u[0-9A-Fa-f]{4})"
    r"|(?<=\\x[0-9A-Fa-f]{2})|(?<=%[0-9A-Fa-f]{2})|(?<=\dm)|(?<=\[[mK]))"
)
_NOT_MASKED = r"(?!(?i:\*\*\*REDACTED\*\*\*|[\[(<]redacted))"
# A shell reference: $DB_PASSWORD, ${db_password}, $(cat file).
_NOT_SHELL = r"(?!\$\(|(?-i:\$(?:[A-Z_][A-Z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*(?::?[-+?])?\}))(?![^\s'\"\\;,)]))"
# Not a credential, whatever its length: a value masked already, a dotted code
# expression (settings.api_key), a call (get_password(), os.getenv(...)), or a
# shell reference.
_NOT_CODE = (
    _NOT_MASKED + r"(?!(?-i:[a-z_]+(?:\.[a-z_]+)+)(?![A-Za-z0-9_.\-]))"
    r"(?!(?-i:[A-Za-z_]+(?:\.[A-Za-z_]+)*\())" + _NOT_SHELL
)
# Words that stand for a value, a placeholder (<password>, {password}), and the
# name of a variable that is itself called a password (KAFKA_SASL_PASSWORD).
_NOT_WORD = (
    r"(?!(?i:true|false|null|none|required|optional|string|str|bytes|bool)(?![\w\-]))"
    r"(?![<{(\[]{1,2}[\w .|$\-]{0,64}[>})\]]{1,2}(?![^\s'\"\\,;)]))"
    r"(?!(?i:(?=[a-z]*_)[a-z_]*passw(?:or)?d[a-z_]*)(?![^\s'\"\\,;)\]}]))"
)
# A name in code: a type, or an argument (password=password).
_NOT_NAME = (
    r"(?!(?-i:(?:Secret(?:Str|Bytes)|Optional|Union|Annotated|Final|Literal)\b))"
    r"(?!(?-i:[a-z_]+[,)]+(?![^\s)])))"
)
_NOT_PATH = r"(?![~.]{0,2}/[\w.\-]{1,64}/)"
# Shape floor: a digit, a special, or a lowercase-to-uppercase step.
_SHAPED = r"(?=[^\s'\"]{0,64}(?:[0-9!@#$%^&+]|(?-i:[a-z][A-Z])))"
# One character of a value: up to a blank, a quote (also a written \"), or the
# next setting of a query or a connection string.
# Names of settings with a blank inside (User Id, Initial Catalog) are known by their
# first word, so that the whole setting stays.
_CHAR = (
    r"(?:(?!\\{1,16}['\"]|[&;] ?(?:"
    r"(?:user|initial|integrated|persist|trust|multiple|application|data|connect"
    r"|connection|failover|min|max|packet|network|column|tcp|ssl|host|workstation"
    r"|command|attach|current)[\w \-]{1,40}"
    r"|[\w.\-]{1,32})=)[^\s'\"])"
)
# Between a label and its value; "::", "==" and "=>" are none.
# Bold stars may stand on either side of it, a "]" (os.environ["X"] =) before it, and
# a type inside it (key: str = "x"). "***" is the mark of a masked value.
_TYPE = r"(?:str|string|bytes|SecretStr)(?:[ \t]\|[ \t]None)?"
_SEP = (
    r"\]?\*{0,2}[ \t]{0,64}(?::=|=(?![=>])"
    r"|:(?!:)(?:[ \t]{0,4}" + _TYPE + r"[ \t]{0,4}=(?![=>]))?)"
    r"(?:\*{1,2}(?!\*))?[ \t]{0,64}"
)
_QUOTE = r"\\{0,8}['\"`]"
_LABEL_END = r"\\{0,8}['\"`]?"
# A label is a whole name of 128 characters or less with a separator after it.
_NAME = (
    r"(?<![A-Za-z0-9_\-])(?=[A-Za-z0-9_\-]{2,128}"
    + _LABEL_END
    + r"\]?\*{0,2}[ \t]{0,64}[:=])"
    r"[A-Za-z0-9_\-]{0,128}"
)
_PHRASE_ROOT = (
    r"(?:password|passwd|passphrase|(?-i:(?<=_)P(?:ASS|WD))|(?:(?<=;)|(?<=; ))pwd)"
)
# "db_password: " says more than "password: ", which also starts a sentence.
_LONGER = (
    r"(?:(?<=[\w\-]password:[ \t])|(?<=[\w\-]passwd:[ \t])|(?<=[\w\-]passphrase:[ \t])"
    r"|(?<=[\w\-]password:[ \t]`)|(?<=[\w\-]passwd:[ \t]`)|(?<=[\w\-]passphrase:[ \t]`))"
)
# The other secrets. A name that says count, file, id or the like holds none, and
# a page or cancellation token is a position, not a key.
_KEY_ROOT = (
    r"(?<!page)(?<!page_)(?<!cancellation)(?<!cancellation_)"
    r"(?<!continuation)(?<!continuation_)token"
)
# OPENAI_KEY says as much as OPENAI_API_KEY; CACHE_KEY says nothing.
_PROVIDER = (
    r"(?:openai|anthropic|claude|gemini|google|groq|grok|xai|z_?ai|glm|openrouter"
    r"|mistral|deepseek|perplexity|nvidia|cerebras|fireworks|together|replicate"
    r"|cohere|huggingface|hf)"
)
_OTHER_ROOT = (
    r"(?:(?:secret|credential|api[_-]?key|password|passwd"
    r"|(?<=api )key|(?<=secret )key|(?<=access )key|" + _PROVIDER + r"[_-]key"
    r"|(?:private|encryption|signing|access|master|auth)[_-]?key"
    r"|" + _KEY_ROOT + r")"
    r"[A-Za-z0-9_]{0,32}(?<!tokens)(?<!file)(?<!path)(?<!name)(?<!type)(?<!_id)"
    r"(?<!url)(?<!uri)(?<!hash)(?<!count)(?<!_at)"
    r"|(?:(?<![A-Za-z0-9])|(?<=\\[nrt]))(?:auth|authorization|pass|pwd))"
)
_SCHEME = r"(?:(?:basic|bearer|token|digest|apikey)[ \t]{1,8})"
# The shape of a key: 8 characters or more with a digit and a letter, or letters
# whose case goes up and down. Not a date, an indexed name, or words with short
# numbers (OMN-19551, omninode-dev-2, src/a1/b.py).
_END = r"\s'\"`,;&<>|)}\]"
# The parts of a word never match the same text: two ways to read one piece double the
# time with every further piece.
_WORD = r"(?:[A-Za-z]{3,}\d{0,5}|[A-Za-z]{0,2}\d?|\d{2,5})"
# The same with names made of whole words only, not any row of letters.
_PLAIN_WORD = (
    r"(?:(?-i:[a-z]*(?:[A-Z][a-z]{2,}){1,5}|[a-z]{3,}|[A-Z]{3,})\d{0,5}"
    r"|[A-Za-z]{0,2}\d?|\d{2,5})"
)
# The shape is asked for first: it costs less than the walk over the words.
_KEY_VALUE = (
    r"(?:(?=[^" + _END + r"]{0,64}[0-9])(?=[^" + _END + r"]{0,64}[A-Za-z])"
    r"|(?=[^" + _END + r"]{0,64}(?-i:[a-z][A-Z][a-z][A-Z]))"
    r"|(?!\{)(?=[^" + _END + r"]{0,64}[A-Za-z0-9]![A-Za-z0-9]))"
    r"(?!\d{4}-\d\d-\d\d)(?![A-Za-z_][\w.]{0,100}[(\[])"
    r"(?![~.]{0,2}/?(?:"
    + _WORD
    + r"[\-_./:@\\]){1,40}"
    + _WORD
    + r"(?:["
    + _END
    + r"]|\Z))"
    r"(?:(?<=['\"])(?:(?!\\{1,16}['\"])[^\s'\"]){8,}"
    r"|(?:(?!\\{1,16}['\"])[^" + _END + r"]){8,})"
)
# Flag and value as two strings of a list.
_NEXT_ITEM = _QUOTE + r"[ \t]{0,8},\s{0,16}(?=" + _QUOTE + r")"
# One character of a value in a sentence. A written newline (\n) ends it.
_SENTENCE_CHAR = (
    r"(?:[A-Za-z0-9!@#$%^&*()_+\-.]|;(?=[^\s'\"`])|\\{1,8}(?![nrtu\\'\"`\s]))"
)
# A sign that leads to another label ends every value: "...;token is ...". A label has
# a separator or "is" behind it: a secret may hold such a word too.
_NEXT_LABEL = (
    r"(?![&;)(?~:{|,<]{1,4}[\w.\-\[\]%]{0,64}(?i:secret|credential|api[_ ]?key|_key"
    r"|token|auth|pass|pwd)(?:[\w.\-\[\]%]{0,32}=(?=[^\s'\"`])"
    r"|(?-i:[a-z_]{0,16}|[A-Z_]{0,16})\d{0,2}"
    + _LABEL_END
    + r"\]?\*{0,2}[ \t]{0,8}[:=]"
    r"|(?i:s|word|wd|phrase)?(?:\s{1,8}[^\s=]{1,32}){0,4}?\s{1,8}(?:is|was|[:=])\s))"
)
_SENTENCE_SIGN = r"(?:" + _NEXT_LABEL + _SENTENCE_CHAR + r")"
# The rest of a value behind a sign that ends a key elsewhere: "&" before anything but
# the next setting of a query, and in a sentence also ")" and ";" inside the value.
_KEY_REST = (
    r"(?:"
    + _NEXT_LABEL
    + r"&(?![\w.\-\[\]%]{1,64}=)(?:(?!\\{1,16}['\"])[^"
    + _END
    + r"])*)*"
)
_SENTENCE_REST = r"(?:" + _SENTENCE_SIGN + r"*[A-Za-z0-9][!@#$%^&*+]*)?"
_SENTENCE_VALUE = (
    r"(?:"
    + _KEY_VALUE
    + _SENTENCE_REST
    + r"|(?![A-Za-z_][\w.]{0,100}[(\[])(?![~.]{0,2}/?(?:"
    + _PLAIN_WORD
    + r"[\-_./:@\\&);=]){1,40}"
    + _PLAIN_WORD
    + r"(?:[\s'\"`,<>|}\]]|\Z))"
    r"(?=[^\s'\"`]{0,64}[0-9])(?=[^\s'\"`]{0,64}[A-Za-z])"
    r"(?=[^\s'\"`]{0,64}[A-Za-z0-9][&);][A-Za-z0-9])" + _SENTENCE_SIGN + r"{10,})"
)
# A random mix: 12 characters or more in which one or two small letters stand twice
# between capitals, digits or signs (xQ7Ab, KmTb). A name made of whole words
# (ApiKeyProvider) is none.
_MIXED = (
    r"(?=[A-Za-z0-9!@#$%^&*+/=_\-]{12})"
    r"(?!(?-i:[a-z]*(?:[A-Z]{1,3}[a-z]{2,}){1,12}\d{0,3})(?![A-Za-z0-9!@#$%^&*+/=_\-]))"
    r"(?=(?-i:(?:[A-Za-z0-9!@#$%^&*+/=_\-]{0,24}?[A-Z0-9!@#$%^&*+][a-z]{1,2}"
    r"(?=[A-Z0-9!@#$%^&*+])){2}))"
)
_MIXED_VALUE = (
    r"(?![A-Za-z_][\w.]{0,100}[(\[])"
    + _MIXED
    + r"(?:(?!\\{1,16}['\"])[^"
    + _END
    + r"]|"
    + _NEXT_LABEL
    + r"(?:&(?![\w.\-\[\]%]{1,64}=)"
    # Another sign only inside the value, and not before the next setting.
    r"|(?=[,;<>|)}\]][A-Za-z0-9!@#$%^*+])(?![,;<>|)}\]][\w.\-\[\]%]{1,64}[=:])"
    + _CHAR
    + r")){12,}"
)
# One more character of a random mix in a sentence: any, when the value goes on behind it.
_MIXED_SIGN = (
    r"(?:"
    + _SENTENCE_SIGN
    + r"|[/=]|"
    + _NEXT_LABEL
    + r"[?~:{}\[\]|,<>](?=[^\s'\"`\\]))"
)
# A path, known by a folder that is a plain word, or by the ending of its file. A "+" is
# a sign of base64.
_NOT_FILE = (
    r"(?!(?![\w.\-@/~]{0,128}\+)\.{0,2}~?/?(?:[\w.\-@]{0,64}/){0,12}(?:(?:[a-z]{3}|[A-Z][a-z]{4})[a-z._\-]{0,64}\d{0,3}/"
    r"|(?<=/)[\w\-]{1,64}\.[a-z]{1,5}(?![\w!@#$%^&*+/=\-]))|[~.]{1,2}/)"
)
# What else follows "the password is": a ticket, a version, an encoding, a length.
_NOT_FACT = (
    r"(?![A-Z]{2,}-\d+(?![\w\-]))(?!v?\d+(?:\.\d+)+(?!\w))(?!\d+-[a-z])"
    r"(?!(?i:base\d\d|sha-?\d|md5|utf-?\d|aes|k8s))"
)
# Where a plain word ends as a value: not before more words.
_VALUE_END = r"(?=\\{0,8}['\"`,;}]|\\+n|[ \t]{0,8}(?:\r?\n|\Z))"
# One step of a random mix: a digit beside a letter, a case change that starts no word,
# or a special. Two stars are the bold of Markdown.
_STEP = (
    r"(?=(?-i:[0-9][A-Za-z]|[A-Za-z][0-9]|[a-z][A-Z](?![a-z]{2})|[A-Z][a-z](?![a-z])"
    r"|[!@#$%^+?~]|(?<!\*)\*(?!\*)))"
)
_INNER_SIGN = r"[,;&<>|()\[\]{}]"
_ANY_SIGN = r"(?=[,;&<>|()\[\]{}/:=\-!@#$%^+?~])"
# One character of a value with such a sign inside, not before the next setting.
_ANY_CHAR = (
    r"(?:(?!\\{1,16}['\"]|"
    + _INNER_SIGN
    + r" ?(?-i:[a-z_.\-]{2,32}|[A-Z_]{3,32})[=:])[^\s'\"`])"
)


def _at_least(count: int, what: str, char: str, apart: int = 32) -> str:
    """Count what matches, in a way that reads every text once."""
    return rf"(?:(?:(?!{what}){char}){{0,{apart}}}{what}{char}){{{count}}}"


_NOT_CALL = (
    # A call has a name with a word in it and few steps: base64.b64decode(,
    # Ed25519PrivateKey.generate(. What stands in its brackets is short and closed, or
    # no random mix.
    r"(?!(?=[\w.]{0,100}(?-i:[a-z]{4}))(?:(?=[A-Za-z0-9]{0,100}[_.])(?!"
    + _at_least(5, _STEP, r"[\w.]", 100)
    + r")|(?![A-Za-z0-9]{0,100}[_.])(?!"
    + _at_least(3, _STEP, r"[\w.]", 100)
    + r"))[\w.]{1,100}[(\[]"
    r"(?!(?![^\s'\"`()]{0,10}\)+(?:[\s'\"`]|\Z))"
    + _at_least(4, _STEP, r"[^\s'\"`]")
    + r"))"
    # Nor a list of words with numbers: step2,step3.
    r"(?!(?-i:(?:[a-z]{3,}(?![a-z])\d{0,3}(?!\d)[,;&<>|()\[\]{}.:/_\-]{1,2}){1,40}"
    r"(?:[a-z]{3,}(?![a-z])\d{0,3}(?!\d))?)(?:[\s'\"`]|\Z))"
)
# Three steps, or two with four signs.
_SIGNED_VALUE = (
    _NOT_CALL
    + _NOT_MASKED
    + _NOT_SHELL
    + _NOT_WORD
    + _NOT_PATH
    + r"(?=[^\s'\"`]{0,64}"
    + _INNER_SIGN
    + r")(?="
    + _at_least(3, _STEP, _ANY_CHAR)
    + r"|(?="
    + _at_least(2, _STEP, _ANY_CHAR)
    + r")"
    + _at_least(4, _ANY_SIGN, _ANY_CHAR)
    + r")"
    + _ANY_CHAR
    + r"{12,}"
)
# Between the lines of a private key: blanks, written newlines, and what a diff,
# a comment, a quoted string list, a YAML block, a numbered listing or a search
# (file:12:) puts there.
_KEY_GAP = (
    r"(?:\s|\\+[nrt]|[>|+\"',#*\-]"
    r"|(?:[\w./\-]{1,128}:)?\d{1,6}(?:[:|\u2192\-]|\\u2192|(?=\t|\\t)))"
)

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # OpenAI, Anthropic (sk-ant-) and OpenRouter (sk-or-) API keys
    (
        re.compile(
            r"(?=sk-)" + _START + r"sk-(?:[a-z0-9]{20,}"
            r"|(?:ant|or|proj|svcacct|admin|none)-[a-z0-9_\-]{20,})",
            re.IGNORECASE,
        ),
        "sk-***REDACTED***",
    ),
    # AWS access key ids: long-lived, and temporary (upper case only, because
    # "asia" also starts ordinary region names)
    (
        re.compile(r"(?=AKIA)" + _START + r"AKIA[A-Z0-9]{16}", re.IGNORECASE),
        "AKIA***REDACTED***",
    ),
    (re.compile(r"(?=ASIA)" + _START + r"ASIA[A-Z0-9]{16}\b"), "ASIA***REDACTED***"),
    # GitHub tokens (personal, OAuth, user, server, refresh, fine-grained)
    (
        re.compile(
            r"(?=gh[pousr]_)"
            + _START
            + r"gh([pousr])_[a-z0-9][a-z0-9._\-]{34,}[a-z0-9]",
            re.IGNORECASE,
        ),
        r"gh\1_***REDACTED***",
    ),
    (
        re.compile(
            r"(?=github_)" + _START + r"github_pat_[a-z0-9_]{36,}", re.IGNORECASE
        ),
        "ghpat_***REDACTED***",
    ),
    # Linear API keys, OAuth tokens and webhook secrets
    (
        re.compile(
            r"(?=lin_)" + _START + r"lin_(?:api|oauth|wh)_[a-z0-9]{32,}", re.IGNORECASE
        ),
        "lin_***REDACTED***",
    ),
    # Webhook signing secrets (Stripe, Svix)
    (
        re.compile(r"(?=whsec_)" + _START + r"whsec_[A-Za-z0-9+/=_\-]{24,}"),
        "whsec_***REDACTED***",
    ),
    # Slack tokens, app tokens and incoming webhook addresses
    (
        re.compile(
            r"(?=x)"
            + _START
            + r"(?:xox[a-z]-[a-z0-9%\-]{10,}|xapp-\d-[a-z0-9\-]{10,})",
            re.IGNORECASE,
        ),
        "xox*-***REDACTED***",
    ),
    (
        re.compile(
            r"(hooks\.slack\.com/(?:services|workflows|triggers)/"
            r"|discord(?:app)?\.com/api/webhooks/)[\w/\-]{20,}"
        ),
        r"\1***REDACTED***",
    ),
    # Stripe API keys (publishable, secret, and restricted)
    (
        re.compile(
            r"(?=[spr]k_)" + _START + r"(?:sk|pk|rk)_(?:live|test)_[a-zA-Z0-9]{24,}",
            re.IGNORECASE,
        ),
        "stripe_***REDACTED***",
    ),
    # Google Cloud Platform API keys
    (
        re.compile(r"(?=AIza)" + _START + r"AIza[0-9A-Za-z\-_]{35}"),
        "AIza***REDACTED***",
    ),
    # Other providers whose keys have a fixed start. The shapes are those of
    # omnimarket's handlers/prompt_screening/key_shapes.py (OMN-26620); a shape
    # with no fixed start is not listed. Models: Groq, Perplexity, Replicate, xAI,
    # NVIDIA, Google, Hopscotch, Fireworks, Hugging Face. Code and clouds: GitLab,
    # npm, PyPI, Docker, Google login, DigitalOcean, Databricks, Vault, Supabase.
    # Others: SendGrid, Shopify, Notion.
    (
        re.compile(
            r"(?=[ADSdfghnprsuxy])"
            + _START
            + r"((?:gsk_|pplx-|r8_|xai-)(?=[A-Za-z0-9]{20})|nvapi-(?=[\w\-]{16})"
            r"|AQ\.(?=[\w\-]{0,80}\d)(?=[\w\-]{20})"
            r"|ub_live_(?=[\w\-]{0,80}\d)(?=[\w\-]{8})"
            r"|fw_(?=[A-Za-z0-9]{0,80}\d)(?=[A-Za-z0-9]{16})"
            r"|hf_(?=[a-z0-9]{0,80}[A-Z])(?=[A-Za-z0-9]{20})"
            r"|(?:glpat-|dckr_pat_|ya29\.|hvs\.)(?=[\w\-]{20})|npm_(?=[A-Za-z0-9]{30})"
            r"|pypi-(?=AgE[\w\-]{20})|do[opr]_v1_(?=[0-9a-f]{40})|dapi(?=[0-9a-f]{32})"
            r"|sbp_(?=[0-9a-f]{40})|SG\.(?=[\w\-]{16,80}\.[\w\-]{16})"
            r"|shp(?:at|ca|pa|ss)_(?=[0-9a-fA-F]{32})|ntn_(?=[A-Za-z0-9]{40}))"
            r"[\w\-]+(?:\.[\w\-]+)*",
            re.ASCII,
        ),
        r"\1***REDACTED***",
    ),
    # JWT tokens. The header is bounded: unbounded, a long run of "eyJ-" costs
    # the square of its length.
    (
        re.compile(
            r"(?=eyJ)"
            + _START
            + r"eyJ[a-zA-Z0-9_-]{0,2048}\.eyJ[a-zA-Z0-9_-]*\.[a-zA-Z0-9_-]*"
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
            r"(Bearer\s+)" + _NOT_MASKED + r"[a-zA-Z0-9._~+/=-]{20,}",
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # Basic authorization headers: base64 of user:password
    (
        re.compile(
            r"(Authorization\\{0,8}[\"']?\s{0,8}[:=]\s{0,8}\\{0,8}[\"']?Basic\s{1,8})"
            r"[a-z0-9+/=]{8,}",
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # Password in URLs. Bounded to a URL authority -- no whitespace in the
    # userinfo (OMN-15462 fix): the prior unbounded classes matched "any later
    # colon, any later @" across lines of prose. The user may be empty
    # (redis://:pw@host). A password may hold a quote between two characters,
    # and an @ or / when another @ still follows before the next / or comma. A
    # port is no password.
    (
        re.compile(
            r"(://[^:/\s@\"']{0,256}:)"
            + _NOT_MASKED
            + r"(?!\d{1,5}(?![\w@!#$%^&*+=.~\-]))"
            r"(?:[^@/\s\"']|(?<=[^\\\s,:])[\"'](?=[\w!#$%^&*+=.~\-])"
            r"|[@/](?=[^@/\s\"',]{1,64}@)){1,2048}(@)"
        ),
        r"\1***REDACTED***\2",
    ),
    # A password label (password, DB_PASSWORD, "dbPassword") and a quoted value:
    # all of it goes, blanks and escaped quotes too, up to the
    # closing quote; without one (a text cut off by a limit) up to a blank.
    (
        re.compile(
            r"(" + _NAME + _PHRASE_ROOT + _LABEL_END + _SEP + r"(?P<e>\\{0,8})"
            r"(?P<q>['\"]))"
            + _NOT_MASKED
            + _NOT_SHELL
            + _NOT_WORD
            + r"(?:(?:(?!(?<!\\)(?P=e)(?P=q))[^\n]){4,1024}(?=(?P=e)(?P=q))|"
            + _CHAR
            + r"{4,})",
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # A password label and a bare value. Behind "=" or a tight ":" length alone is
    # enough (8), otherwise and for 4 to 7 characters it must have a shape.
    (
        re.compile(
            r"("
            + _NAME
            + _PHRASE_ROOT
            + _SEP
            + r"(?:`|(?!`)))"
            + _NOT_CODE
            + _NOT_WORD
            + _NOT_NAME
            + _NOT_PATH
            + r"(?:(?:(?<=[:=])|(?<=[:=]`)|(?<==[ \t])|(?<==[ \t]`)|"
            + _LONGER
            + r")"
            + _CHAR
            + r"{8,}"
            r"|(?<==)" + _CHAR + r"{4,7}(?=[&;])(?!" + _CHAR + r")"
            r"|" + _SHAPED + _CHAR + r"{4,})",
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # Any other secret label (token, secret, api_key, auth, "clientSecret",
    # SECRET_KEY) and a value with the shape of a key. The label is a whole name
    # that holds one of the roots, so "clientSecret" counts (OMN-16277).
    (
        re.compile(
            r"("
            + _NAME
            + _OTHER_ROOT
            + _LABEL_END
            + _SEP
            + r"(?:"
            + _QUOTE
            + r")?"
            + _SCHEME
            + r"?)"
            + _NOT_CODE
            + r"(?:"
            + _KEY_VALUE
            + _KEY_REST
            + r"|"
            + _MIXED_VALUE
            + r")",
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # secret=, token= and api_key= right before the value or its quote: length
    # alone, unless the value is a name in code.
    (
        re.compile(
            r"("
            + _NAME
            + r"(?:secret|"
            + _KEY_ROOT
            + r"|api[_-]?key|secret_?access_?key)"
            + _LABEL_END
            + r"[ \t]{0,64}=(?![=>])(?:[ \t]{0,64}"
            + _QUOTE
            + r")?)"
            + _NOT_CODE
            + _NOT_WORD
            + _NOT_NAME
            + r"(?!(?i:[a-z]+(?:_[a-z]+)+|[a-z_]+(?:\.[a-z_]+){2,})(?![^\s'\"\\,;)\]}]))"
            r"(?!\{?[A-Za-z_][\w.]{0,100}[\[(}])(?:" + _CHAR + r"{8,}"
            r"|(?<==)" + _CHAR + r"{4,7}(?=[&;])(?!" + _CHAR + r"))",
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # A password on a command line: --db-password X, also as two strings of a
    # list, curl -u user:X, sshpass -p X, docker login -p X.
    (
        re.compile(
            r"((?<![\w\-])(?:--(?:[a-z0-9]{1,32}-){0,4}(?:password|passwd|passphrase)"
            r"(?:[ \t]{1,16}|" + _NEXT_ITEM + r")(?=\\{0,8}['\"]?" + _SHAPED + r")"
            r"|curl\b[^\n|;]{0,160}?\s(?:-u[ \t]{1,4}|--user[ \t=]{1,4})\\{0,8}['\"]?"
            r"[^\s:'\"]{1,64}:|sshpass[ \t]{1,8}-p[ \t]{0,8}"
            r"|docker[ \t]{1,8}login\b[^\n|;]{0,160}?\s-p[ \t]{1,8})\\{0,8}['\"]?)(?!-)"
            + _NOT_CODE
            + _NOT_WORD
            + _CHAR
            + r"{4,}",
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # Command-line flags: --token VALUE, --api-key VALUE
    (
        re.compile(
            r"((?<![\w\-])--(?:[a-z0-9]{1,32}-){0,4}(?:token|secret|api-?key)"
            r"(?:[ \t]{1,16}|"
            + _NEXT_ITEM
            + r")\\{0,8}['\"]?)(?!-)"
            + _NOT_CODE
            + _KEY_VALUE,
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # setenv("DB_PASSWORD", "x"), in Python, Go or C.
    (
        re.compile(
            r"(setenv[ \t]{0,4}\(\s{0,16}"
            + _QUOTE
            + r"[A-Za-z0-9_]{0,64}(?:password|passwd|passphrase|secret|token|api_?key"
            r"|secret_key|access_key|private_key|encryption_key|signing_key|credentials?"
            r"|_pass|_pwd|"
            + _PROVIDER
            + r"_key)"
            + _NEXT_ITEM
            + _QUOTE
            + r")"
            + _NOT_CODE
            + _KEY_VALUE,
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # Plain values that only a clear label makes a secret: a word behind
    # client_secret, dotted words with a number or (behind a tight "=") three joined
    # words behind secret, and 8 digits or more behind the bare label token.
    (
        re.compile(
            r"((?:"
            + _NAME
            + r"(?:client_?secret"
            + _LABEL_END
            + _SEP
            + r"(?:"
            + _QUOTE
            + r")?(?=(?-i:[a-z]{12,64})"
            + _VALUE_END
            + r")|secret"
            + _LABEL_END
            + _SEP
            + r"(?:"
            + _QUOTE
            + r")?(?=(?-i:[a-z]{3,32}(?:\.[a-z]{3,32}){1,8}\d{1,4})"
            + _VALUE_END
            + r")|secret=(?![a-z_]{0,64}(?:secret|token|key|passw|cred))"
            r"(?=(?-i:[a-z]{1,32}(?:_[a-z]{1,32}){2,8})"
            + _VALUE_END
            + r"))|(?<![\w\-])token"
            + _LABEL_END
            + _SEP
            + r"(?:"
            + _QUOTE
            + r")?(?=\d{8,64}"
            + _VALUE_END
            + r")))"
            + r"[\w.]{8,}",
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # A Kubernetes env entry: the label is the value of "name".
    (
        re.compile(
            r"(\bname\\{0,8}['\"]?[ \t]{0,8}:[ \t]{0,8}\\{0,8}['\"]?[\w.\-]{0,64}"
            r"(?:password|passwd|passphrase|secret|token|api[_-]?key|_pass|_pwd)"
            r"\\{0,8}['\"]?,?(?:\s|\\{1,8}n){0,64}\\{0,8}['\"]?value\\{0,8}['\"]?"
            r"[ \t]{0,8}:[ \t]{0,8}\\{0,8}['\"]?)"
            + _NOT_CODE
            + _NOT_WORD
            + _NOT_PATH
            + _SHAPED
            + _CHAR
            + r"{4,}",
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    # A random mix in a sentence, also with a "/" inside (base64). It stands first,
    # because the next rules would stop at the "/" and leave the rest.
    (
        re.compile(
            r"((?i:\b(?:password|passwd|passphrase|secret|credential|api[_ ]?key|token)\b"
            r"(?:\s+[^\s=]+){0,4}?\s+(?:is|was|[=:])\s*)[`'\"]?)"
            + _NOT_CODE
            + r"(?![A-Za-z_][\w.]{0,100}[(\[])"
            + _NOT_FILE
            + _MIXED
            + _MIXED_SIGN
            + r"{12,}"
        ),
        r"\1***REDACTED***",
    ),
    # Prose-form credential mentions (OMN-15062): catches free-text agent
    # report language like "the Postgres password is <token>" or
    # "credential: `<token>`". Requires a label word within a few tokens of the
    # value -- a bare unlabeled high-entropy string is not caught.
    # OMN-18827: the value must be VALUE-SHAPED, not merely long: a digit, a
    # special, or a lowercase-to-uppercase step, on top of the 10-character floor.
    # An ordinary hyphenated English word ("fail-closed", "rotation-pending")
    # carries none of the three. Behind any label but a password it must have the
    # shape of a key: "the secret name was changed to omninode-dev-2" stays.
    (
        re.compile(
            r"((?i:\b(?:password|passwd|passphrase)\b"
            r"(?:\s+[^\s=]+){0,4}?\s+(?:is|was|[=:])\s*)[`'\"]?)"
            + _NOT_CODE
            + r"(?="
            + _SENTENCE_CHAR
            + r"*(?:[0-9!@#$%^&*()+;\\]|[a-z][A-Z]))"
            + _SENTENCE_CHAR
            + r"{10,}"
        ),
        r"\1***REDACTED***",
    ),
    # The same behind secret, credential, api key and token. It stands before the next
    # rule, which would stop at a "/" inside a base64 value and leave the rest of it.
    (
        re.compile(
            r"((?i:\b(?:secret|credential|api[_ ]?key|token)\b"
            r"(?:\s+[^\s=]+){0,4}?\s+(?:is|was|[=:])\s*)[`'\"]?)"
            + _NOT_CODE
            + r"(?=[A-Za-z0-9!@#$%^&*();_+\-.]{10})"
            + _SENTENCE_VALUE
        ),
        r"\1***REDACTED***",
    ),
    # A password or a secret with nothing between: "the password is X". 6 characters
    # are enough, with a digit and a letter, a special inside, or a case step.
    (
        re.compile(
            r"((?i:\b(?:password|passwd|passphrase|secret)\s{1,8}(?:is|was):?\s{1,8})"
            r"[`'\"]?)"
            + _NOT_CODE
            + _NOT_NAME
            + _NOT_FACT
            + r"(?:(?=[^\s'\"`]{0,64}[0-9])(?=[^\s'\"`]{0,64}[A-Za-z])"
            r"|(?=[^\s'\"`]{0,64}(?:[!@#$%^&*+;\\][A-Za-z0-9]|[a-z][A-Z])))"
            + _SENTENCE_CHAR
            + r"{6,}"
        ),
        r"\1***REDACTED***",
    ),
    # A random value with a bracket, a comma or the like inside, which a rule above took
    # for a call or the end of a value. It stands last: it only sees what they left.
    (
        re.compile(
            # The name is kept once found: several label words in one name must not read
            # the value again for each of them.
            r"((?=(?P<name>"
            + _NAME
            + r"(?:"
            + _PHRASE_ROOT
            + r"|"
            + _OTHER_ROOT
            + r"))"
            + _LABEL_END
            + _SEP
            + r")(?P=name)"
            + _LABEL_END
            + _SEP
            + r"(?:"
            + _QUOTE
            + r")?"
            + _SCHEME
            + r"?)"
            + _SIGNED_VALUE,
            re.IGNORECASE,
        ),
        r"\1***REDACTED***",
    ),
    (
        re.compile(
            r"((?i:\b(?:password|passwd|passphrase|secret|credential|api[_ ]?key|token)\b"
            r"(?:\s+[^\s=]+){0,4}?\s+(?:is|was|[=:])\s*)[`'\"]?)" + _SIGNED_VALUE
        ),
        r"\1***REDACTED***",
    ),
]

# Flag to track if sanitization has been bypassed (for defensive monitoring)
_SANITIZATION_BYPASS_WARNING_ISSUED: bool = False


# =============================================================================
# Reusable Validators
# =============================================================================


def _validate_timezone_aware(v: datetime | str) -> datetime:
    """Validate and ensure datetime is timezone-aware.

    This is extracted as a reusable function to avoid code duplication
    across all payload models that have emitted_at fields.

    Handles both datetime objects (from Python code) and ISO format strings
    (from JSON deserialization). Pydantic's BeforeValidator receives the raw
    value before type coercion, so this function must handle string input
    when deserializing from JSON.

    Args:
        v: The datetime value to validate (datetime object or ISO format string).

    Returns:
        The timezone-aware datetime.

    Raises:
        ValueError: If the datetime cannot be made timezone-aware or
            if the string cannot be parsed as ISO format.

    Example:
        >>> from datetime import datetime, UTC
        >>> _validate_timezone_aware(datetime(2025, 1, 15, 12, 0, 0, tzinfo=UTC))
        datetime.datetime(2025, 1, 15, 12, 0, 0, tzinfo=datetime.timezone.utc)
        >>> _validate_timezone_aware("2025-01-15T12:00:00+00:00")
        datetime.datetime(2025, 1, 15, 12, 0, 0, tzinfo=datetime.timezone.utc)
    """
    # Handle string input from JSON deserialization
    if isinstance(v, str):
        v = datetime.fromisoformat(v)

    result: datetime = ensure_timezone_aware(v)
    return result


# Annotated type for timezone-aware datetime fields.
# Use this instead of datetime + @field_validator to eliminate duplication.
TimezoneAwareDatetime = Annotated[
    datetime,
    BeforeValidator(_validate_timezone_aware),
]


def _sanitize_prompt_preview(
    text: str,
    max_length: int = PROMPT_PREVIEW_MAX_LENGTH,
    *,
    _bypass_sanitization: bool = False,
) -> str:
    """Sanitize and truncate prompt preview for privacy safety.

    This function performs two privacy-protecting operations:
    1. Redacts common secret patterns (API keys, passwords, tokens)
    2. Truncates to max_length with ellipsis indicator

    Privacy Considerations:
        - Prompt previews may inadvertently contain sensitive data
        - This sanitizer uses pattern matching which may have false negatives
        - For maximum security, producers should pre-sanitize prompts
        - Downstream consumers should treat previews as potentially sensitive

    Known False Positives (intentionally not matched):
        - "password=short" - values under 8 chars are not matched
        - "reset_password=true" - boolean values are too short to match
        - Base64 strings starting with "eyJ" that aren't JWTs - requires full
          three-part JWT structure

    Args:
        text: The raw prompt text to sanitize.
        max_length: Maximum length for the preview (default: PROMPT_PREVIEW_MAX_LENGTH).
        _bypass_sanitization: Internal flag for testing. If True, skips sanitization
            but emits a warning. NEVER use in production code.

    Returns:
        Sanitized and truncated preview string.

    Example:
        >>> _sanitize_prompt_preview("Set OPENAI_API_KEY=sk-1234567890abcdef...")
        'Set OPENAI_API_KEY=sk-***REDACTED***...'

    Warning:
        If _bypass_sanitization is True, a warning is emitted to help identify
        code paths that may leak secrets. This is for defensive programming
        and debugging purposes only.
    """
    global _SANITIZATION_BYPASS_WARNING_ISSUED

    # Defensive warning if sanitization is bypassed
    if _bypass_sanitization:
        if not _SANITIZATION_BYPASS_WARNING_ISSUED:
            warnings.warn(
                "Secret sanitization was bypassed! This may leak sensitive data. "
                "If this is intentional (e.g., testing), ensure proper handling. "
                "Never bypass sanitization in production code.",
                UserWarning,
                stacklevel=2,
            )
            _SANITIZATION_BYPASS_WARNING_ISSUED = True
        # Still truncate even when bypassed
        if len(text) > max_length:
            return text[: max_length - 3] + "..."
        return text

    # Step 1: Redact known secret patterns
    sanitized = text
    for pattern, replacement in _SECRET_PATTERNS:
        sanitized = pattern.sub(replacement, sanitized)

    # Step 2: Truncate with ellipsis if needed
    if len(sanitized) > max_length:
        # Reserve 3 chars for "..." suffix
        return sanitized[: max_length - 3] + "..."

    return sanitized


def sanitize_text(text: str) -> str:
    """Public function to sanitize text for secrets without truncation.

    This function applies all secret pattern redactions but does NOT truncate
    the result. Use this when you need to sanitize arbitrary text (not just
    prompt previews) before logging or storing.

    Args:
        text: The raw text to sanitize.

    Returns:
        Sanitized text with secrets redacted.

    Example:
        >>> sanitize_text("Connect to postgres://user:mypassword@host:5432")  # pragma: allowlist secret
        'Connect to postgres://user:***REDACTED***@host:5432'
    """
    sanitized = text
    for pattern, replacement in _SECRET_PATTERNS:
        sanitized = pattern.sub(replacement, sanitized)
    return sanitized


# =============================================================================
# Session Events
# =============================================================================


class ModelHookSessionStartedPayload(BaseModel):
    """Event payload for Claude Code session start.

    Emitted when a Claude Code session starts (startup, resume, clear, compact).
    This is the first event in a session lifecycle and establishes the
    correlation_id used by all subsequent events in the session.

    Attributes:
        entity_id: Session identifier as UUID (partition key for ordering).
        session_id: Session identifier string (same as entity_id in string form).
        correlation_id: Correlation ID for distributed tracing (usually equals entity_id
            for the first event in a session).
        causation_id: For session.started, this is typically a synthetic UUID
            representing the external trigger (e.g., user launching Claude Code).
        emitted_at: Timestamp when the hook emitted this event (UTC).
        working_directory: Current working directory of the session.
        git_branch: Current git branch if in a git repository.
        hook_source: What triggered the session start.

    Time Injection:
        The `emitted_at` field must be explicitly provided. Do NOT use
        datetime.now() in production - use the injected timestamp from
        the hook handler context.

    Example:
        >>> from datetime import UTC, datetime
        >>> from uuid import uuid4
        >>> session_id = uuid4()
        >>> event = ModelHookSessionStartedPayload(
        ...     entity_id=session_id,
        ...     session_id=str(session_id),
        ...     correlation_id=session_id,
        ...     causation_id=uuid4(),
        ...     emitted_at=datetime(2025, 1, 15, 12, 0, 0, tzinfo=UTC),
        ...     working_directory="/workspace/myproject",
        ...     git_branch="main",
        ...     hook_source="startup",
        ... )
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        from_attributes=True,
    )

    # Entity identification (partition key)
    entity_id: UUID = Field(
        ...,
        description="Session identifier as UUID (partition key for ordering)",
    )
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier string",
    )

    # Tracing and causation
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )
    causation_id: UUID = Field(
        ...,
        description="ID of the event or trigger that caused this event",
    )

    # Task binding for cross-session correlation (OMN-6851)
    task_id: str | None = Field(
        default=None,
        description=(
            "Stable task identifier (e.g., 'OMN-1234') that persists across session "
            "restarts. Set via ONEX_TASK_ID env var or 'set-session' command. Used to "
            "correlate all work on a logical task regardless of how many CLI sessions "
            "it spans."
        ),
        max_length=64,
    )

    # Timestamps - MUST be explicitly injected (no default_factory for testability)
    # Uses TimezoneAwareDatetime for automatic timezone validation
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the hook emitted this event (UTC)",
    )

    # Session-specific fields
    # PRIVACY: working_directory may reveal usernames, project names, or org structure.
    # Consider anonymizing in aggregated analytics or when sharing externally.
    working_directory: str = Field(
        ...,
        description=(
            "Current working directory of the session. "
            "PRIVACY: May contain usernames or organizational paths. "
            "Anonymize in aggregated analytics."
        ),
    )
    # PRIVACY: git_branch may contain ticket IDs, feature names, or developer identifiers.
    git_branch: str | None = Field(
        default=None,
        description=(
            "Current git branch if in a git repository. "
            "PRIVACY: May contain ticket IDs or developer identifiers."
        ),
    )
    hook_source: HookSource = Field(
        ...,
        description="What triggered the session start",
    )
    action_description: str = Field(
        default="",
        max_length=160,
        description=(
            "Human-readable description of this event for consumer display. "
            "Format: 'Session: {repo}@{branch}'. Empty default is safe for "
            "unupdated emitters. See OMN-3297."
        ),
    )


class ModelHookSessionEndedPayload(BaseModel):
    """Event payload for Claude Code session end.

    Emitted when a Claude Code session ends (clear, logout, exit, or other).
    This is the final event in a session lifecycle.

    Attributes:
        entity_id: Session identifier as UUID (partition key for ordering).
        session_id: Session identifier string.
        correlation_id: Correlation ID for distributed tracing.
        causation_id: ID of the previous event in the session chain.
        emitted_at: Timestamp when the hook emitted this event (UTC).
        reason: What caused the session to end.
        duration_seconds: Total session duration if available.
        tools_used_count: Number of tool invocations during the session.

    Example:
        >>> from datetime import UTC, datetime
        >>> from uuid import uuid4
        >>> session_id = uuid4()
        >>> event = ModelHookSessionEndedPayload(
        ...     entity_id=session_id,
        ...     session_id=str(session_id),
        ...     correlation_id=session_id,
        ...     causation_id=uuid4(),
        ...     emitted_at=datetime(2025, 1, 15, 12, 30, 0, tzinfo=UTC),
        ...     reason="clear",
        ...     duration_seconds=1800.0,
        ...     tools_used_count=42,
        ... )
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        from_attributes=True,
    )

    # Entity identification (partition key)
    entity_id: UUID = Field(
        ...,
        description="Session identifier as UUID (partition key for ordering)",
    )
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier string",
    )

    # Tracing and causation
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )
    causation_id: UUID = Field(
        ...,
        description="ID of the previous event in the session chain",
    )

    # Task binding for cross-session correlation (OMN-6851)
    task_id: str | None = Field(
        default=None,
        description=(
            "Stable task identifier (e.g., 'OMN-1234') that persists across session "
            "restarts. Set via ONEX_TASK_ID env var or 'set-session' command."
        ),
        max_length=64,
    )

    # Timestamps - MUST be explicitly injected (no default_factory for testability)
    # Uses TimezoneAwareDatetime for automatic timezone validation
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the hook emitted this event (UTC)",
    )

    # Session end-specific fields
    reason: SessionEndReason = Field(
        ...,
        description="What caused the session to end",
    )
    duration_seconds: float | None = Field(
        default=None,
        ge=0.0,
        le=86400 * 30,  # Max 30 days (2,592,000 seconds)
        description="Total session duration in seconds if available (max 30 days)",
    )
    tools_used_count: int = Field(
        default=0,
        ge=0,
        description="Number of tool invocations during the session",
    )
    action_description: str = Field(
        default="",
        max_length=160,
        description=(
            "Human-readable description of this event for consumer display. "
            "Format: 'Session ended: {tool_count} tools, {duration}ms'. "
            "Empty default is safe for unupdated emitters. See OMN-3297."
        ),
    )


class ModelSessionOutcome(BaseModel):
    """Session outcome event for feedback loop.

    Emitted at session end to capture the final outcome classification
    (success, failed, abandoned, unknown). This event enables pattern
    learning and success rate tracking in the intelligence system.

    Attributes:
        event_name: Literal discriminator for polymorphic deserialization.
        session_id: Session identifier string.
        correlation_id: Correlation ID for distributed tracing (OMN-6884).
        outcome: Classification of how the session ended.
        emitted_at: Timestamp when the event was emitted (UTC).

    Example:
        >>> from datetime import UTC, datetime
        >>> from uuid import uuid4
        >>> event = ModelSessionOutcome(
        ...     session_id="abc12345-1234-5678-abcd-1234567890ab",
        ...     correlation_id=uuid4(),
        ...     outcome=EnumClaudeCodeSessionOutcome.SUCCESS,
        ...     emitted_at=datetime(2025, 1, 15, 12, 30, 0, tzinfo=UTC),
        ... )
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
    )

    event_name: Literal["session.outcome"] = Field(
        default="session.outcome",
        description="Event type discriminator for polymorphic deserialization",
    )
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier",
    )
    # OMN-6884: correlation_id was missing entirely. Session outcomes are always
    # emitted within a session context, so correlation_id is required.
    correlation_id: UUID = Field(
        ...,
        description=(
            "Correlation ID for distributed tracing. Required per OMN-6884: "
            "session outcomes are always emitted within a session context."
        ),
    )
    outcome: EnumClaudeCodeSessionOutcome = Field(
        ...,
        description="Classification of how the session ended (success, failed, abandoned, unknown)",
    )
    # Timestamps - MUST be explicitly injected (no default_factory for testability)
    # Uses TimezoneAwareDatetime for automatic timezone validation
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the event was emitted (UTC)",
    )

    # OMN-5184: Enrichment fields for Effectiveness and Baselines pages.
    # All optional with None default for backward compatibility — old events
    # without these fields still validate.
    intent_class: str | None = Field(
        default=None,
        description="Routing intent classification (e.g. 'code_generation', 'debugging')",
    )
    token_count: int | None = Field(
        default=None,
        ge=0,
        description="Total tokens consumed in the session",
    )
    cost_usd: float | None = Field(
        default=None,
        ge=0.0,
        description="Estimated session cost in USD (0.0 until OMN-5223)",
    )
    duration_ms: int | None = Field(
        default=None,
        ge=0,
        description="Wall-clock session duration in milliseconds",
    )
    task_type: str | None = Field(
        default=None,
        description="Task classification (e.g. 'feature', 'bugfix', 'refactor')",
    )
    model_id: str | None = Field(
        default=None,
        description="Active LLM model identifier (e.g. 'claude-sonnet-4-6')",
    )
    pattern_id: str | None = Field(
        default=None,
        description="Injected pattern identifier for baselines tracking",
    )
    treatment_group: str | None = Field(
        default=None,
        description="A/B test group: 'treatment' or 'control'",
    )
    outcome_score: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Interpretive outcome score 0.0-1.0 (derivation TBD, see OMN-5224)",
    )

    # OMN-5201: T11b enrichment fields for Effectiveness/Baselines dashboard pages.
    # All optional with None default for backward compatibility.
    success: bool | None = Field(
        default=None,
        description=(
            "True when DoD receipt exists and passes all checks; "
            "False when DoD receipt exists but has failures; "
            "None when no DoD receipt (non-ticket sessions)."
        ),
    )
    dod_pass: bool | None = Field(
        default=None,
        description=(
            "Whether the DoD evidence receipt reported zero failed checks. "
            "None when no receipt exists for the session."
        ),
    )
    ticket_id: str | None = Field(
        default=None,
        description="Active Linear ticket identifier at session end (e.g. 'OMN-1234').",
    )
    pr_url: str | None = Field(
        default=None,
        description="GitHub pull request URL associated with the session, if any.",
    )
    commit_count: int | None = Field(
        default=None,
        ge=0,
        description="Number of commits authored in the worktree branch during the session.",
    )
    total_tokens_used: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Total tokens consumed in the session (input + output). "
            "Extracted from context_window.current_usage in the SessionEnd payload. "
            "None when not reported by the Claude Code runtime."
        ),
    )
    files_modified_count: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Number of distinct files written or edited during the session. "
            "Derived from Write/Edit tool invocations accumulated across the session. "
            "None when session-level file tracking is not yet available."
        ),
    )
    tasks_completed_count: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Number of tasks marked completed during the session. "
            "Derived from the task state file when available. "
            "None when task tracking state is not accessible at session end."
        ),
    )


# =============================================================================
# Routing Feedback Events (OMN-1892)
# =============================================================================


class ModelRoutingFeedbackPayload(BaseModel):
    """Event payload for routing feedback reinforcement.

    Emitted at session end for all routing feedback outcomes — both when
    reinforcement was produced and when it was skipped by guardrails.
    The ``feedback_status`` field distinguishes the two cases.

    OMN-2622: Folded ``routing-feedback-skipped.v1`` into this schema.
    Callers should now emit a single ``routing.feedback`` event for all
    routing feedback outcomes and set ``feedback_status`` accordingly.
    The ``routing-feedback-skipped.v1`` topic and ``ModelRoutingFeedbackSkippedPayload``
    have been removed.

    Attributes:
        event_name: Literal discriminator for polymorphic deserialization.
        session_id: Session identifier string.
        outcome: Session outcome that triggered feedback (success or failed).
        feedback_status: Whether reinforcement was produced or skipped.
            ``"produced"`` means all guardrails passed and the feedback was emitted.
            ``"skipped"`` means at least one guardrail failed (see ``skip_reason``).
        skip_reason: Why reinforcement was skipped (e.g., NO_INJECTION,
            UNCLEAR_OUTCOME, BELOW_SCORE_THRESHOLD). None when
            ``feedback_status`` is ``"produced"``.
        correlation_id: Correlation ID for distributed tracing (OMN-6884: now required).
            Routing feedback is always emitted within a session context.
        emitted_at: Timestamp when the event was emitted (UTC).

    Example:
        >>> from datetime import UTC, datetime
        >>> from uuid import uuid4
        >>> event = ModelRoutingFeedbackPayload(
        ...     session_id="abc12345-1234-5678-abcd-1234567890ab",
        ...     correlation_id=uuid4(),
        ...     outcome="success",
        ...     feedback_status="produced",
        ...     skip_reason=None,
        ...     emitted_at=datetime(2025, 1, 15, 12, 30, 0, tzinfo=UTC),
        ... )
        >>> skipped = ModelRoutingFeedbackPayload(
        ...     session_id="abc12345-1234-5678-abcd-1234567890ab",
        ...     correlation_id=uuid4(),
        ...     outcome="unknown",
        ...     feedback_status="skipped",
        ...     skip_reason="NO_INJECTION",
        ...     emitted_at=datetime(2025, 1, 15, 12, 30, 0, tzinfo=UTC),
        ... )
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
    )

    event_name: Literal["routing.feedback"] = Field(
        default="routing.feedback",
        description="Event type discriminator for polymorphic deserialization",
    )
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier",
    )
    outcome: Literal["success", "failed", "abandoned", "unknown"] = Field(
        ...,
        description="Session outcome that triggered feedback",
    )
    feedback_status: Literal["produced", "skipped"] = Field(
        ...,
        description=(
            "Whether routing reinforcement was produced (all guardrails passed) "
            "or skipped (at least one guardrail failed). [OMN-2622]"
        ),
    )
    skip_reason: str | None = Field(
        default=None,
        description=(
            "Why reinforcement was skipped (NO_INJECTION, UNCLEAR_OUTCOME, "
            "BELOW_SCORE_THRESHOLD). None when feedback_status is 'produced'. [OMN-2622]"
        ),
    )
    correlation_id: UUID = Field(
        ...,
        description=(
            "Correlation ID propagated to the consumer for tracing. "
            "Required per OMN-6884: routing feedback is always emitted within "
            "a session context that has a correlation_id."
        ),
    )
    # Timestamps - MUST be explicitly injected (no default_factory for testability)
    # Uses TimezoneAwareDatetime for automatic timezone validation
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the event was emitted (UTC)",
    )

    @model_validator(mode="after")
    def validate_feedback_consistency(self) -> ModelRoutingFeedbackPayload:
        """Enforce feedback_status/skip_reason invariant.

        - ``feedback_status='produced'`` requires ``skip_reason=None``.
        - ``feedback_status='skipped'`` requires a non-empty ``skip_reason``.
        """
        if self.feedback_status == "produced" and self.skip_reason is not None:
            raise ValueError(
                "skip_reason must be None when feedback_status='produced'; "
                f"got skip_reason={self.skip_reason!r}"
            )
        if self.feedback_status == "skipped" and (
            self.skip_reason is None or not self.skip_reason.strip()
        ):
            raise ValueError(
                "skip_reason is required (non-empty string) when feedback_status='skipped'"
            )
        return self


# =============================================================================
# Prompt Events
# =============================================================================


class ModelHookPromptSubmittedPayload(BaseModel):
    """Event payload for user prompt submission.

    Emitted when a user submits a prompt in Claude Code (UserPromptSubmit hook).
    This event captures metadata about the prompt without storing the full
    prompt content (privacy-conscious design).

    Privacy Guidelines:
        - The prompt_preview field is automatically sanitized to redact common
          secret patterns (API keys, passwords, tokens, bearer tokens).
        - The preview is truncated to PROMPT_PREVIEW_MAX_LENGTH (100 chars) to
          minimize exposure of sensitive data.
        - Despite sanitization, treat prompt_preview as potentially containing
          sensitive information - apply appropriate access controls.
        - For maximum security, pre-sanitize prompts before event emission.
        - Implement appropriate data retention policies for events containing
          prompt_preview data.

    Attributes:
        entity_id: Session identifier as UUID (partition key for ordering).
        session_id: Session identifier string.
        correlation_id: Correlation ID for distributed tracing.
        causation_id: ID of the previous event in the session chain.
        emitted_at: Timestamp when the hook emitted this event (UTC).
        prompt_id: Unique identifier for this specific prompt.
        prompt_preview: Sanitized and truncated preview of the prompt (max 100 chars).
            Automatically redacts common secret patterns. See _sanitize_prompt_preview.
        prompt_length: Total character count of the original (unsanitized) prompt.
        detected_intent: Classified intent if available (workflow, question, etc.).

    Example:
        >>> from datetime import UTC, datetime
        >>> from uuid import uuid4
        >>> session_id = uuid4()
        >>> event = ModelHookPromptSubmittedPayload(
        ...     entity_id=session_id,
        ...     session_id=str(session_id),
        ...     correlation_id=session_id,
        ...     causation_id=uuid4(),
        ...     emitted_at=datetime(2025, 1, 15, 12, 5, 0, tzinfo=UTC),
        ...     prompt_id=uuid4(),
        ...     prompt_preview="Fix the bug in the authentication...",
        ...     prompt_length=150,
        ...     detected_intent="fix",
        ... )
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        from_attributes=True,
    )

    # Entity identification (partition key)
    entity_id: UUID = Field(
        ...,
        description="Session identifier as UUID (partition key for ordering)",
    )
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier string",
    )

    # Tracing and causation
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )
    causation_id: UUID = Field(
        ...,
        description="ID of the previous event in the session chain",
    )

    # Task binding for cross-session correlation (OMN-6851)
    task_id: str | None = Field(
        default=None,
        description=(
            "Stable task identifier (e.g., 'OMN-1234') that persists across session "
            "restarts. Set via ONEX_TASK_ID env var or 'set-session' command."
        ),
        max_length=64,
    )

    # Timestamps - MUST be explicitly injected (no default_factory for testability)
    # Uses TimezoneAwareDatetime for automatic timezone validation
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the hook emitted this event (UTC)",
    )

    # Prompt-specific fields
    prompt_id: UUID = Field(
        ...,
        description="Unique identifier for this specific prompt",
    )
    prompt_preview: str = Field(
        ...,
        max_length=PROMPT_PREVIEW_MAX_LENGTH,
        description=(
            "Sanitized and truncated preview of the prompt (max 100 chars). "
            "Common secret patterns are automatically redacted. "
            "PRIVACY WARNING: Despite sanitization, may still contain sensitive data. "
            "Apply appropriate access controls and data retention policies."
        ),
    )
    prompt_length: int = Field(
        ...,
        ge=0,
        description="Total character count of the original (unsanitized) prompt",
    )
    detected_intent: str | None = Field(
        default=None,
        description="Classified intent if available (workflow, question, fix, etc.)",
    )
    action_description: str = Field(
        default="",
        max_length=160,
        description=(
            "Human-readable description of this event for consumer display. "
            "Format: 'Prompt: {first_80_chars}'. Empty default is safe for "
            "unupdated emitters. See OMN-3297."
        ),
    )

    @field_validator("prompt_preview", mode="before")
    @classmethod
    def sanitize_prompt_preview(cls, v: object) -> str | object:
        """Sanitize prompt preview for privacy safety.

        This validator automatically:
        1. Redacts common secret patterns (API keys, passwords, tokens)
        2. Truncates to PROMPT_PREVIEW_MAX_LENGTH with "..." suffix

        Args:
            v: The raw prompt preview value (any type before validation).

        Returns:
            Sanitized and truncated preview string, or original value if not a string.
        """
        if not isinstance(v, str):
            return v  # Let Pydantic handle type validation
        return _sanitize_prompt_preview(v)


# =============================================================================
# Tool Events
# =============================================================================


class ModelHookToolExecutedPayload(BaseModel):
    """Event payload for tool execution (PostToolUse hook).

    Emitted after a tool completes execution in Claude Code. This event
    captures tool execution metadata for observability and learning.

    Attributes:
        entity_id: Session identifier as UUID (partition key for ordering).
        session_id: Session identifier string.
        correlation_id: Correlation ID for distributed tracing.
        causation_id: ID of the prompt event that triggered this tool use.
        emitted_at: Timestamp when the hook emitted this event (UTC).
        tool_execution_id: Unique identifier for this tool execution.
        tool_name: Name of the tool (Read, Write, Edit, Bash, etc.).
        success: Whether the tool execution succeeded.
        duration_ms: Tool execution duration in milliseconds.
        summary: Brief summary of the tool execution result.

    Example:
        >>> from datetime import UTC, datetime
        >>> from uuid import uuid4
        >>> session_id = uuid4()
        >>> event = ModelHookToolExecutedPayload(
        ...     entity_id=session_id,
        ...     session_id=str(session_id),
        ...     correlation_id=session_id,
        ...     causation_id=uuid4(),
        ...     emitted_at=datetime(2025, 1, 15, 12, 5, 30, tzinfo=UTC),
        ...     tool_execution_id=uuid4(),
        ...     tool_name="Read",
        ...     success=True,
        ...     duration_ms=45,
        ...     summary="Read 150 lines from /workspace/src/main.py",
        ... )
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        from_attributes=True,
    )

    # Entity identification (partition key)
    entity_id: UUID = Field(
        ...,
        description="Session identifier as UUID (partition key for ordering)",
    )
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier string",
    )

    # Tracing and causation
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )
    causation_id: UUID = Field(
        ...,
        description="ID of the prompt event that triggered this tool use",
    )

    # Task binding for cross-session correlation (OMN-6851)
    task_id: str | None = Field(
        default=None,
        description=(
            "Stable task identifier (e.g., 'OMN-1234') that persists across session "
            "restarts. Set via ONEX_TASK_ID env var or 'set-session' command."
        ),
        max_length=64,
    )

    # Timestamps - MUST be explicitly injected (no default_factory for testability)
    # Uses TimezoneAwareDatetime for automatic timezone validation
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the hook emitted this event (UTC)",
    )

    # Tool execution-specific fields
    tool_execution_id: UUID = Field(
        ...,
        description="Unique identifier for this tool execution",
    )
    tool_name: str = Field(
        ...,
        min_length=1,
        description="Name of the tool (Read, Write, Edit, Bash, Grep, Glob, Task, etc.)",
    )
    success: bool = Field(
        default=True,
        description="Whether the tool execution succeeded",
    )
    duration_ms: int | None = Field(
        default=None,
        ge=0,
        le=3600000,  # Max 1 hour (3,600,000 milliseconds)
        description="Tool execution duration in milliseconds (max 1 hour)",
    )
    # PRIVACY: summary may contain file paths, code snippets, or error messages
    # that could include sensitive data. Apply same caution as prompt_preview.
    summary: str | None = Field(
        default=None,
        max_length=500,
        description=(
            "Brief summary of the tool execution result. "
            "PRIVACY: May contain file paths, code snippets, or error messages "
            "with sensitive data. Not automatically sanitized - producers should "
            "avoid including secrets. Apply appropriate access controls."
        ),
    )
    action_description: str = Field(
        default="",
        max_length=160,
        description=(
            "Human-readable description of this tool execution for consumer display. "
            "Format varies by tool: 'Read: {basename}', 'Bash: {first_60_chars}', "
            "'Glob: {pattern}', 'Grep: {pattern}', '{ToolName}: unknown'. "
            "Empty default is safe for unupdated emitters. See OMN-3297."
        ),
    )


# =============================================================================
# Context Injection Events
# =============================================================================


class ModelHookContextInjectedPayload(BaseModel):
    """Event payload for context injection during session enrichment.

    Emitted when context is injected into a Claude Code session, typically
    during UserPromptSubmit to enrich the session with relevant patterns,
    historical data, or domain-specific context.

    Attributes:
        entity_id: Session identifier as UUID (partition key for ordering).
        session_id: Session identifier string.
        correlation_id: Correlation ID for distributed tracing.
        causation_id: ID of the prompt event that triggered context injection.
        emitted_at: Timestamp when the hook emitted this event (UTC).
        context_source: Source from which context was retrieved.
        pattern_count: Number of patterns injected (0-100).
        context_size_bytes: Size of injected context in bytes (0-50000).
        agent_domain: Domain of the agent if context is domain-specific.
        min_confidence_threshold: Minimum confidence threshold for pattern inclusion.
        retrieval_duration_ms: Time taken to retrieve context in milliseconds.

    Example:
        >>> from datetime import UTC, datetime
        >>> from uuid import uuid4
        >>> session_id = uuid4()
        >>> event = ModelHookContextInjectedPayload(
        ...     entity_id=session_id,
        ...     session_id=str(session_id),
        ...     correlation_id=session_id,
        ...     causation_id=uuid4(),
        ...     emitted_at=datetime(2025, 1, 15, 12, 5, 0, tzinfo=UTC),
        ...     context_source=ContextSource.RAG_QUERY,
        ...     pattern_count=5,
        ...     context_size_bytes=2048,
        ...     agent_domain="api-development",
        ...     min_confidence_threshold=0.8,
        ...     retrieval_duration_ms=150,
        ... )
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        from_attributes=True,
    )

    # Entity identification (partition key)
    entity_id: UUID = Field(
        ...,
        description="Session identifier as UUID (partition key for ordering)",
    )
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier string",
    )

    # Tracing and causation
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )
    causation_id: UUID = Field(
        ...,
        description="ID of the prompt event that triggered context injection",
    )

    # Task binding for cross-session correlation (OMN-6851)
    task_id: str | None = Field(
        default=None,
        description=(
            "Stable task identifier (e.g., 'OMN-1234') that persists across session "
            "restarts. Set via ONEX_TASK_ID env var or 'set-session' command."
        ),
        max_length=64,
    )

    # Timestamps - MUST be explicitly injected (no default_factory for testability)
    # Uses TimezoneAwareDatetime for automatic timezone validation
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the hook emitted this event (UTC)",
    )

    # Context injection-specific fields
    context_source: ContextSource = Field(
        ...,
        description="Source from which context was retrieved",
    )
    pattern_count: int = Field(
        ...,
        ge=0,
        le=100,
        description="Number of patterns injected (max 100)",
    )
    context_size_bytes: int = Field(
        ...,
        ge=0,
        le=50000,
        description="Size of injected context in bytes (max 50KB)",
    )
    agent_domain: str | None = Field(
        default=None,
        description="Domain of the agent if context is domain-specific",
    )
    min_confidence_threshold: float = Field(
        default=0.7,
        ge=0.0,
        le=1.0,
        description="Minimum confidence threshold for pattern inclusion",
    )
    retrieval_duration_ms: int = Field(
        ...,
        ge=0,
        le=10000,
        description="Time taken to retrieve context in milliseconds (max 10 seconds)",
    )
    action_description: str = Field(
        default="",
        max_length=160,
        description=(
            "Human-readable description of this context injection for consumer display. "
            "Format: 'Context: {pattern_count} patterns ({token_count} tokens)'. "
            "Empty default is safe for unupdated emitters. See OMN-3297."
        ),
    )

    # OMN-5548: Token count for savings estimation.
    # Actual tokens in injected patterns (via count_tokens/cl100k_base).
    # The downstream savings estimator multiplies this by regen_multiplier.
    tokens_injected: int = Field(
        default=0,
        ge=0,
        description=(
            "Actual token count of injected pattern text (cl100k_base). "
            "Used by the savings estimation pipeline. Zero when no patterns injected."
        ),
    )


# =============================================================================
# Validator Catch Events (OMN-5549)
# =============================================================================


class ModelValidatorCatchPayload(BaseModel):
    """Event payload emitted when a validator blocks or catches an issue.

    Published to ``onex.evt.omniclaude.validator-catch.v1`` by poly-enforcer
    (on dispatch block) and pre-commit/bash-guard hooks (on failure).

    The downstream savings estimator uses these events with severity-weighted
    attribution to quantify the value of automated validation.

    Attributes:
        session_id: Session identifier string.
        validator_type: Category of validator (pre_commit, ci_check, poly_enforcer, code_review).
        validator_name: Specific validator name (e.g. "ruff", "mypy", "poly-enforcer-agent-type").
        catch_description: Human-readable description of what was caught.
        severity: Severity level of the catch (error or warning).
        timestamp_iso: ISO-8601 timestamp when the catch occurred.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
    )

    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier string",
    )
    # OMN-6884: correlation_id was missing. Validator catches always occur
    # within a session context, so correlation_id is required for tracing.
    correlation_id: str = Field(
        ...,
        description=(
            "Correlation ID for distributed tracing. Required per OMN-6884: "
            "validator catches always occur within a session context."
        ),
    )
    validator_type: str = Field(
        ...,
        description="Category: pre_commit | ci_check | poly_enforcer | code_review",
    )
    validator_name: str = Field(
        ...,
        description="Specific validator name (e.g. ruff, mypy, poly-enforcer-agent-type)",
    )
    catch_description: str = Field(
        ...,
        max_length=500,
        description="Human-readable description of what was caught",
    )
    severity: str = Field(
        ...,
        description="Severity level: error | warning",
    )
    timestamp_iso: str = Field(
        ...,
        description="ISO-8601 timestamp when the catch occurred",
    )


# =============================================================================
# Injection Metrics Events (OMN-1889)
# =============================================================================


class ModelContextUtilizationPayload(BaseModel):
    """Event payload for context utilization measurement.

    Tracks whether injected context was actually used in Claude's response
    by comparing identifiers between injected context and response text.

    Attributes:
        entity_id: Session identifier as UUID (partition key for ordering).
        session_id: Session identifier string.
        correlation_id: Correlation ID for distributed tracing.
        causation_id: ID of the event that triggered this measurement.
        emitted_at: Timestamp when the event was emitted (UTC).
        cohort: Experiment cohort assignment ("treatment" or "control").
            Required by omnidash isExtractionBaseEvent() type guard.
        injection_occurred: Whether context was actually injected this session.
        agent_name: Selected agent name for this session.
        utilization_score: Ratio of reused identifiers (0.0-1.0).
        method: Detection method used ("identifier_overlap" or "timeout_fallback").
        injected_count: Number of identifiers found in injected context.
        reused_count: Number of injected identifiers found in response.
        detection_duration_ms: Time taken for utilization detection.
        user_visible_latency_ms: Total user-visible hook latency in milliseconds.
        cache_hit: Whether patterns were served from cache (vs database).
        patterns_count: Number of patterns injected this session.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        from_attributes=True,
    )

    # Entity identification (partition key)
    entity_id: UUID = Field(
        ...,
        description="Session identifier as UUID (partition key for ordering)",
    )
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier string",
    )

    # Tracing and causation
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )
    causation_id: UUID = Field(
        ...,
        description="ID of the event that triggered this measurement",
    )

    # Timestamps
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the event was emitted (UTC)",
    )

    # Extraction pipeline fields — required by omnidash isExtractionBaseEvent() type guard
    cohort: str = Field(
        ...,
        min_length=1,
        description=(
            "Experiment cohort assignment ('treatment' or 'control'). "
            "Required by omnidash isExtractionBaseEvent() type guard."
        ),
    )
    injection_occurred: bool = Field(
        ...,
        description="Whether context was actually injected (patterns_count > 0)",
    )
    agent_name: str | None = Field(
        default=None,
        description="Selected agent name for this session (e.g. 'agent-api-architect')",
    )
    user_visible_latency_ms: int | None = Field(
        default=None,
        ge=0,
        le=600000,
        description="Total user-visible hook latency in milliseconds",
    )
    cache_hit: bool = Field(
        default=False,
        description="Whether patterns were served from cache (vs database)",
    )
    patterns_count: int = Field(
        default=0,
        ge=0,
        description="Number of patterns injected this session",
    )

    # Utilization metrics
    utilization_score: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Ratio of reused identifiers (0.0 = none used, 1.0 = all used)",
    )
    method: Literal["identifier_overlap", "timeout_fallback", "error_fallback"] = Field(
        ...,
        description="Detection method: 'identifier_overlap', 'timeout_fallback', or 'error_fallback'",
    )
    injected_count: int = Field(
        ...,
        ge=0,
        description="Number of identifiers found in injected context",
    )
    reused_count: int = Field(
        ...,
        ge=0,
        description="Number of injected identifiers found in response",
    )
    detection_duration_ms: int = Field(
        ...,
        ge=0,
        le=1000,
        description="Time taken for utilization detection in milliseconds (max 1 second)",
    )


class ModelAgentMatchPayload(BaseModel):
    """Event payload for agent routing accuracy measurement.

    Tracks how well agent routing matched expected behavior, enabling
    feedback loops for routing improvement.

    Attributes:
        entity_id: Session identifier as UUID (partition key for ordering).
        session_id: Session identifier string.
        correlation_id: Correlation ID for distributed tracing.
        causation_id: ID of the routing event being evaluated.
        emitted_at: Timestamp when the event was emitted (UTC).
        cohort: Experiment cohort assignment ("treatment" or "control").
            Required by omnidash isExtractionBaseEvent() type guard.
        selected_agent: Agent that was selected by routing.
        expected_agent: Expected agent (from feedback or heuristics), if known.
        match_grade: Quality of match ("exact", "partial", "mismatch", "unknown").
        agent_match_score: Graded accuracy of agent selection vs session signals (0.0-1.0).
        confidence: Routing confidence score from the router (0.0-1.0).
        routing_method: Method used for routing ("event_routing", "fallback", "cache").
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        from_attributes=True,
    )

    # Entity identification (partition key)
    entity_id: UUID = Field(
        ...,
        description="Session identifier as UUID (partition key for ordering)",
    )
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier string",
    )

    # Tracing and causation
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )
    causation_id: UUID = Field(
        ...,
        description="ID of the routing event being evaluated",
    )

    # Timestamps
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the event was emitted (UTC)",
    )

    # Extraction pipeline field — required by omnidash isExtractionBaseEvent() type guard
    cohort: str = Field(
        ...,
        min_length=1,
        description=(
            "Experiment cohort assignment ('treatment' or 'control'). "
            "Required by omnidash isExtractionBaseEvent() type guard."
        ),
    )

    # Agent match metrics
    selected_agent: str = Field(
        ...,
        min_length=1,
        description="Agent that was selected by routing",
    )
    expected_agent: str | None = Field(
        default=None,
        description="Expected agent from feedback or heuristics, if known",
    )
    match_grade: Literal["exact", "partial", "mismatch", "unknown"] = Field(
        ...,
        description="Quality of match: 'exact', 'partial', 'mismatch', or 'unknown'",
    )
    agent_match_score: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description=(
            "Graded accuracy of agent selection vs session signals (0.0-1.0). "
            "Computed by calculate_agent_match_score() comparing agent triggers "
            "against observed session context signals."
        ),
    )
    confidence: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Routing confidence score from the router",
    )
    routing_method: Literal["event_routing", "fallback", "cache"] = Field(
        ...,
        description="Routing method: 'event_routing', 'fallback', or 'cache'",
    )


class ModelLatencyBreakdownPayload(BaseModel):
    """Event payload for detailed hook latency breakdown.

    Provides fine-grained timing for each phase of hook execution to
    identify performance bottlenecks and optimize hook performance.

    Attributes:
        entity_id: Session identifier as UUID (partition key for ordering).
        session_id: Session identifier string.
        correlation_id: Correlation ID for distributed tracing.
        causation_id: ID of the prompt event being measured.
        emitted_at: Timestamp when the event was emitted (UTC).
        cohort: Experiment cohort assignment ("treatment" or "control").
            Required by omnidash isExtractionBaseEvent() type guard.
        routing_time_ms: Time spent on agent routing (renamed from routing_ms).
        retrieval_time_ms: Time spent loading patterns from database.
        injection_time_ms: Time spent on context/pattern injection (renamed from context_injection_ms).
        intelligence_request_ms: Time spent on intelligence requests (optional).
        total_hook_ms: Total hook execution time.
        user_visible_latency_ms: User-visible latency from prompt submit to hook completion
            (renamed from user_perceived_ms).
        cache_hit: Whether patterns were served from cache (vs database).
        agent_load_ms: Time spent loading agent YAML (retained for observability).
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        from_attributes=True,
    )

    # Entity identification (partition key)
    entity_id: UUID = Field(
        ...,
        description="Session identifier as UUID (partition key for ordering)",
    )
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier string",
    )

    # Tracing and causation
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )
    causation_id: UUID = Field(
        ...,
        description="ID of the prompt event being measured",
    )

    # Timestamps
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the event was emitted (UTC)",
    )

    # Extraction pipeline field — required by omnidash isExtractionBaseEvent() type guard
    cohort: str = Field(
        ...,
        min_length=1,
        description=(
            "Experiment cohort assignment ('treatment' or 'control'). "
            "Required by omnidash isExtractionBaseEvent() type guard."
        ),
    )

    # Latency breakdown — field names aligned with omnidash latency_breakdowns table
    routing_time_ms: int = Field(
        ...,
        ge=0,
        le=60000,
        description="Time spent on agent routing in milliseconds",
    )
    retrieval_time_ms: int | None = Field(
        default=None,
        ge=0,
        le=60000,
        description="Time spent loading patterns from database in milliseconds",
    )
    injection_time_ms: int = Field(
        ...,
        ge=0,
        le=60000,
        description="Time spent on context/pattern injection in milliseconds",
    )
    intelligence_request_ms: int | None = Field(
        default=None,
        ge=0,
        le=60000,
        description="Time spent on intelligence requests in milliseconds (optional)",
    )
    total_hook_ms: int = Field(
        ...,
        ge=0,
        le=600000,
        description="Total hook execution time in milliseconds",
    )
    user_visible_latency_ms: int | None = Field(
        default=None,
        ge=0,
        le=600000,
        description="User-visible latency from prompt submit to hook completion in milliseconds",
    )
    cache_hit: bool = Field(
        default=False,
        description="Whether patterns were served from cache (vs database)",
    )
    agent_load_ms: int = Field(
        default=0,
        ge=0,
        le=60000,
        description="Time spent loading agent YAML in milliseconds (observability only)",
    )


# =============================================================================
# Manifest Injection Events
# =============================================================================


class ModelHookManifestInjectedPayload(BaseModel):
    """Event payload for agent manifest injection during UserPromptSubmit.

    Emitted when an agent manifest (YAML) is loaded and injected into the session.
    This provides observability into which agents are being loaded, how long it takes,
    and whether the injection succeeds.

    Attributes:
        entity_id: Session identifier as UUID (partition key for ordering).
        session_id: Session identifier string.
        correlation_id: Correlation ID for distributed tracing.
        causation_id: ID of the prompt event that triggered manifest injection.
        emitted_at: Timestamp when the hook emitted this event (UTC).
        agent_name: Name of the agent being loaded (e.g., "agent-api-architect").
        agent_domain: Domain of the agent (e.g., "api-development", "testing").
        injection_success: Whether the manifest injection succeeded.
        injection_duration_ms: Time to load and inject manifest in milliseconds.
        yaml_path: Path to the agent YAML file (optional, for debugging).
        agent_version: Version of the agent definition if specified.
        agent_capabilities: List of capabilities from the agent manifest.
        routing_source: How the agent was selected (explicit, fuzzy_match, fallback).
        error_message: Error details if injection failed.
        error_type: Error classification if injection failed.

    Example:
        >>> from datetime import UTC, datetime
        >>> from uuid import uuid4
        >>> session_id = uuid4()
        >>> event = ModelHookManifestInjectedPayload(
        ...     entity_id=session_id,
        ...     session_id=str(session_id),
        ...     correlation_id=session_id,
        ...     causation_id=uuid4(),
        ...     emitted_at=datetime(2025, 1, 15, 12, 5, 0, tzinfo=UTC),
        ...     agent_name="agent-api-architect",
        ...     agent_domain="api-development",
        ...     injection_success=True,
        ...     injection_duration_ms=45,
        ...     yaml_path="/path/to/agent-api-architect.yaml",
        ...     routing_source="explicit",
        ... )
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        from_attributes=True,
    )

    # Entity identification (partition key)
    entity_id: UUID = Field(
        ...,
        description="Session identifier as UUID (partition key for ordering)",
    )
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier string",
    )

    # Tracing and causation
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )
    causation_id: UUID = Field(
        ...,
        description="ID of the prompt event that triggered manifest injection",
    )

    # Task binding for cross-session correlation (OMN-6851)
    task_id: str | None = Field(
        default=None,
        description=(
            "Stable task identifier (e.g., 'OMN-1234') that persists across session "
            "restarts. Set via ONEX_TASK_ID env var or 'set-session' command."
        ),
        max_length=64,
    )

    # Timestamps
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the hook emitted this event (UTC)",
    )

    # Agent identification
    agent_name: str = Field(
        ...,
        min_length=1,
        description="Name of the agent being loaded",
    )
    agent_domain: str = Field(
        ...,
        min_length=1,
        description="Domain of the agent",
    )

    # Injection result
    injection_success: bool = Field(
        ...,
        description="Whether the manifest injection succeeded",
    )
    injection_duration_ms: int = Field(
        ...,
        ge=0,
        le=60000,
        description="Time to load and inject manifest in milliseconds",
    )

    # Optional metadata
    yaml_path: str | None = Field(
        default=None,
        description="Path to the agent YAML file",
    )
    agent_version: str | None = Field(
        default=None,
        description="Version of the agent definition",
    )
    agent_capabilities: list[str] | None = Field(
        default=None,
        description="List of capabilities from the agent manifest",
    )
    routing_source: str | None = Field(
        default=None,
        description="How the agent was selected (explicit, fuzzy_match, fallback)",
    )

    # Error tracking
    error_message: str | None = Field(
        default=None,
        description="Error details if injection failed",
    )
    error_type: str | None = Field(
        default=None,
        description="Error classification if injection failed",
    )

    @field_validator("correlation_id", mode="after")
    @classmethod
    def validate_correlation_id_not_nil(cls, v: UUID) -> UUID:
        """Ensure correlation_id is an explicit, non-nil UUID.

        Manifest events are critical for distributed tracing. A nil UUID
        (00000000-0000-0000-0000-000000000000) would break correlation
        chains and must be rejected. This enforces that callers provide
        a meaningful correlation identifier, not just a structurally valid one.

        Args:
            v: The correlation_id UUID value to validate.

        Returns:
            The validated UUID if non-nil.

        Raises:
            ValueError: If correlation_id is a nil UUID.
        """
        if v.int == 0:
            raise ValueError(
                "correlation_id must not be a nil UUID for manifest events; "
                "manifest injection requires explicit correlation for distributed tracing"
            )
        return v


# =============================================================================
# Static Context Edit Detection Events (OMN-2237)
# =============================================================================


class ModelChangedFileRecord(BaseModel):
    """Record describing a single changed static context file.

    Embedded as a list element inside ModelStaticContextEditDetectedPayload.

    Attributes:
        file_path: Absolute path to the changed file.
        is_versioned: True if the file is tracked by git.
        git_diff_stat: One-line ``git diff --stat`` summary for versioned files.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="ignore",
        from_attributes=True,
    )

    file_path: str = Field(
        ...,
        min_length=1,
        description="Absolute path to the changed static context file",
    )
    is_versioned: bool = Field(
        ...,
        description="True if the file is tracked by git; False for non-versioned files",
    )
    git_diff_stat: str | None = Field(
        default=None,
        max_length=500,
        description="One-line git diff --stat summary (versioned files only)",
    )


class ModelStaticContextEditDetectedPayload(BaseModel):
    """Event payload for static context file change detection.

    Emitted when the SessionStart hook detects that one or more static context
    files have changed since the previous session.  Static context files include
    repo CLAUDE.md (versioned), ~/.claude/CLAUDE.md, memory files, and
    .local.md plugin configs (non-versioned).

    Versioned files use git diff for change detection; non-versioned files use
    SHA-256 hash comparison.

    Privacy Considerations:
        - ``changed_files`` contains only file paths and git stat summaries,
          never file content, to avoid leaking secrets.
        - The raw content snapshot (for non-versioned files) is stored locally
          in $ONEX_STATE_DIR/snapshots/ and is NOT included in this event.

    Attributes:
        entity_id: Session identifier as UUID (partition key for ordering).
        session_id: Session identifier string.
        correlation_id: Correlation ID for distributed tracing.
        causation_id: ID of the session.started event that triggered this scan.
        emitted_at: Timestamp when the hook emitted this event (UTC).
        changed_file_count: Number of files with detected changes.
        changed_files: List of changed file records (path + change metadata).

    Example:
        >>> from datetime import UTC, datetime
        >>> from uuid import uuid4
        >>> session_id = uuid4()
        >>> event = ModelStaticContextEditDetectedPayload(
        ...     entity_id=session_id,
        ...     session_id=str(session_id),
        ...     correlation_id=session_id,
        ...     causation_id=uuid4(),
        ...     emitted_at=datetime(2025, 1, 15, 12, 0, 0, tzinfo=UTC),
        ...     changed_file_count=2,
        ...     changed_files=[
        ...         ModelChangedFileRecord(
        ...             file_path="/home/user/.claude/CLAUDE.md",  # local-path-ok
        ...             is_versioned=False,
        ...         ),
        ...     ],
        ... )
    """

    model_config = ConfigDict(
        frozen=True,
        extra="ignore",
        from_attributes=True,
    )

    # Entity identification (partition key)
    entity_id: UUID = Field(
        ...,
        description="Session identifier as UUID (partition key for ordering)",
    )
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier string",
    )

    # Tracing and causation
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )
    causation_id: UUID = Field(
        ...,
        description="ID of the session.started event that triggered this scan",
    )

    # Timestamps - MUST be explicitly injected (no default_factory for testability)
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the hook emitted this event (UTC)",
    )

    # Change detection fields
    changed_file_count: int = Field(
        ...,
        ge=0,
        description="Number of static context files with detected changes",
    )
    changed_files: list[ModelChangedFileRecord] = Field(
        default_factory=list,
        description=(
            "List of changed static context file records. "
            "Contains only file paths and git stat summaries, never file content."
        ),
    )


# =============================================================================
# Hook Error Event (OMN-7157)
# =============================================================================


class EnumHookErrorTier(StrEnum):
    """Severity tier for hook errors."""

    INTERPRETER = "interpreter"  # Tier 1: wrong Python, import failures
    DEGRADED = "degraded"  # Tier 2: subsystem failed-open
    INTENTIONAL_BLOCK = "intentional_block"  # Tier 3: guard working as designed


class EnumHookErrorCategory(StrEnum):
    """Specific error category within a tier."""

    # Tier 1 - Interpreter
    IMPORT_ERROR = "import_error"
    TYPE_ERROR = "type_error"
    SYNTAX_ERROR = "syntax_error"
    # Tier 2 - Degraded
    TIMEOUT = "timeout"
    FUNCTIONAL_DEGRADATION = "functional_degradation"
    AUTH_DENIED = "auth_denied"
    # Tier 3 - Intentional blocks
    DOD_BLOCK = "dod_block"
    BASH_BLOCK = "bash_block"
    SCOPE_BLOCK = "scope_block"


class ModelHookErrorEvent(BaseModel):
    """Structured hook error event for Kafka emission."""

    model_config = ConfigDict(frozen=True, extra="forbid", from_attributes=True)

    event_id: str = Field(default_factory=lambda: str(uuid4()))
    hook_name: str
    error_tier: EnumHookErrorTier
    error_category: EnumHookErrorCategory
    error_message: str = Field(max_length=1000)
    session_id: str
    python_version: str = ""
    hook_script_path: str = ""
    execution_time_ms: int = 0
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the event was emitted (UTC)",
    )

    @property
    def fingerprint(self) -> str:
        """Deterministic fingerprint for deduplication: SHA256[:16] of hook_name + category + message.

        Note: Computed from the sanitized error_message stored in this model.
        The emitter must use the same sanitized value when pre-computing fingerprints
        for the payload to ensure consistency.
        """
        raw = f"{self.hook_name}:{self.error_category.value}:{self.error_message}"
        return hashlib.sha256(raw.encode()).hexdigest()[:16]


# =============================================================================
# Discriminated Union (for deserialization)
# =============================================================================


class ModelHookEventEnvelope(BaseModel):
    """Envelope wrapper for hook events with event type discriminator.

    This envelope wraps hook event payloads with metadata for Kafka transport.
    It includes the event type discriminator for polymorphic deserialization.

    Attributes:
        event_type: Discriminator for the event type (HookEventType enum).
        schema_version: Version of the event schema.
        source: Source service identifier.
        payload: The event payload (one of the hook payload types).

    Note:
        For direct Kafka publishing, you may serialize just the payload
        and include event_type in Kafka headers. This envelope is provided
        for scenarios requiring self-describing messages.

    Validation:
        The model_validator ensures that the event_type matches the payload type.
        For example, HookEventType.SESSION_STARTED requires a
        ModelHookSessionStartedPayload.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        from_attributes=True,
    )

    event_type: HookEventType = Field(
        ...,
        description="Event type discriminator (HookEventType enum)",
    )
    schema_version: Literal["1.0.0"] = Field(
        default="1.0.0",
        description="Version of the event schema",
    )
    source: Literal["omniclaude"] = Field(
        default="omniclaude",
        description="Source service identifier",
    )

    # Payload - using Annotated union with discriminator would require
    # a discriminator field in each payload. For simplicity, we use
    # the outer event_type as discriminator and validate consistency.
    payload: (
        ModelHookSessionStartedPayload
        | ModelHookSessionEndedPayload
        | ModelHookPromptSubmittedPayload
        | ModelHookToolExecutedPayload
        | ModelHookContextInjectedPayload
        | ModelContextUtilizationPayload
        | ModelAgentMatchPayload
        | ModelLatencyBreakdownPayload
        | ModelHookManifestInjectedPayload
        | ModelStaticContextEditDetectedPayload
    ) = Field(
        ...,
        description="The event payload",
    )

    @model_validator(mode="after")
    def validate_event_type_matches_payload(self) -> ModelHookEventEnvelope:
        """Validate that event_type matches the payload type.

        This ensures type safety by verifying that the discriminator value
        (event_type) corresponds to the correct payload model.

        Returns:
            Self if validation passes.

        Raises:
            ValueError: If event_type does not match the payload type.
        """
        expected_types: dict[HookEventType, type] = {
            HookEventType.SESSION_STARTED: ModelHookSessionStartedPayload,
            HookEventType.SESSION_ENDED: ModelHookSessionEndedPayload,
            HookEventType.PROMPT_SUBMITTED: ModelHookPromptSubmittedPayload,
            HookEventType.TOOL_EXECUTED: ModelHookToolExecutedPayload,
            HookEventType.CONTEXT_INJECTED: ModelHookContextInjectedPayload,
            HookEventType.CONTEXT_UTILIZATION: ModelContextUtilizationPayload,
            HookEventType.AGENT_MATCH: ModelAgentMatchPayload,
            HookEventType.LATENCY_BREAKDOWN: ModelLatencyBreakdownPayload,
            HookEventType.MANIFEST_INJECTED: ModelHookManifestInjectedPayload,
            HookEventType.STATIC_CONTEXT_EDIT_DETECTED: ModelStaticContextEditDetectedPayload,
        }
        expected = expected_types.get(self.event_type)
        if expected and not isinstance(self.payload, expected):
            raise ValueError(
                f"event_type {self.event_type} requires payload type {expected.__name__}, "
                f"got {type(self.payload).__name__}"
            )
        return self


# Type alias for discriminated union of all hook payloads
ModelHookPayload = Annotated[
    ModelHookSessionStartedPayload
    | ModelHookSessionEndedPayload
    | ModelHookPromptSubmittedPayload
    | ModelHookToolExecutedPayload
    | ModelHookContextInjectedPayload
    | ModelContextUtilizationPayload
    | ModelAgentMatchPayload
    | ModelLatencyBreakdownPayload
    | ModelHookManifestInjectedPayload
    | ModelStaticContextEditDetectedPayload,
    Field(description="Union of all hook event payload types"),
]


# =============================================================================
# Agent Status Events (OMN-1848)
# =============================================================================


class EnumAgentState(StrEnum):
    """Closed enum for agent lifecycle states. Schema version: 1.

    These states are intentionally minimal and closed.
    Adding new states is a BREAKING CHANGE requiring version increment
    and consumer updates.
    """

    IDLE = "idle"
    WORKING = "working"
    BLOCKED = "blocked"
    AWAITING_INPUT = "awaiting_input"
    FINISHED = "finished"
    ERROR = "error"


# NOTE: Not included in ModelHookEventEnvelope — emitted directly via emit daemon, not envelope-wrapped.
class ModelAgentStatusPayload(BaseModel):
    """Event payload for agent status reporting.

    Emitted by agents to report their current lifecycle state via the
    emit daemon. This is an OBSERVATIONAL event — it must never directly
    cause state mutation without passing through a reducer.

    Defined locally in omniclaude (not omnibase_core) per OMN-1848.
    Designed for easy promotion to omnibase_core when OMN-1847 is completed.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
    )

    # Identity
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )
    agent_name: str = Field(
        ...,
        min_length=1,
        description="Name of the reporting agent",
    )
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier for ordering",
    )
    agent_instance_id: str | None = Field(
        default=None,
        description="Durable instance ID to disambiguate parallel agents with same name",
    )

    # Task binding for cross-session correlation (OMN-6851)
    task_id: str | None = Field(
        default=None,
        description=(
            "Stable task identifier (e.g., 'OMN-1234') that persists across session "
            "restarts. Set via ONEX_TASK_ID env var or 'set-session' command."
        ),
        max_length=64,
    )

    # State
    state: EnumAgentState = Field(
        ...,
        description="Current agent lifecycle state",
    )
    schema_version: Literal[1] = Field(
        default=1,
        description="Schema version for forward compatibility",
    )
    message: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Human-readable status message (max 500 chars)",
    )

    # Optional progress
    progress: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Progress 0.0-1.0, monotonic within a task",
    )
    current_phase: str | None = Field(
        default=None,
        description="Current workflow phase (e.g., 'research', 'implementation')",
    )
    current_task: str | None = Field(
        default=None,
        description="Current task description",
    )
    blocking_reason: str | None = Field(
        default=None,
        description="Why the agent is blocked (for notification routing)",
    )

    # Timestamps — MUST be explicitly injected (no default_factory)
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the status was emitted (UTC). Must be explicitly injected.",
    )

    # Metadata — default_factory=dict creates a fresh dict per instance.
    # The model is frozen (field reassignment blocked), but dict values
    # remain mutable after construction (e.g., payload.metadata["k"] = "v").
    metadata: dict[str, str] = Field(
        default_factory=dict,
        description="Additional string metadata (new dict per instance)",
    )


# =============================================================================
# LLM Routing Observability Events (OMN-2273)
# =============================================================================


class ModelLlmRoutingDecisionPayload(BaseModel):
    """Event payload for LLM-based routing decisions.

    Emitted after a successful LLM routing decision to provide full
    observability into the routing pipeline, including a determinism
    audit comparing LLM and fuzzy-matching selections.

    Attributes:
        session_id: Session identifier (partition key).
        correlation_id: Correlation ID for distributed tracing.
        emitted_at: Timestamp when the event was emitted (UTC).
        selected_agent: Agent chosen by LLM routing.
        llm_confidence: Confidence score from the LLM selection (0.0-1.0).
        llm_latency_ms: Time spent on the LLM HTTP call in milliseconds.
        fallback_used: True when the LLM fell back to the fuzzy top candidate.
        model_used: Model identifier used for routing (e.g. "Qwen2.5-14B").
        fuzzy_top_candidate: Top candidate from fuzzy matching (for audit).
        llm_selected_candidate: Agent name the LLM returned before validation.
        agreement: True when LLM and fuzzy top candidates agree.
        routing_prompt_version: Prompt template version for longitudinal comparison.

    Note:
        ``extra="ignore"`` is intentional — the payload dict assembled in
        route_via_events_wrapper may carry additional keys that are not
        needed by this schema. Ignoring extras avoids breaking the hook
        when the routing result dict gains new fields.

    Example:
        >>> from datetime import UTC, datetime
        >>> from uuid import uuid4
        >>> event = ModelLlmRoutingDecisionPayload(
        ...     session_id="abc12345-1234-5678-abcd-1234567890ab",
        ...     correlation_id=uuid4(),
        ...     emitted_at=datetime(2025, 1, 15, 12, 5, 0, tzinfo=UTC),
        ...     selected_agent="agent-api-architect",
        ...     llm_confidence=0.92,
        ...     llm_latency_ms=45,
        ...     fallback_used=False,
        ...     model_used="Qwen2.5-14B",
        ...     fuzzy_top_candidate="agent-api-architect",
        ...     llm_selected_candidate="agent-api-architect",
        ...     agreement=True,
        ...     routing_prompt_version="1.0.0",
        ... )
    """

    model_config = ConfigDict(
        frozen=True,
        extra="ignore",
        from_attributes=True,
    )

    # Identity / tracing
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier (partition key for Kafka ordering)",
    )
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )

    # Timestamps — MUST be explicitly injected (no default_factory for testability)
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the event was emitted (UTC)",
    )

    # LLM routing outcome
    selected_agent: str = Field(
        ...,
        min_length=1,
        description="Agent chosen by LLM routing",
    )
    llm_confidence: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Confidence score from the LLM selection",
    )
    llm_latency_ms: int = Field(
        ...,
        ge=0,
        le=60000,
        description="Time spent on the LLM HTTP call in milliseconds",
    )
    fallback_used: bool = Field(
        ...,
        description="True when the LLM fell back to the fuzzy top candidate",
    )
    model_used: str = Field(
        ...,
        min_length=1,
        description="Model identifier used for routing (e.g. 'Qwen2.5-14B')",
    )

    # Determinism audit fields
    fuzzy_top_candidate: str | None = Field(
        default=None,
        description="Top candidate from fuzzy matching, for LLM/fuzzy agreement audit",
    )
    llm_selected_candidate: str | None = Field(
        default=None,
        description="Raw agent name the LLM returned before validation/fallback",
    )
    agreement: bool = Field(
        default=False,
        description="True when LLM selection and fuzzy top candidate agree",
    )

    # Longitudinal comparison
    routing_prompt_version: str = Field(
        ...,
        min_length=1,
        description="Routing prompt template version for longitudinal regression comparison",
    )


class ModelLlmRoutingFallbackPayload(BaseModel):
    """Event payload emitted when LLM routing falls back to fuzzy matching.

    Emitted when the LLM routing path (``_route_via_llm``) returns None,
    causing the pipeline to fall through to fuzzy candidate matching.
    Provides observability into why the LLM path was skipped.

    Attributes:
        session_id: Session identifier (partition key).
        correlation_id: Correlation ID for distributed tracing.
        emitted_at: Timestamp when the event was emitted (UTC).
        fallback_reason: Human-readable reason for the fallback.
        llm_url: LLM endpoint URL that was attempted (if known).
        routing_prompt_version: Prompt template version for correlation.

    Note:
        ``extra="ignore"`` is intentional — the routing result dict may
        carry keys that are not relevant to this payload.

    Example:
        >>> from datetime import UTC, datetime
        >>> from uuid import uuid4
        >>> event = ModelLlmRoutingFallbackPayload(
        ...     session_id="abc12345-1234-5678-abcd-1234567890ab",
        ...     correlation_id=uuid4(),
        ...     emitted_at=datetime(2025, 1, 15, 12, 5, 0, tzinfo=UTC),
        ...     fallback_reason="LLM endpoint unhealthy",
        ...     llm_url="http://llm-server:8200",
        ...     routing_prompt_version="1.0.0",
        ... )
    """

    model_config = ConfigDict(
        frozen=True,
        extra="ignore",
        from_attributes=True,
    )

    # Identity / tracing
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier (partition key for Kafka ordering)",
    )
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )

    # Timestamps — MUST be explicitly injected (no default_factory for testability)
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the event was emitted (UTC)",
    )

    # Fallback details
    fallback_reason: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Human-readable reason for the fallback (e.g. 'LLM endpoint unhealthy')",
    )
    llm_url: str | None = Field(
        default=None,
        description="LLM endpoint URL that was attempted, if known",
    )
    routing_prompt_version: str = Field(
        ...,
        min_length=1,
        description="Routing prompt template version for correlation",
    )


class ModelTaskDelegatedPayload(BaseModel):
    """Event payload for task delegation with quality gate result (OMN-2281).

    Emitted after each delegation attempt — whether the quality gate passed
    or failed — to allow tracking of delegation success rate (golden metric: >80%).

    Attributes:
        session_id: Session identifier for correlation.
        correlation_id: Correlation ID for distributed tracing.
        emitted_at: Timestamp when the event was emitted (UTC). Must be injected explicitly.
        task_type: TaskIntent value (document, test, research).
        delegated_to: Model identifier that received the delegated task.
        delegated_by: Handler/endpoint that initiated the delegation.
        quality_gate_passed: True when the heuristic quality check succeeded.
        quality_gate_reason: Human-readable reason for quality gate failure (max 200 chars).
        delegation_success: True when delegation produced a usable response.
        cost_savings_usd: Estimated cost savings compared to primary model (>= 0.0).
        delegation_latency_ms: Total delegation wall-clock time in milliseconds (>= 0).

    Note:
        ``extra="ignore"`` is intentional — the delegation result dict may carry
        additional keys (e.g., debug fields) that are not needed by this schema.

    Example:
        >>> from datetime import UTC, datetime
        >>> from uuid import uuid4
        >>> event = ModelTaskDelegatedPayload(
        ...     session_id="abc12345-1234-5678-abcd-1234567890ab",
        ...     correlation_id=uuid4(),
        ...     emitted_at=datetime(2025, 1, 15, 12, 5, 0, tzinfo=UTC),
        ...     task_type="document",
        ...     delegated_to="Qwen3-Coder-30B-A3B-Instruct",
        ...     delegated_by="doc_gen",
        ...     quality_gate_passed=True,
        ...     quality_gate_reason=None,
        ...     delegation_success=True,
        ...     cost_savings_usd=0.0112,
        ...     delegation_latency_ms=320,
        ... )
    """

    model_config = ConfigDict(frozen=True, extra="ignore", from_attributes=True)

    # Identity / tracing
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier for correlation",
    )
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )

    # Task binding for cross-session correlation (OMN-6851)
    task_id: str | None = Field(
        default=None,
        description=(
            "Stable task identifier (e.g., 'OMN-1234') that persists across session "
            "restarts. Set via ONEX_TASK_ID env var or 'set-session' command."
        ),
        max_length=64,
    )

    # Timestamps — MUST be explicitly injected (no default_factory for testability)
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the event was emitted (UTC)",
    )

    # Delegation metadata
    task_type: str = Field(
        ...,
        min_length=1,
        description="TaskIntent value: document, test, research",
    )
    delegated_to: str = Field(
        ...,
        min_length=1,
        description="Model identifier that received the delegated task",
    )

    @field_validator("delegated_to")
    @classmethod
    def reject_sentinel_model_name(cls, v: str) -> str:
        _SENTINEL_VALUES = {"unknown", "n/a", ""}
        if v.lower() in _SENTINEL_VALUES:
            raise ValueError(
                f"delegated_to must not be a sentinel value; got {v!r}. "
                "Use routing_outcome to express non-routing outcomes."
            )
        return v

    delegated_by: str = Field(
        ...,
        min_length=1,
        description="Handler/endpoint that initiated the delegation",
    )

    # Quality gate outcome
    quality_gate_passed: bool = Field(
        ...,
        description="True when the heuristic quality check succeeded",
    )
    quality_gate_reason: str | None = Field(
        default=None,
        max_length=200,
        description="Human-readable reason for quality gate failure (None when passed)",
    )

    # Delegation outcome
    delegation_success: bool = Field(
        ...,
        description="True when delegation produced a usable response for the user",
    )
    cost_savings_usd: float = Field(
        ...,
        ge=0.0,
        description="Estimated cost savings compared to primary model in USD",
    )
    delegation_latency_ms: int = Field(
        ...,
        ge=0,
        description="Total delegation wall-clock time in milliseconds",
    )


class ModelDelegationShadowComparisonPayload(BaseModel):
    """Event payload for delegation shadow validation comparison (OMN-2283).

    Emitted asynchronously after shadow validation runs a delegated prompt
    through Claude to compare quality.  This event is non-blocking — the local
    model response is returned to the user immediately; Claude's shadow response
    is obtained in a background thread and compared after the fact.

    Purpose: detect quality degradation before users notice it.  Without this,
    the only feedback loop is user complaints.

    Exit criteria: shadow validation is automatically disabled once the daily
    pass rate has met or exceeded the ``exit_threshold`` for
    ``exit_window_days`` consecutive days (default: 95% for 30 days).

    Attributes:
        session_id: Session identifier for correlation.
        correlation_id: Correlation ID for distributed tracing.
        emitted_at: Delegation initiation timestamp (UTC). Passed from
            orchestrate_delegation; represents when the delegation started, not
            when the comparison result was observed. Must be injected explicitly
            (no default_factory).
        task_type: TaskIntent value (document, test, research).
        local_model: Model identifier used for the delegated (local) response.
        shadow_model: Model identifier used for the shadow (Claude) response.
        local_response_length: Character count of the local model response.
        shadow_response_length: Character count of the shadow (Claude) response.
        length_divergence_ratio: Absolute ratio of length difference to shadow
            length: abs(local_len - shadow_len) / max(shadow_len, 1). Range 0.0+.
            Values > 0.70 indicate significant length divergence (gate threshold).
        keyword_overlap_score: Jaccard similarity of significant word sets
            between local and shadow responses (0.0 = no overlap, 1.0 = identical
            vocabulary). Uses word sets after stop-word removal.
        structural_match: True when both responses have the same top-level
            structural category (e.g., both have code blocks, both are prose).
        quality_gate_passed: True when all comparison metrics are within
            acceptable divergence thresholds.
        divergence_reason: Human-readable explanation of divergence. None only
            when no divergence of any kind occurred (length, keyword, or
            structural). May be non-None even when quality_gate_passed=True
            (e.g., structural mismatch is advisory and does not fail the gate).
        shadow_latency_ms: Wall-clock time for the shadow Claude call in ms.
        sample_rate: The configured sampling rate (0.0-1.0) at which this
            shadow check was triggered.
        consecutive_passing_days: Number of consecutive days where the pass rate
            met or exceeded the exit threshold (for exit criteria tracking).
        exit_threshold: The pass-rate threshold (e.g. 0.95) required to count a
            day toward the exit window.
        exit_window_days: Number of consecutive days above threshold required to
            trigger auto-disable (e.g. 30).
        auto_disable_triggered: True when this run is the last before auto-disable
            fires (consecutive_passing_days + 1 >= exit_window_days).

    Note:
        ``extra="ignore"`` is intentional — the shadow comparison result dict may
        carry additional debug fields not needed by this schema.

    Example:
        >>> from datetime import UTC, datetime
        >>> from uuid import uuid4
        >>> event = ModelDelegationShadowComparisonPayload(
        ...     session_id="abc12345-1234-5678-abcd-1234567890ab",
        ...     correlation_id=uuid4(),
        ...     emitted_at=datetime(2025, 1, 15, 12, 5, 0, tzinfo=UTC),
        ...     task_type="document",
        ...     local_model="Qwen3-Coder-30B-A3B-Instruct",
        ...     shadow_model="claude-sonnet-4-6",
        ...     local_response_length=450,
        ...     shadow_response_length=520,
        ...     length_divergence_ratio=0.135,
        ...     keyword_overlap_score=0.82,
        ...     structural_match=True,
        ...     quality_gate_passed=True,
        ...     divergence_reason=None,
        ...     shadow_latency_ms=1240,
        ...     sample_rate=0.07,
        ...     consecutive_passing_days=12,
        ...     exit_threshold=0.95,
        ...     exit_window_days=30,
        ...     auto_disable_triggered=False,
        ... )
    """

    model_config = ConfigDict(frozen=True, extra="ignore", from_attributes=True)

    event_name: Literal["delegation.shadow.comparison"] = Field(
        default="delegation.shadow.comparison",
        description="Event type discriminator for polymorphic deserialization",
    )

    # Identity / tracing
    session_id: str = Field(
        ...,
        min_length=1,
        description="Session identifier for correlation",
    )
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )

    # Timestamps — MUST be explicitly injected (no default_factory for testability)
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description=(
            "Delegation initiation timestamp (UTC). Passed from orchestrate_delegation; "
            "represents when the delegation started, not when the comparison result was observed."
        ),
    )

    # Delegation context
    task_type: str = Field(
        ...,
        min_length=1,
        description="TaskIntent value: document, test, research",
    )
    local_model: str = Field(
        ...,
        min_length=1,
        description="Model identifier used for the delegated (local) response",
    )
    shadow_model: str = Field(
        ...,
        min_length=1,
        description="Model identifier used for the shadow (Claude) response",
    )

    # Output comparison metrics
    local_response_length: int = Field(
        ...,
        ge=0,
        description="Character count of the local model response",
    )
    shadow_response_length: int = Field(
        ...,
        ge=0,
        description="Character count of the shadow (Claude) response",
    )
    length_divergence_ratio: float = Field(
        ...,
        ge=0.0,
        le=10.0,
        description=(
            "Absolute ratio of length difference to shadow length: "
            "abs(local_len - shadow_len) / max(shadow_len, 1). "
            "Values > 0.70 indicate significant length divergence (gate threshold). "
            "Capped at 10.0 to ensure bounded downstream consumption."
        ),
    )
    keyword_overlap_score: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description=(
            "Jaccard similarity of significant word sets (0.0 = no overlap, "
            "1.0 = identical vocabulary). Stop-words excluded."
        ),
    )
    structural_match: bool = Field(
        ...,
        description=(
            "True when both responses share the same top-level structural "
            "category (e.g., both contain code blocks, or both are prose)."
        ),
    )

    # Quality gate outcome
    quality_gate_passed: bool = Field(
        ...,
        description="True when all comparison metrics are within acceptable thresholds",
    )
    divergence_reason: str | None = Field(
        default=None,
        max_length=500,
        description=(
            "Human-readable explanation of divergence. None when all metrics pass "
            "(no divergence of any kind). May be set even when quality_gate_passed=True "
            "(e.g., structural mismatch noted as advisory)."
        ),
    )

    # Performance
    shadow_latency_ms: int = Field(
        ...,
        ge=0,
        description="Wall-clock time for the shadow Claude API call in milliseconds",
    )

    # Sampling / exit-criteria metadata
    sample_rate: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Configured sampling rate at which this shadow check was triggered",
    )
    consecutive_passing_days: int = Field(
        default=0,
        ge=0,
        description=(
            "Number of consecutive days where the pass rate met or exceeded "
            "exit_threshold (for exit-criteria tracking)."
        ),
    )
    exit_threshold: float = Field(
        default=0.95,
        ge=0.0,
        le=1.0,
        description="Daily pass-rate threshold required to count toward the exit window",
    )
    exit_window_days: int = Field(
        default=30,
        ge=1,
        description=(
            "Number of consecutive days above exit_threshold required to trigger "
            "automatic shadow validation disable."
        ),
    )
    auto_disable_triggered: bool = Field(
        default=False,
        description=(
            "True when this run is the last before auto-disable fires "
            "(consecutive_passing_days + 1 >= exit_window_days)."
        ),
    )


# =============================================================================
# Decision Record Event (OMN-2465)
# =============================================================================


class ModelHookDecisionRecordedPayload(BaseModel):
    """Event payload for the decision-recorded event envelope (evt topic, privacy-safe).

    Emitted on ``onex.evt.omniintelligence.decision-recorded.v1`` (broad access).
    Carries only summary fields — no agent_rationale, no reproducibility_snapshot.
    Full payloads (including sensitive fields) are emitted exclusively on the
    restricted ``onex.cmd.omniintelligence.decision-recorded.v1`` topic.

    Privacy split (OMN-2465):
        - **evt topic** (this model): decision_id, decision_type, selected_candidate,
          candidates_count, has_rationale — safe for broad observability consumers.
        - **cmd topic**: full DecisionRecord including agent_rationale and
          reproducibility_snapshot — restricted to OmniIntelligence service only.

    Attributes:
        decision_id: Unique identifier for this routing/planning decision.
        decision_type: Category of decision (e.g., "agent_routing", "plan_selection").
        selected_candidate: Identifier of the chosen candidate (agent name, plan ID, etc.).
        candidates_count: Total number of candidates that were evaluated.
        has_rationale: True when agent_rationale was captured (full text on cmd topic only).
        emitted_at: Timestamp when the event was emitted (UTC). Explicitly injected —
            no datetime.now() defaults.
        session_id: Optional session identifier for correlation with hook events.

    Time Injection:
        The ``emitted_at`` field has no default value. Callers must explicitly
        inject the timestamp. This is intentional per repo invariant — deterministic
        timestamps enable reproducible tests.

    Privacy:
        This model is safe for ``onex.evt.*`` topics. It MUST NOT contain
        agent_rationale, reproducibility_snapshot, or any field from the full
        DecisionRecord that may include prompt content or system internals.

    Example:
        >>> from datetime import UTC, datetime
        >>> payload = ModelHookDecisionRecordedPayload(
        ...     decision_id="dec-abc123",
        ...     decision_type="agent_routing",
        ...     selected_candidate="general-purpose",
        ...     candidates_count=5,
        ...     has_rationale=True,
        ...     emitted_at=datetime(2026, 2, 21, 12, 0, 0, tzinfo=UTC),
        ...     session_id="session-xyz",
        ... )
    """

    model_config = ConfigDict(
        frozen=True,
        extra="ignore",
        from_attributes=True,
    )

    decision_id: str = Field(
        ...,
        min_length=1,
        description="Unique identifier for this routing/planning decision",
    )
    decision_type: str = Field(
        ...,
        min_length=1,
        description=(
            "Category of decision (e.g., 'agent_routing', 'plan_selection'). "
            "Identifies the subsystem that produced the decision."
        ),
    )
    selected_candidate: str = Field(
        ...,
        min_length=1,
        description=(
            "Identifier of the chosen candidate — agent name, plan ID, etc. "
            "Safe for observability; does not include rationale text."
        ),
    )
    candidates_count: int = Field(
        ...,
        ge=0,
        description="Total number of candidates evaluated before the decision was made",
    )
    has_rationale: bool = Field(
        ...,
        description=(
            "True when agent_rationale was captured in the full DecisionRecord. "
            "The rationale text itself is NOT included here — only on the cmd topic."
        ),
    )

    # Timestamps - MUST be explicitly injected (no default_factory for testability)
    emitted_at: TimezoneAwareDatetime = Field(
        ...,
        description="Timestamp when the event was emitted (UTC). Must be explicitly injected.",
    )

    session_id: str | None = Field(
        default=None,
        description=(
            "Optional session identifier for correlation with Claude Code hook events. "
            "None when the decision originated outside a hook session."
        ),
    )

    # Task binding for cross-session correlation (OMN-6851)
    task_id: str | None = Field(
        default=None,
        description=(
            "Stable task identifier (e.g., 'OMN-1234') that persists across session "
            "restarts. Set via ONEX_TASK_ID env var or 'set-session' command."
        ),
        max_length=64,
    )


# =============================================================================
# Correlation Trace Span Events (OMN-5047)
# =============================================================================


class EnumTraceSpanKind(StrEnum):
    """Kind of trace span emitted during a session.

    Values:
        SESSION: Top-level session span (root of the trace tree).
        HOOK: A hook invocation (SessionStart, UserPromptSubmit, PostToolUse, etc.).
        TOOL_USE: A tool execution within a hook (Read, Write, Bash, etc.).
        ROUTING: Agent routing decision within a prompt submit.
        CONTEXT_INJECTION: Context injection step within a prompt submit.
        EMIT: Event emission to Kafka.
        SKILL: Skill invocation lifecycle.
        CUSTOM: Application-defined span for extensibility.
    """

    SESSION = "session"
    HOOK = "hook"
    TOOL_USE = "tool_use"
    ROUTING = "routing"
    CONTEXT_INJECTION = "context_injection"
    EMIT = "emit"
    SKILL = "skill"
    CUSTOM = "custom"


class EnumTraceSpanStatus(StrEnum):
    """Status of a completed trace span.

    Values:
        OK: Span completed successfully.
        ERROR: Span completed with an error.
        TIMEOUT: Span exceeded its deadline.
        SKIPPED: Span was skipped (e.g., injection disabled).
    """

    OK = "ok"
    ERROR = "error"
    TIMEOUT = "timeout"
    SKIPPED = "skipped"


class ModelCorrelationTraceSpanPayload(BaseModel):
    """Event payload for a single trace span within a correlation trace.

    Emitted during active Claude Code sessions to provide real-time
    span-level trace data for the omnidash /trace page. Each span
    represents a unit of work (hook, tool use, routing, etc.) and
    can be nested via parent_span_id to form a tree.

    Attributes:
        span_id: Unique identifier for this span.
        trace_id: Groups all spans in a single session/correlation trace.
            Typically equals the correlation_id from the session.
        parent_span_id: ID of the parent span (None for root spans).
        correlation_id: Correlation ID for distributed tracing.
        session_id: Claude Code session identifier.
        span_kind: The kind of operation this span represents.
        operation_name: Human-readable name of the operation (e.g.,
            "UserPromptSubmit", "Read /path/to/file", "route_agent").
        status: Span completion status.
        started_at: When the span started (UTC).
        ended_at: When the span ended (UTC, None if still in progress).
        duration_ms: Duration in milliseconds (None if still in progress).
        metadata: Arbitrary key-value metadata for the span. Values are
            strings to ensure JSON serialization safety. Must not contain
            secrets -- callers are responsible for sanitization.
        error_message: Error message if status is ERROR (max 500 chars).
        schema_version: Schema version for forward compatibility.

    Privacy Considerations:
        - operation_name may contain file paths; anonymize in analytics.
        - metadata values must be pre-sanitized by the emitter.
        - No prompt content or secrets should appear in any field.

    Example:
        >>> from datetime import UTC, datetime
        >>> from uuid import uuid4
        >>> span = ModelCorrelationTraceSpanPayload(
        ...     span_id=uuid4(),
        ...     trace_id=uuid4(),
        ...     parent_span_id=None,
        ...     correlation_id=uuid4(),
        ...     session_id="abc-123",
        ...     span_kind="hook",
        ...     operation_name="UserPromptSubmit",
        ...     status="ok",
        ...     started_at=datetime(2025, 6, 1, 12, 0, 0, tzinfo=UTC),
        ...     ended_at=datetime(2025, 6, 1, 12, 0, 0, 500000, tzinfo=UTC),
        ...     duration_ms=500,
        ... )
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        from_attributes=True,
    )

    # Span identification
    span_id: UUID = Field(
        ...,
        description="Unique identifier for this span",
    )
    trace_id: UUID = Field(
        ...,
        description="Groups all spans in a single session/correlation trace",
    )
    parent_span_id: UUID | None = Field(
        default=None,
        description="ID of the parent span (None for root spans)",
    )

    # Tracing
    correlation_id: UUID = Field(
        ...,
        description="Correlation ID for distributed tracing",
    )
    session_id: str = Field(
        ...,
        min_length=1,
        description="Claude Code session identifier",
    )

    # Span details
    span_kind: EnumTraceSpanKind = Field(
        ...,
        description="The kind of operation this span represents",
    )
    operation_name: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Human-readable name of the operation",
    )
    status: EnumTraceSpanStatus = Field(
        ...,
        description="Span completion status",
    )

    # Timing
    started_at: TimezoneAwareDatetime = Field(
        ...,
        description="When the span started (UTC). Must be explicitly injected.",
    )
    ended_at: TimezoneAwareDatetime | None = Field(
        default=None,
        description="When the span ended (UTC, None if still in progress)",
    )
    duration_ms: int | None = Field(
        default=None,
        ge=0,
        description="Duration in milliseconds (None if still in progress)",
    )

    # Extensibility
    metadata: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Arbitrary key-value metadata for the span. "
            "Must not contain secrets -- callers are responsible for sanitization."
        ),
    )
    error_message: str | None = Field(
        default=None,
        max_length=500,
        description="Error message if status is ERROR (max 500 chars)",
    )

    # Schema versioning
    schema_version: int = Field(
        default=1,
        description="Schema version for forward compatibility",
    )


__all__ = [
    # Constants
    "PROMPT_PREVIEW_MAX_LENGTH",
    # Enums
    "HookEventType",
    "HookSource",
    "SessionEndReason",
    "ContextSource",
    "EnumClaudeCodeSessionOutcome",
    "EnumAgentState",
    # Annotated types (reusable validators)
    "TimezoneAwareDatetime",
    # Sanitization utilities
    "sanitize_text",
    # Payload models
    "ModelHookSessionStartedPayload",
    "ModelHookSessionEndedPayload",
    "ModelSessionOutcome",
    "ModelRoutingFeedbackPayload",
    "ModelHookPromptSubmittedPayload",
    "ModelHookToolExecutedPayload",
    "ModelHookContextInjectedPayload",
    "ModelValidatorCatchPayload",
    "ModelContextUtilizationPayload",
    "ModelAgentMatchPayload",
    "ModelLatencyBreakdownPayload",
    "ModelHookManifestInjectedPayload",
    "ModelAgentStatusPayload",
    # Static context edit detection (OMN-2237)
    "ModelChangedFileRecord",
    "ModelStaticContextEditDetectedPayload",
    # LLM routing observability (OMN-2273)
    "ModelLlmRoutingDecisionPayload",
    "ModelLlmRoutingFallbackPayload",
    # Delegation observability (OMN-2281)
    "ModelTaskDelegatedPayload",
    # Shadow validation (OMN-2283)
    "ModelDelegationShadowComparisonPayload",
    # Decision record (OMN-2465)
    "ModelHookDecisionRecordedPayload",
    # Correlation trace spans (OMN-5047)
    "EnumTraceSpanKind",
    "EnumTraceSpanStatus",
    "ModelCorrelationTraceSpanPayload",
    # Hook error event (OMN-7157)
    "EnumHookErrorTier",
    "EnumHookErrorCategory",
    "ModelHookErrorEvent",
    # Envelope and types
    "ModelHookEventEnvelope",
    "ModelHookPayload",
]
