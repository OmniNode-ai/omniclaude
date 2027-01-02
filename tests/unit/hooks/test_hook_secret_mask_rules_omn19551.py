# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Each form that a rule of secret_mask.json knows is masked by that rule (OMN-19551).

The failure these tests catch: a form is taken out of a rule, or no longer matches. Each
rule is asked alone, so that no other rule can hide it, and for the exact text it leaves:
a mask that takes too much fails as well.

Every planted value is made up and put together from parts.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_LIB = Path(__file__).resolve().parents[3] / "plugins/onex/hooks/lib"
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

import secret_redactor

pytestmark = pytest.mark.unit

MARK = "***REDACTED***"
_RULES = dict(
    zip(secret_redactor.PATTERN_IDS, secret_redactor.SECRET_PATTERNS, strict=True)
)

_AN = "Zq7" + "Xw4Kp9" * 20  # letters and digits
_HEX = "0a1b2c3d" * 8
_KEY = _AN[:32]
_WORD = "violet" + "harborlantern"  # letters only, all small
_SHORT = "violet"
_SHAPED = "Ab3" + "$xY7"
_PW = "Tr0ub4dor" + "Zebra99"
#: A random mix that has no digit, and none of the steps that a key shows without one.
_MIX = "KmTTbQ" + "QZaPPwRRtYYv"
_BASE64 = "9AKm9" + "/A99Tb+x/" + "ZaPwLqRt9Yv"
_SIGNED = "xQ7bK(" + "m2Tz9wRf4Lp8Hd"

Form = tuple[str, str]


def _keeps(value: str, *forms: str) -> list[Form]:
    """Only the value goes, what stands before and behind it stays."""
    return [(f.replace("VALUE", value), f.replace("VALUE", MARK)) for f in forms]


def _each(value: str, names: str, *forms: str) -> list[Form]:
    """The same for each of the names, written NAME in a form."""
    filled = [f.replace("NAME", n) for n in names.split("|") for f in forms]
    return _keeps(value, *filled)


def _leaves(left: str, value: str, *starts: str) -> list[Form]:
    """The start of the key goes too, and ``left`` stands for all of it."""
    return [(f"use {start}{value} ok", f"use {left} ok") for start in starts]


_WORDS = "password|passwd|passphrase"
_LABELS = f"{_WORDS}|secret|credential|api key|token"
_SAYS = ("the NAME is VALUE ok", "the NAME was VALUE ok", "the NAME for x = VALUE ok")

_B, _E = "-----BEGIN ", "-----END "
_PEM = "PRIVATE" + " KEY-----"
_BLOCK = "PRIVATE" + " KEY BLOCK-----"
_LINES = "\n".join("MII" + _AN[at : at + 57] for at in range(4))
_LEFT = f"-----BEGIN {MARK} PRIVATE KEY-----"

_MASKED: dict[str, list[Form]] = {
    "openai-key": _leaves("sk-" + MARK, _AN[:48], "sk-")
    + _leaves(
        "sk-" + MARK,
        _AN[:48],
        *(f"sk-{kind}-" for kind in ("ant", "or", "proj", "svcacct", "admin", "none")),
    ),
    "aws-access-key": _leaves("AKIA" + MARK, "QWERTYUIOP234567", "AK" + "IA"),
    "aws-temporary-key": _leaves("ASIA" + MARK, "QWERTYUIOP234567", "AS" + "IA"),
    "github-pat": [
        form
        for kind in "pousr"
        for form in _leaves(f"gh{kind}_{MARK}", _AN[:36], f"gh{kind}_")
    ],
    "github-fine-grained-pat": _leaves("ghpat_" + MARK, _AN[:60], "github" + "_pat_"),
    "linear-key": _leaves(
        "lin_" + MARK, _AN[:40], *(f"lin_{kind}_" for kind in ("api", "oauth", "wh"))
    )
    # What may stand right before a key of any type, though it ends in a letter or digit.
    + [
        (f"x{before}lin_api_{_AN[:40]} ok", f"x{before}lin_{MARK} ok")
        for before in (
            *("\\a", "\\b", "\\f", "\\n", "\\r", "\\t", "\\v"),
            *("\\u0026", "\\x1b", "%3D", "\x1b[32m", "\x1b[m", "\x1b[K", "_"),
        )
    ],
    "webhook-secret": _leaves("whsec_" + MARK, _AN[:32], "wh" + "sec_"),
    "slack-token": _leaves("xox*-" + MARK, _AN[:40], "xo" + "xb-", "xa" + "pp-1-"),
    "webhook-address": _each(
        _AN[:40],
        "services|workflows|triggers",
        "https://hooks.slack.com/NAME/VALUE ok",
    )
    + _each(_AN[:40], "discord|discordapp", "https://NAME.com/api/webhooks/VALUE ok"),
    "stripe-key": _leaves(
        "stripe_" + MARK,
        _AN[:24],
        *(
            f"{kind}_{mode}_"
            for kind in ("sk", "pk", "rk")
            for mode in ("live", "test")
        ),
    ),
    "google-api-key": _leaves("AIza" + MARK, _AN[:35], "AI" + "za"),
    "provider-key": _each(
        _AN[:48], "gsk_|pplx-|r8_|xai-|nvapi-|AQ.|ub_live_|fw_|hf_", "use NAMEVALUE ok"
    )
    + _each(_AN[:48], "glpat-|dckr_pat_|ya29.|hvs.|npm_|ntn_", "use NAMEVALUE ok")
    + _each("AgE" + _AN[:40], "pypi-", "use NAMEVALUE ok")
    + _each(_HEX[:40], "dop_v1_|doo_v1_|dor_v1_|sbp_", "use NAMEVALUE ok")
    + _each(_HEX[:32], "dapi|shpat_|shpca_|shppa_|shpss_", "use NAMEVALUE ok")
    + _each(_AN[:22] + "." + _AN[:43], "SG.", "use NAMEVALUE ok"),
    "jwt": _leaves(
        "jwt_" + MARK, "." + "eyJ" + _AN[:20] + "." + _AN[:20], "eyJ" + _AN[:9]
    ),
    "private-key": [
        (f"{_B}{kind}{_PEM}\n{_LINES}\nQq9x3A==\n{_E}{kind}{_PEM}\nok", f"{_LEFT}\nok")
        for kind in ("", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED ")
    ]
    + [
        # Shorter lines than those of a file: only the last line shows that it is a key.
        (f"{_B}PGP {_BLOCK}\n\n{_AN[:30]}\n{_E}PGP {_BLOCK}\nok", f"{_LEFT}\nok"),
        # A key that is cut off has no last line.
        (f"{_B}PGP {_BLOCK}\n\n{_LINES}", _LEFT),
        (f"{_B}{_PEM}\n{_LINES}\nQq9x3A", _LEFT),
        (f"{_B}{_PEM}\n{_LINES[:60]}", _LEFT),
        *(
            (f"{_B}{_PEM}\n{_LINES}\nQq9x3A{end} ok", f"{_LEFT}{end} ok")
            for end in ("", "\\n", '"', "'")
        ),
        (f"{_B}{_PEM} and then plain words", f"{_LEFT} and then plain words"),
    ]
    + [
        (f"{_B}{_PEM}\n{name}: 4,x\n\n{_LINES}", _LEFT)
        for name in ("Proc-Type", "DEK-Info", "Version", "Comment")
    ]
    # What a listing, a diff, a search or a written text puts between the lines.
    + [
        (gap.join([_B + _PEM, *_LINES.split("\n")]), _LEFT)
        for gap in (
            *("\r\n", "\\n", "\\r", "\\t", "\n+", '",\n"', "\nk/x.pem:12:", "\n12:"),
            *("\n12\t", "\n12\\t", "\n12\u2192", "\n12\\u2192"),
        )
    ],
    "bearer-token": _keeps(_KEY, "Authorization: Bearer VALUE ok"),
    "basic-auth": _keeps(
        _KEY,
        "Authorization: Basic VALUE ok",
        "Authorization=Basic VALUE ok",
        '{"Authorization": "Basic VALUE"}',
        "'Authorization': 'Basic VALUE'",
    ),
    "url-password": [
        form
        for value in (_WORD, _PW + "'" + _PW, _PW + "@" + _PW, _PW + "/" + _PW)
        for form in _keeps(
            value, "postgres://svc:VALUE@db:5432/x", "redis://:VALUE@h/x"
        )
    ],
    "quoted-password": _each(
        _SHORT + " 1 " + _SHORT,
        _WORDS + "|DB_PASS|DB_PWD|x;pwd|x; pwd",
        'NAME="VALUE" ok',
        "NAME: 'VALUE' ok",
        '"NAME": "VALUE"',
        '\\"NAME\\": \\"VALUE\\"',
    )
    + _keeps(_WORD, 'password="VALUE', "password='VALUE", 'password := "VALUE"')
    + _each(
        _WORD,
        "str|string|bytes|SecretStr",
        'password: NAME = "VALUE"',
        'password: NAME | None = "VALUE"',
    ),
    "named-password": _each(
        _WORD,
        _WORDS + "|DB_PASS|DB_PWD|x;pwd|x; pwd",
        "NAME=VALUE ok",
        "NAME:VALUE ok",
        "NAME=`VALUE ok",
        "NAME:`VALUE ok",
        "NAME = VALUE ok",
        "NAME = `VALUE ok",
    )
    + _each(_WORD, "db_password|db_passwd|key_passphrase", "NAME: VALUE ok")
    + _each(_WORD, "db_password|db_passwd|key_passphrase", "NAME: `VALUE ok")
    + _keeps(_SHORT, "password=VALUE&user=x")
    + _each(
        _SHORT,
        "User|Initial|Integrated|Persist|Trust|Multiple|Application|Data|Connect"
        "|Failover|Min|Max|Packet|Network|Column|Tcp|Ssl|Host|Workstation|Command"
        "|Attach|Current",
        "password=VALUE;NAME x=1",
    )
    + _keeps(_WORD, '{\\"x\\": \\"password=VALUE\\"}')
    + _keeps(_SHAPED, "password: VALUE ok")
    + _keeps("violet" + "Harbor", "password: VALUE ok"),
    "labelled-secret": _keeps(_KEY, "token: VALUE ok", 'x {"token": "VALUE"}')
    + _keeps(_MIX, "token: VALUE ok")
    + _keeps("KmTTbQ" + "&" + "QZaPPwRRt", "token: VALUE ok")
    + _keeps("abc123" + "def456ghi", "token: VALUE ok")
    + _keeps("abc1," + "def2,ghi3", 'x {"token": "VALUE"}')
    + _each(
        _KEY,
        "openai|anthropic|claude|gemini|google|groq|grok|xai|zai|z_ai|glm|openrouter"
        "|mistral|deepseek|perplexity|nvidia|cerebras|fireworks|together|replicate"
        "|cohere|huggingface|hf",
        "NAME_key: VALUE ok",
    )
    + _each(
        _KEY,
        "secret|credential|api_key|api-key|apikey|password|passwd|api key|secret key"
        "|access key|private_key|encryption_key|signing_key|access_key|master_key"
        "|auth_key|auth-key|authkey|token|auth|authorization|pass|pwd"
        "|x\\nauth|x\\rauth|x\\tauth",
        "NAME: VALUE ok",
    )
    + _each(_KEY, "basic|bearer|token|digest|apikey", "Authorization: NAME VALUE ok"),
    "secret-assignment": _each(
        _WORD,
        "secret|token|api_key|api-key|apikey|AWS_SECRET_ACCESS_KEY|secretaccesskey",
        "NAME=VALUE ok",
        'NAME = "VALUE" ok',
    )
    + _keeps(_SHORT, "secret=VALUE;User Id=sa", "secret=VALUE&user=x"),
    "password-flag": _each(
        _PW,
        _WORDS,
        "x --NAME VALUE ok",
        "x --db-NAME 'VALUE' ok",
        'x ["--NAME", "VALUE"]',
    )
    + _keeps(
        _PW,
        "curl -s -u admin:VALUE https://x",
        "curl --user admin:VALUE https://x",
        "curl --user=admin:VALUE https://x",
        "sshpass -p VALUE ssh x",
        "sshpass -pVALUE ssh x",
        "docker login -u me -p VALUE h",
    ),
    "secret-flag": _each(
        _KEY,
        "token|secret|api-key|apikey|client-secret",
        "x --NAME VALUE ok",
        "x --NAME 'VALUE' ok",
        'x ["--NAME", "VALUE"]',
    ),
    "setenv-call": _each(
        _KEY,
        f"{_WORDS}|X_SECRET|X_TOKEN|X_API_KEY|X_APIKEY|X_SECRET_KEY|X_ACCESS_KEY"
        "|X_PRIVATE_KEY|X_ENCRYPTION_KEY|X_SIGNING_KEY|X_CREDENTIAL|X_CREDENTIALS"
        "|X_PASS|X_PWD|OPENAI_KEY",
        'setenv("NAME", "VALUE")',
    ),
    "plain-secret": _keeps(
        _WORD,
        "client_secret: VALUE",
        "client_secret: VALUE\nx: y",
        "client_secret: VALUE\\nx: y",
        'clientSecret: "VALUE"',
    )
    + _keeps("violet.harbor.lantern1", "secret: VALUE", 'secret: "VALUE"')
    + _keeps("violet_harbor_lantern", "secret=VALUE")
    + _keeps("83749" + "26150", "token: VALUE", 'token: "VALUE"'),
    "env-entry": _each(
        _PW,
        _WORDS + "|X_SECRET|X_TOKEN|X_API_KEY|X_API-KEY|X_APIKEY|X_PASS|X_PWD",
        "- name: NAME\n  value: VALUE ok",
        "- name: NAME\\n  value: VALUE ok",
        '{"name": "NAME", "value": "VALUE"}',
    ),
    "prose-mix": _each(_BASE64, _LABELS + "|api_key", *_SAYS, "the NAME : `VALUE` ok"),
    "prose-password": _each(_WORD + "42", _WORDS, *_SAYS, "the NAME : `VALUE` ok")
    + _keeps("violet" + "Harborlantern", "the password for x is VALUE ok"),
    "prose-credential": _each(
        _KEY, "secret|credential|api key|api_key|token", *_SAYS, "the NAME : 'VALUE' ok"
    )
    # The value ends where the next label begins.
    + _each(
        _KEY,
        "secret|secrets|credential|api key|api_key|db_key|token|auth|pass|password"
        "|passwd|passphrase|pwd",
        "the secret is VALUE;NAME is x",
        "the secret is VALUE;NAME was x",
        "the secret is VALUE;NAME for x = y",
        "the secret is VALUE;NAME=x",
        "the secret is VALUE;NAME: x",
    )
    + _each(_KEY, "TOKEN_DEV: |token_dev: |tokenName=", "the secret is VALUE;NAMEx")
    + _keeps("Kd8a" + "Pz2q", "(the secret is VALUE)).")
    + _keeps("Kd8a;" + "Vn6Bd3Lw8p", "the token is VALUE ok"),
    "password-sentence": _each(
        "violet" + "7x",
        _WORDS + "|secret",
        "the NAME is VALUE ok",
        "the NAME was: `VALUE` ok",
    )
    + _keeps("violet!" + "harbor", "the password is VALUE ok")
    + _keeps("violet" + "Harbor", "the password is VALUE ok"),
    "signed-value": _each(
        _SIGNED,
        "password|passphrase|DB_PASS|x;pwd|token|client_secret|auth",
        "NAME: VALUE ok",
        'NAME="VALUE" ok',
    )
    + _keeps(
        _SIGNED,
        "Authorization: Bearer VALUE ok",
        "token: VALUE,name=x",
        "token: VALUE;NAME=x",
        'x \\"token: VALUE\\" ok',
    ),
    "signed-sentence": _each(
        _SIGNED, _LABELS + "|api_key", *_SAYS, "the NAME : `VALUE` ok"
    ),
}

#: Text that a rule must leave alone although it stands behind a label of that rule.
_LEFT_ALONE: dict[str, list[str]] = {
    "quoted-password": [
        f'password="{word}" ok'
        for word in (
            *("true", "false", "null", "none", "required", "optional", "string"),
            *("str | None", "bytes", "bool", "<the password>", "{password}"),
            *("KAFKA_SASL_PASSWORD", "KAFKA_SASL_PASSWD"),
            *("$(cat file)", "$DB_WORD", "${db_word}", "${db_word-}", "${db_word:-}"),
        )
    ],
    "named-password": [
        f"password={name} ok"
        for name in (
            *("SecretStr[x1]", "SecretBytes[x1]", "Optional[str]", "Union[str,x1]"),
            *("Annotated[str,x1]", "Final[str]", "Literal[x1]", "db_word_here,"),
        )
    ],
    "secret-assignment": [
        "secret=some_name_here ok",
        "secret=Settings.Provider.Key ok",
    ],
    "prose-credential": [
        "the token is violet;step2;step3",
        "the token is StepTwo;violet;x3",
        "the token is violet;x3;y4 ok",
    ],
    "password-sentence": [
        f"the password is {fact} ok"
        for fact in (
            *("base64", "sha256", "sha-256", "md5-hex1", "utf-16le", "aes-256"),
            *("k8s-node1", "OMN-19551", "v1.22.333", "16-letters", "Optional.x1"),
        )
    ],
    "prose-mix": [
        f"the password is {path} ok"
        for path in ("Users/9AKm9A99TbQ7ZaPwLq", "/srv/9AKm9A99TbQ7ZaPwLq")
    ],
    "signed-value": [
        "token: lookup(a1;b2c3d4)",
        "token: step2,step3,step4 ok",
        "token: step2,step3,step4, ok",
    ],
    "plain-secret": [
        f"secret=the_{word}_of_step"
        for word in ("secret", "token", "key", "passw", "cred")
    ],
}


def test_each_rule_has_examples() -> None:
    assert set(_MASKED) == set(_RULES)


@pytest.mark.parametrize(
    ("rule", "text", "left"),
    [
        pytest.param(rule, *form, id=f"{rule}-{number}")
        for rule, forms in _MASKED.items()
        for number, form in enumerate(forms)
    ],
)
def test_each_form_of_a_rule_is_masked_by_it(rule: str, text: str, left: str) -> None:
    pattern, replacement = _RULES[rule]
    assert pattern.sub(replacement, text) == left


@pytest.mark.parametrize(
    ("rule", "text"),
    [
        pytest.param(rule, text, id=f"{rule}-{number}")
        for rule, texts in _LEFT_ALONE.items()
        for number, text in enumerate(texts)
    ],
)
def test_a_rule_leaves_what_is_no_secret(rule: str, text: str) -> None:
    pattern, replacement = _RULES[rule]
    assert pattern.sub(replacement, text) == text


#: Values that only the name of their field, or the string before them, makes a secret.
_BLANKS = "violet harbor"
_LETTERS = "aBcD" + "eFgH"
_FIELDS: list[tuple[Any, Any]] = [
    *(
        ({name: _BLANKS}, {name: MARK})
        for name in (
            *("password", "passwd", "passphrase", "passwords", "dbPassword"),
            *("DB_PASS", "DB_PWD"),
        )
    ),
    *(
        ({"auth": f"{scheme} {_SHORT}"}, {"auth": MARK})
        for scheme in ("Basic", "Bearer", "token", "Digest", "ApiKey")
    ),
    ({"token": _LETTERS}, {"token": MARK}),
    *(
        (["x", f"--{flag}", _KEY], ["x", f"--{flag}", MARK])
        for flag in ("token", "secret", "api-key", "apikey", "client-secret")
    ),
    *(
        (["x", f"--{flag}", _BLANKS], ["x", f"--{flag}", MARK])
        for flag in ("password", "passwd", "passphrase", "db-password")
    ),
]

#: Values in a secret field that are names, and fields that describe the secret.
_PLAIN_FIELDS: list[Any] = [
    {"token": '["a1","b2","c3"]'},
    {"token": "CONFIGURATION_MISSING"},
    {"token": "IDtoken_service"},
    {"token": "getHTTP_service"},
    *(
        {"token": {name: "Kd8a" + "Pz2qWx7"}}
        for name in (
            *("id", "uuid", "name", "fullname", "path", "file", "url", "uri", "type"),
            *("kind", "sha256", "hash", "digest", "at", "date", "time", "expires"),
            *("expiry", "scope", "description", "status", "created_at", "key-id"),
            *("keyId", "keyName", "keyPath", "keyUrl", "createdAt", "keyType"),
        )
    ),
]


@pytest.mark.parametrize(("given", "left"), _FIELDS)
def test_a_value_is_masked_for_the_name_of_its_field(given: Any, left: Any) -> None:
    assert secret_redactor.mask_secret_values(given) == left


@pytest.mark.parametrize("given", _PLAIN_FIELDS)
def test_a_name_and_what_describes_a_secret_stay(given: Any) -> None:
    assert secret_redactor.mask_secret_values(given) == given
