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

THIRD COVERAGE LIMIT (OMN-19551): how much a label is worth.

* Behind a PASSWORD label (password, DB_PASSWORD, "dbPassword") almost any value
  goes: in quotes 4 characters or more, blanks too; bare behind "=" or a tight ":"
  8 characters or more, or 4 with a digit, a special or a case step. Behind
  "password: " a bare value needs such a shape, so "password: required" stays.
* Behind any other label (token, secret, api_key, auth, credential, SECRET_KEY) the
  value needs the shape of a key: 8 characters or more with a digit and a letter,
  or letters whose case goes up and down. Names, types, dotted names, paths, dates
  and words with short numbers stay. Only right behind "secret=", "token=" and
  "api_key=" length alone is enough, unless the value is a name in code.
* Four plain values count behind one exact label: a word of 12 letters or more behind
  client_secret, dotted words with a number or (tight "=") three joined words behind
  secret, and 8 digits or more behind token.
* "the password is X" and "the secret is X", with nothing between, need 6 characters
  and a shape; with words between 10, as before.

So an all-lowercase passphrase after "password: " is not matched, nor is
"token: violet-harbor-42": shape alone cannot tell them from an ordinary word or name.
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

SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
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


# A field whose NAME says that its value is a credential (OMN-19551). A password
# field is masked whole; any other needs a value with the shape of a key.
_PASSWORD_FIELD = re.compile(
    r"(?i:(?:password|passwd|passphrase)s?)$|(?<=_)P(?:ASS|WD)$"
)
_SECRET_FIELD = re.compile(r"[A-Za-z0-9_\- ]{0,128}" + _OTHER_ROOT, re.IGNORECASE)
_PASSWORD_VALUE = re.compile(
    _NOT_MASKED + _NOT_SHELL + _NOT_WORD + r"[\s\S]{4,}", re.IGNORECASE
)
_INNER_PASSWORD_VALUE = re.compile(_NOT_CODE + _NOT_PATH + _SHAPED + r"\S{4,}")
_SECRET_VALUE = re.compile(
    _SCHEME + r"\S+|" + _SCHEME + r"?" + _NOT_CODE + _KEY_VALUE + r"\S*", re.IGNORECASE
)
# A parsed value has clear ends, so a sign inside it is part of it. Names and numbers
# (ApiKeyProvider, step2,step3), a call, a date and JSON are ordinary values.
_FIELD_VALUE = re.compile(
    _NOT_MASKED + _NOT_SHELL + r"(?!\d{4}-\d\d-\d\d|\{\"|\[[\"{\[])\S{8,}",
    re.IGNORECASE,
)
_FIELD_CALL = re.compile(r"([A-Za-z_][\w.]{0,100})[(\[].*[)\]]")
_FIELD_NAME = re.compile(
    r"(?:[a-z]*(?:[A-Z][a-z]{2,})*(?:[A-Z]{2,6}(?:[a-z]{2,})?)?(?:[A-Z][a-z]{2,})*"
    r"(?:[A-Z][a-z]?)?|[A-Z]+|[A-Za-z]{1,2})\d{0,5}"
)
#: Names of what describes a secret, in a dict under the secret's name.
_ABOUT_SECRET = re.compile(
    r"(?:.*[_-])?(?:id|uuid|name|fullname|path|file|url|uri|type|kind|sha\d*|hash|digest|at|"
    r"date|time|expires|expiry|scope|description|status)|.*(?:Id|Name|Path|Url|At|Type)"
)
_FLAG = re.compile(
    r"--?(?:[a-z0-9]+-)*(?:password|passwd|passphrase|token|secret|api-?key)",
    re.IGNORECASE,
)
#: The private key pattern of the list, for a key whose lines are list elements.
_PRIVATE_KEY = next(p for p, r in SECRET_PATTERNS if r.endswith("PRIVATE KEY-----"))


#: A pair of brackets is one kind of sign.
_OPENING = str.maketrans(")]}>", "([{<")


def _is_random(text: str) -> bool:
    """Whether ``text``, the whole value of a secret field, is more than names."""
    if not _FIELD_VALUE.fullmatch(text) or not re.search("[A-Za-z]", text):
        return False
    call = _FIELD_CALL.match(text)
    # A call's name has a word in it; a random x7[... only looks like one.
    if call and len(text) >= 12 and not re.search("[a-z]{3}", call[1]):
        call = None
    # Signs of three kinds or more between pieces of about three characters are no names.
    signs = re.findall(r"[^\w.\-/:\s]", text.translate(_OPENING))
    pieces = [part for part in re.split(r"[^A-Za-z0-9]+", text) if part]
    if not call and len(set(signs)) >= 3 and len("".join(pieces)) <= 3.5 * len(pieces):
        return True
    parts = re.split(r"[^A-Za-z0-9]+", call[1] if call else text)
    if all(len(part) <= 128 and _FIELD_NAME.fullmatch(part) for part in parts):
        return False
    # Letters alone need the length of a key.
    return any(c.isdigit() for c in text) or len(text) >= 12


def _mask_key_lines(items: list[Any]) -> list[Any]:
    """``items`` with every part of a private key that runs over several strings masked.

    The lines of a diff (``structuredPatch``) or of a listing are one string each,
    so no string holds a whole key. The list keeps its length.
    """
    texts = [item if isinstance(item, str) else "" for item in items]
    joined = "\n".join(texts)
    if "PRIVATE KEY" not in joined:
        return items
    masked = list(items)
    for match in _PRIVATE_KEY.finditer(joined):
        start = 0
        for index, text in enumerate(texts):
            low, high = max(match.start(), start), min(match.end(), start + len(text))
            if low < high:
                masked[index] = (
                    text[: low - start] + "***REDACTED***" + text[high - start :]
                )
            start += len(text) + 1
    return masked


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


def _mask_list(items: list[Any], field: str) -> list[Any]:
    masked = []
    before: Any = None
    for item in _mask_key_lines(items):
        label = field
        if isinstance(before, str) and isinstance(item, str):
            if _FLAG.fullmatch(before) and not item.startswith("-"):
                label = before.lstrip("-")  # ["--password", "x"]
            elif len(items) == 2 and _SECRET_FIELD.fullmatch(before):
                label = before if not _PASSWORD_FIELD.search(before) else field
        masked.append(_mask(item, label, inner=label == field))
        before = item
    return masked


def _mask(value: Any, field: str = "", *, inner: bool = False) -> Any:
    """``field`` names what holds the value; ``inner``: a list or dict in between."""
    if isinstance(value, dict):
        # A Kubernetes env entry: {"name": "DB_PASSWORD", "value": "x"}.
        entry = value.get("name")
        password = bool(_PASSWORD_FIELD.search(field))
        around = field if password or _SECRET_FIELD.fullmatch(field) else ""
        masked: dict[Any, Any] = {}
        for key, item in value.items():
            name = redact_secrets(key) if isinstance(key, str) else key
            while name in masked:  # two masked names must not drop a value
                name = f"{name}_"
            own = key if isinstance(key, str) else ""
            if own == "value" and isinstance(entry, str):
                own = entry
            holder = _PASSWORD_FIELD.search(own) or _SECRET_FIELD.fullmatch(own)
            # A password's holder names all of it, a key's all but what describes it.
            if around and not holder and (password or not _ABOUT_SECRET.fullmatch(own)):
                own = around
            masked[name] = _mask(item, own, inner=not holder)
        return masked
    if isinstance(value, (list, tuple)):
        return _mask_list(list(value), field)
    if not isinstance(value, str):
        return value
    text = _mask_text(value)
    secret = not _PASSWORD_FIELD.search(field) and _SECRET_FIELD.fullmatch(field)
    # What is left beside a mark counts too.
    if secret and _is_random(text.replace("***REDACTED***", "").strip()):
        return "***REDACTED***"
    if "***REDACTED***" in text:
        return text
    if _PASSWORD_FIELD.search(field):
        shape = _INNER_PASSWORD_VALUE if inner else _PASSWORD_VALUE
    elif secret:
        shape = _SECRET_VALUE
    else:
        return text
    return "***REDACTED***" if shape.fullmatch(text) else text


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
