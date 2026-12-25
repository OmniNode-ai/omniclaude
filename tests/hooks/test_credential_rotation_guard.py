# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Tests for the credential-rotation admission gate (OMN-17957).

Written red first: the first run of this file was a collection error against an
absent decision core, recorded on OMN-17957.

The gate enforces the operator ruling of 2026-09-05. Every case below is either
a command shape taken from the 30-day rotation sweep on that ticket, or a way
the consent citation can fail to establish authorisation. There is deliberately
no case asserting that some spelling of "I decided this was a leak" is admitted:
an agent's own judgement is never the authorisation, so no test may encode one.
"""

from __future__ import annotations

import dataclasses
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.hooks._bash_guard_registration import is_live_on_bash_matcher

REPO_ROOT = Path(__file__).resolve().parents[2]
LIB_DIR = REPO_ROOT / "plugins" / "onex" / "hooks" / "lib"
HOOK_SCRIPT = (
    REPO_ROOT
    / "plugins"
    / "onex"
    / "hooks"
    / "scripts"
    / "pre_tool_use_credential_rotation_guard.sh"
)
POLICY_PATH = (
    REPO_ROOT
    / "plugins"
    / "onex"
    / "hooks"
    / "config"
    / "credential_rotation_policy.json"
)

sys.path.insert(0, str(LIB_DIR))

from credential_rotation_guard import (  # noqa: E402
    GATE_BIT_NAME,
    Finding,
    Policy,
    PolicyError,
    check_bash_command,
    evaluate_bash_command,
    load_policy,
    render_block_reason,
    split_heredocs,
)

pytestmark = pytest.mark.unit

crg = importlib.import_module("credential_rotation_guard")


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------

#: A well-formed consent row: rule 18 of omni_home CLAUDE.md, extended by
#: OMN-17957 rule 22 with the approved_by field. The quoted words here are a
#: TEST FIXTURE and are not attributed to anybody.
GOOD_ROW = (
    "2026-09-05T12:00:00Z | OPERATOR-CONSENT | lane=fixture-lane | "
    "approved_by=operator | "
    '"fixture consent row, not operator words" | '
    "APPROVED SCOPE: rotate the Infisical operator-k8s client secret and "
    "restart every consumer | "
    "OUT OF SCOPE: every other credential, any prod runtime promotion | "
    "This row is the durable authorization evidence"
)

JAKE_ROW = GOOD_ROW.replace("approved_by=operator", "approved_by=jake")

#: Same shape, but the approver is a lane rather than one of the two people.
SELF_APPROVED_ROW = GOOD_ROW.replace("approved_by=operator", "approved_by=lane")

#: A consent row with no OUT OF SCOPE list. Rule 18 requires both lists; the
#: missing half is the one that BOUNDS the grant, and a row without it looks
#: identical to a valid one to the next lane that cites it.
NO_OUT_OF_SCOPE_ROW = (
    "2026-09-05T12:00:00Z | OPERATOR-CONSENT | lane=fixture-lane | "
    "approved_by=operator | "
    '"fixture consent row, not operator words" | '
    "APPROVED SCOPE: rotate the Infisical operator-k8s client secret | "
    "This row is the durable authorization evidence"
)

#: An ordinary CLAIM row. Citing it is the "points at a non-consent row" case.
CLAIM_ROW = (
    "2026-09-05T11:00:00Z | CLAIM | lane=fixture-lane | ticket=OMN-17957 | "
    "APPROVED SCOPE: rotate the Infisical operator-k8s client secret | "
    "OUT OF SCOPE: nothing"
)

#: A consent row whose scope names a different credential entirely.
OTHER_CREDENTIAL_ROW = GOOD_ROW.replace("operator-k8s", "some-other-identity")


@pytest.fixture
def policy() -> Policy:
    return load_policy(POLICY_PATH)


#: The timestamps the served ledger rows carry, one per fixture row (the shared fixtures above
#: share one timestamp, and a timestamp that names two rows is refused as ambiguous). Line numbers
#: are the order the rows were served in: 1 GOOD_ROW, 2 JAKE_ROW, 3 SELF_APPROVED_ROW,
#: 4 NO_OUT_OF_SCOPE_ROW, 5 CLAIM_ROW, 6 OTHER_CREDENTIAL_ROW.
_GOOD_STAMP = "2026-09-05T12:00:00Z"
_LINE_STAMPS = {
    1: _GOOD_STAMP,
    2: "2026-09-05T12:00:01Z",
    3: "2026-09-05T12:00:02Z",
    4: "2026-09-05T12:00:03Z",
    5: "2026-09-05T11:00:00Z",
    6: "2026-09-05T12:00:04Z",
}

#: A stand-in for the dispatch venv's interpreter: it answers the one point read the guard asks
#: (``-I -c <program> <reader> <stamp> <kind>``) from ``rows.txt`` beside it, records every call
#: in ``calls.log``, and can be told to be down or slow. It opens no ledger file.
_FAKE_READER = """#!/bin/sh
bus="{bus}"
reader=""; stamp=""; kind=""
for a in "$@"; do reader=$stamp; stamp=$kind; kind=$a; done
printf '%s %s %s\\n' "$reader" "$stamp" "$kind" >> "$bus/calls.log"
if [ -f "$bus/down" ]; then
  echo "reader $reader: unreadable (node-did-not-answer)" >&2
  exit 2
fi
if [ -f "$bus/slow" ]; then
  exec sleep 5
fi
[ -f "$bus/rows.txt" ] || exit 0
awk -F'|' -v s="$stamp" -v k="$kind" '{{
  a=$1; b=$2; gsub(/^ +| +$/, "", a); gsub(/^ +| +$/, "", b)
  if (a == s && b == k) print
}}' "$bus/rows.txt"
"""


def _serve(home: Path, rows: list[str]) -> Path:
    """Make ``home`` an OMNI_HOME whose reader answers from ``rows``; returns the bus dir.

    The reader is where the guard looks for it by default
    (``<home>/.onex-dispatch-venv/bin/python``). No ledger file is written anywhere.
    """
    bus = home / ".reader-fixture"
    bus.mkdir(parents=True, exist_ok=True)
    (bus / "rows.txt").write_text("\n".join(rows) + "\n", encoding="utf-8")
    python = home / ".onex-dispatch-venv" / "bin" / "python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text(_FAKE_READER.format(bus=bus), encoding="utf-8")
    python.chmod(0o755)
    return bus


@pytest.fixture
def ledger(tmp_path: Path) -> Path:
    """A fake OMNI_HOME whose reader node answers the rows fixtured above.

    Returns the OMNI_HOME root. There is no ledger file under it: a read that
    opened one would find nothing (OMN-26589).
    """
    originals = [GOOD_ROW, JAKE_ROW, SELF_APPROVED_ROW, NO_OUT_OF_SCOPE_ROW]
    served = [
        row.replace(_GOOD_STAMP, _LINE_STAMPS[line], 1)
        for line, row in enumerate(originals, start=1)
    ]
    served.append(CLAIM_ROW)
    served.append(OTHER_CREDENTIAL_ROW.replace(_GOOD_STAMP, _LINE_STAMPS[6], 1))
    _serve(tmp_path, served)
    return tmp_path


def _cite(line: int, path: str = "docs/tracking/ROLLING_WORK_LEDGER.md") -> str:
    """The citation of fixture row ``line`` by its timestamp; an unknown line stays a line."""
    stamp = _LINE_STAMPS.get(line)
    return f"# ROTATION-CONSENT: {path}" + (f"@{stamp}" if stamp else f":{line}")


def codes(findings: list[Finding]) -> set[str]:
    return {f.code for f in findings}


# --------------------------------------------------------------------------
# Every rotation shape from the OMN-17957 30-day sweep is refused bare
# --------------------------------------------------------------------------

#: (id, command). Each names the credential `operator-k8s` wherever the shape
#: has somewhere to name one, so the same command can be re-used verbatim in
#: the ALLOW cases below against a consent row scoped to that credential.
ROTATION_SHAPES: list[tuple[str, str]] = [
    (
        "infisical_rest_delete",
        "curl -sS -X DELETE "
        "'https://infisical.example/api/v3/secrets/raw/operator-k8s"
        "?secretPath=/dev/onex-runtime'",
    ),
    (
        "infisical_rest_patch",
        "curl -sS -X PATCH "
        "'https://infisical.example/api/v3/secrets/raw/operator-k8s' "
        '-d \'{"secretValue":"x"}\'',
    ),
    (
        "infisical_cli_secret_create",
        "infisical identity universal-auth client-secret create "
        "--identity operator-k8s",
    ),
    (
        "infisical_cli_secret_revoke",
        "infisical identity universal-auth client-secret revoke "
        "--identity operator-k8s --client-secret-id abc",
    ),
    (
        "kubectl_create_secret",
        "kubectl -n onex-dev create secret generic operator-k8s "
        "--from-literal=clientSecret=x --dry-run=client -o yaml",
    ),
    (
        "kubectl_delete_secret",
        "kubectl -n onex-dev delete secret operator-k8s",
    ),
    (
        "aws_secretsmanager_put",
        "aws secretsmanager put-secret-value --secret-id operator-k8s "
        "--secret-string x",
    ),
    (
        "aws_secretsmanager_rotate",
        "aws secretsmanager rotate-secret --secret-id operator-k8s",
    ),
    (
        "aws_secretsmanager_update",
        "aws secretsmanager update-secret --secret-id operator-k8s --secret-string x",
    ),
    (
        "aws_iam_create_access_key",
        "aws iam create-access-key --user-name operator-k8s",
    ),
    (
        "aws_iam_delete_access_key",
        "aws iam delete-access-key --user-name operator-k8s --access-key-id AK",
    ),
    (
        "gh_secret_set",
        "gh secret set operator-k8s --repo OmniNode-ai/omniclaude --body x",
    ),
    (
        "gh_secret_delete",
        "gh secret delete operator-k8s --repo OmniNode-ai/omniclaude",
    ),
    (
        "kcadm_client_secret",
        "kcadm.sh create clients/operator-k8s/client-secret -r onex",
    ),
    (
        "psql_alter_role_password",
        "psql -c \"ALTER ROLE operator-k8s WITH PASSWORD 'x'\"",
    ),
]


@pytest.mark.parametrize(
    ("shape_id", "command"), ROTATION_SHAPES, ids=[s for s, _ in ROTATION_SHAPES]
)
def test_rotation_shape_is_refused_without_consent(
    shape_id: str, command: str, policy: Policy, ledger: Path
) -> None:
    findings = check_bash_command(command, policy, ledger)
    assert findings, f"{shape_id} must be refused with no consent citation"
    assert "rotation_without_consent" in codes(findings)


@pytest.mark.parametrize(
    ("shape_id", "command"), ROTATION_SHAPES, ids=[s for s, _ in ROTATION_SHAPES]
)
def test_rotation_shape_is_allowed_with_valid_consent(
    shape_id: str, command: str, policy: Policy, ledger: Path
) -> None:
    findings = check_bash_command(f"{command} {_cite(1)}", policy, ledger)
    assert findings == [], f"{shape_id} with a valid consent row must pass: {findings}"


def test_every_configured_shape_has_a_test(policy: Policy) -> None:
    """The config cannot grow a shape that no test exercises.

    A shape added to the policy with no case here is a rule nobody has ever
    seen fire, which is how a gate ends up reporting green while enforcing
    nothing.
    """
    tested = {shape_id for shape_id, _ in ROTATION_SHAPES}
    configured = {shape.id for shape in policy.rotation_shapes}
    assert configured == tested, (
        "every rotation shape in credential_rotation_policy.json must have a "
        f"case in ROTATION_SHAPES. Untested: {sorted(configured - tested)!r}; "
        f"tested but not configured: {sorted(tested - configured)!r}"
    )


# --------------------------------------------------------------------------
# The consent citation itself
# --------------------------------------------------------------------------


def test_jake_is_an_approver(policy: Policy, ledger: Path) -> None:
    command = "aws secretsmanager rotate-secret --secret-id operator-k8s"
    assert check_bash_command(f"{command} {_cite(2)}", policy, ledger) == []


def test_lane_self_approval_is_refused(policy: Policy, ledger: Path) -> None:
    command = "aws secretsmanager rotate-secret --secret-id operator-k8s"
    findings = check_bash_command(f"{command} {_cite(3)}", policy, ledger)
    assert "consent_approver_not_authorized" in codes(findings)


def test_row_without_out_of_scope_is_refused(policy: Policy, ledger: Path) -> None:
    command = "aws secretsmanager rotate-secret --secret-id operator-k8s"
    findings = check_bash_command(f"{command} {_cite(4)}", policy, ledger)
    assert "consent_missing_scope_list" in codes(findings)


def test_citation_pointing_at_a_non_consent_row_is_refused(
    policy: Policy, ledger: Path
) -> None:
    """A CLAIM row carrying both scope lists is still not consent: the node answers no consent row."""
    command = "aws secretsmanager rotate-secret --secret-id operator-k8s"
    findings = check_bash_command(f"{command} {_cite(5)}", policy, ledger)
    assert "consent_stamp_absent" in codes(findings)


def test_scope_naming_a_different_credential_is_refused(
    policy: Policy, ledger: Path
) -> None:
    command = "aws secretsmanager rotate-secret --secret-id operator-k8s"
    findings = check_bash_command(f"{command} {_cite(6)}", policy, ledger)
    assert "consent_scope_omits_credential" in codes(findings)


def test_a_line_citation_is_refused_with_the_timestamp_form_named(
    policy: Policy, ledger: Path
) -> None:
    """The reader node has no line numbers; a line form is never resolved against anything."""
    command = "aws secretsmanager rotate-secret --secret-id operator-k8s"
    for line in (1, 9999):
        findings = check_bash_command(
            f"{command} # ROTATION-CONSENT: docs/tracking/ROLLING_WORK_LEDGER.md:{line}",
            policy,
            ledger,
        )
        assert "consent_line_form_unresolvable" in codes(findings)
        reason = next(
            f.fix for f in findings if f.code == "consent_line_form_unresolvable"
        )
        assert "<row timestamp>" in reason


def test_citation_to_a_non_canonical_path_is_refused(
    policy: Policy, ledger: Path
) -> None:
    """The consent row must live in the one append-only coordination surface.

    A lane that may cite any file it can write has not been gated at all.
    """
    (ledger / "scratch.md").write_text(GOOD_ROW + "\n", encoding="utf-8")
    command = "aws secretsmanager rotate-secret --secret-id operator-k8s"
    findings = check_bash_command(f"{command} {_cite(1, 'scratch.md')}", policy, ledger)
    assert "consent_path_not_canonical" in codes(findings)


def test_citation_escaping_omni_home_is_refused(policy: Policy, ledger: Path) -> None:
    command = "aws secretsmanager rotate-secret --secret-id operator-k8s"
    findings = check_bash_command(
        f"{command} {_cite(1, '../../etc/docs/tracking/ROLLING_WORK_LEDGER.md')}",
        policy,
        ledger,
    )
    assert "consent_path_not_canonical" in codes(findings)


def test_malformed_citation_is_refused(policy: Policy, ledger: Path) -> None:
    command = (
        "aws secretsmanager rotate-secret --secret-id operator-k8s "
        "# ROTATION-CONSENT: docs/tracking/ROLLING_WORK_LEDGER.md"
    )
    findings = check_bash_command(command, policy, ledger)
    assert "rotation_without_consent" in codes(findings)


def test_unresolvable_omni_home_is_refused(policy: Policy, tmp_path: Path) -> None:
    command = f"aws secretsmanager rotate-secret --secret-id operator-k8s {_cite(1)}"
    findings = check_bash_command(command, policy, tmp_path / "absent")
    assert "consent_ledger_unreadable" in codes(findings)


def test_consent_does_not_license_a_second_unscoped_credential(
    policy: Policy, ledger: Path
) -> None:
    """One citation authorises the credential its scope names, not the shell."""
    command = (
        "aws secretsmanager rotate-secret --secret-id operator-k8s && "
        "aws secretsmanager rotate-secret --secret-id unrelated-identity "
        f"{_cite(1)}"
    )
    findings = check_bash_command(command, policy, ledger)
    assert "consent_scope_omits_credential" in codes(findings)


# --------------------------------------------------------------------------
# Reads and the remedy are never gated
# --------------------------------------------------------------------------

READ_ONLY_COMMANDS = [
    "kubectl -n onex-dev get secret operator-k8s -o name",
    "kubectl -n onex-dev describe secret operator-k8s",
    "kubectl -n onex-dev get secrets",
    "aws secretsmanager get-secret-value --secret-id operator-k8s",
    "aws secretsmanager describe-secret --secret-id operator-k8s",
    "aws secretsmanager list-secrets",
    "aws iam list-access-keys --user-name operator-k8s",
    "gh secret list --repo OmniNode-ai/omniclaude",
    "kcadm.sh get clients -r onex",
    "curl -sS 'https://infisical.example/api/v3/secrets/raw/operator-k8s'",
    "psql -c 'SELECT rolname FROM pg_roles'",
    # The consumer-restart half of the remedy. Refusing it would make the
    # correct repair harder than the mistake, which is how a gate gets routed
    # around.
    "kubectl -n infisical-operator-system rollout restart "
    "deployment/secrets-operato-controller-manager",
    "kubectl -n onex-dev rollout restart deployment/omninode-runtime",
    # Ordinary traffic that merely mentions the vocabulary.
    "echo 'aws secretsmanager rotate-secret --secret-id operator-k8s'",
    "grep -rn 'create-access-key' docs/",
    "git commit -m 'docs: describe the rotate-secret path'",
]


@pytest.mark.parametrize("command", READ_ONLY_COMMANDS)
def test_read_only_and_remedy_commands_are_never_gated(
    command: str, policy: Policy, ledger: Path
) -> None:
    assert check_bash_command(command, policy, ledger) == [], command


# --------------------------------------------------------------------------
# Fail-closed on malformed input
# --------------------------------------------------------------------------


def test_unquotable_command_carrying_rotation_vocabulary_is_refused(
    policy: Policy, ledger: Path
) -> None:
    """An unbalanced quote is a command the guard cannot tokenise.

    It carries the vocabulary, so it is refused rather than assumed clean.
    """
    findings = check_bash_command(
        "aws secretsmanager rotate-secret --secret-id 'operator-k8s",
        policy,
        ledger,
    )
    assert "unevaluable" in codes(findings)


def test_non_string_command_is_refused(policy: Policy, ledger: Path) -> None:
    findings = check_bash_command(None, policy, ledger)  # type: ignore[arg-type]
    assert "unevaluable" in codes(findings)


def test_rotation_with_no_nameable_credential_is_refused(
    policy: Policy, ledger: Path
) -> None:
    """A shape whose credential cannot be read cannot be scope-checked."""
    findings = check_bash_command(
        f"aws secretsmanager rotate-secret {_cite(1)}", policy, ledger
    )
    assert "credential_unnamed" in codes(findings)


# --------------------------------------------------------------------------
# Policy loading
# --------------------------------------------------------------------------


def test_shipped_policy_names_exactly_two_approvers(policy: Policy) -> None:
    assert policy.approvers == frozenset({"operator", "jake"})


def test_policy_has_no_escape_entry() -> None:
    raw = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    flat = json.dumps({k: v for k, v in raw.items() if not k.startswith("$")}).lower()
    for escape in ("wildcard", '"any"', "exempt", "allow_all", "bypass"):
        assert escape not in flat, (
            f"credential_rotation_policy.json must carry no escape entry; "
            f"found {escape!r}"
        )


def test_malformed_policy_raises_rather_than_defaulting(tmp_path: Path) -> None:
    bad = tmp_path / "policy.json"
    bad.write_text("{ not json", encoding="utf-8")
    with pytest.raises(PolicyError):
        load_policy(bad)


def test_policy_missing_approvers_raises(tmp_path: Path) -> None:
    bad = tmp_path / "policy.json"
    bad.write_text(json.dumps({"rotation_shapes": []}), encoding="utf-8")
    with pytest.raises(PolicyError):
        load_policy(bad)


def test_policy_with_a_third_approver_raises(tmp_path: Path) -> None:
    """Exactly two people may approve. A third is a policy edit, not a config."""
    bad = tmp_path / "policy.json"
    raw = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    raw["approvers"] = ["operator", "jake", "some-lane"]
    bad.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(PolicyError):
        load_policy(bad)


# --------------------------------------------------------------------------
# The refusal text
# --------------------------------------------------------------------------


def test_refusal_states_the_ruling_and_the_exposure_bar(
    policy: Policy, ledger: Path
) -> None:
    findings = check_bash_command(
        "aws secretsmanager rotate-secret --secret-id operator-k8s", policy, ledger
    )
    reason = render_block_reason(findings, policy)
    lowered = reason.lower()
    assert "transcript" in lowered
    assert "is not exposure" in lowered
    assert "pushed to a remote" in lowered
    assert "operator" in lowered and "jake" in lowered
    assert "ROTATION-CONSENT: docs/tracking/" in reason
    assert reason.count("@<row timestamp>") == 2
    assert GATE_BIT_NAME in reason
    assert "no agent, lane or codex message is approval" in lowered


# --------------------------------------------------------------------------
# End to end, through the registered hook script
# --------------------------------------------------------------------------


def _run_hook(
    payload: dict[str, object], env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    base = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
    }
    base.update(env)
    return subprocess.run(
        ["bash", str(HOOK_SCRIPT)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=base,
        timeout=120,
        check=False,
    )


def test_hook_script_blocks_a_bare_rotation(tmp_path: Path, ledger: Path) -> None:
    result = _run_hook(
        {
            "tool_name": "Bash",
            "tool_input": {
                "command": ("aws secretsmanager rotate-secret --secret-id operator-k8s")
            },
        },
        {
            "OMNI_HOME": str(ledger),
            "CLAUDE_PROJECT_DIR": str(REPO_ROOT),
            "ONEX_HOOK_LOG": str(tmp_path / "hooks.log"),
        },
    )
    assert result.returncode == 2, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["decision"] == "block"
    assert "ROTATION-CONSENT" in payload["reason"]


def test_hook_script_allows_a_cited_rotation(tmp_path: Path, ledger: Path) -> None:
    result = _run_hook(
        {
            "tool_name": "Bash",
            "tool_input": {
                "command": (
                    "aws secretsmanager rotate-secret --secret-id operator-k8s "
                    "# ROTATION-CONSENT: docs/tracking/ROLLING_WORK_LEDGER.md@2026-09-05T12:00:00Z"
                )
            },
        },
        {
            "OMNI_HOME": str(ledger),
            "CLAUDE_PROJECT_DIR": str(REPO_ROOT),
            "ONEX_HOOK_LOG": str(tmp_path / "hooks.log"),
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_hook_script_passes_unrelated_traffic(tmp_path: Path, ledger: Path) -> None:
    result = _run_hook(
        {"tool_name": "Bash", "tool_input": {"command": "ls -la"}},
        {
            "OMNI_HOME": str(ledger),
            "CLAUDE_PROJECT_DIR": str(REPO_ROOT),
            "ONEX_HOOK_LOG": str(tmp_path / "hooks.log"),
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_hook_script_refuses_malformed_json_carrying_the_vocabulary(
    tmp_path: Path, ledger: Path
) -> None:
    result = subprocess.run(
        ["bash", str(HOOK_SCRIPT)],
        input='{"tool_name": "Bash", "tool_input": {"command": "aws secretsmanager rotate-secret',
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "OMNI_HOME": str(ledger),
            "CLAUDE_PROJECT_DIR": str(REPO_ROOT),
            "ONEX_HOOK_LOG": str(tmp_path / "hooks.log"),
        },
        timeout=120,
        check=False,
    )
    assert result.returncode == 2, result.stdout + result.stderr


def test_disabled_hook_allows_and_logs(tmp_path: Path, ledger: Path) -> None:
    """A deliberate disable is allowed, and it is LOGGED, never silent.

    The OMN-13244 history is a hook going dark with no repo-visible signal for
    months; a bare `|| exit 0` here would reproduce that one mask edit at a
    time.
    """
    log = tmp_path / "hooks.log"
    result = _run_hook(
        {
            "tool_name": "Bash",
            "tool_input": {
                "command": ("aws secretsmanager rotate-secret --secret-id operator-k8s")
            },
        },
        {
            "OMNI_HOME": str(ledger),
            "CLAUDE_PROJECT_DIR": str(REPO_ROOT),
            "ONEX_HOOK_LOG": str(log),
            "ONEX_HOOKS_MASK": "0x0",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert log.exists(), "a disabled run must leave a log line"
    text = log.read_text(encoding="utf-8")
    assert "DISABLED" in text
    assert GATE_BIT_NAME in text


def test_hook_script_logs_a_refusal(tmp_path: Path, ledger: Path) -> None:
    log = ledger / ".onex_state/hooks/logs/hooks.log"
    _run_hook(
        {
            "tool_name": "Bash",
            "tool_input": {
                "command": "gh secret delete operator-k8s --repo OmniNode-ai/omniclaude"
            },
        },
        {
            "OMNI_HOME": str(ledger),
            "CLAUDE_PROJECT_DIR": str(REPO_ROOT),
            "ONEX_HOOK_LOG": str(log),
        },
    )
    assert "class=refusal" in _read_refusal_log(log)


def _read_refusal_log(log: Path) -> str:
    """Wait for the existing asynchronous recorder on the declared surface."""
    import time

    deadline = time.monotonic() + 5
    text = ""
    while time.monotonic() < deadline:
        text = log.read_text(encoding="utf-8") if log.exists() else ""
        if "class=refusal" in text:
            break
        time.sleep(0.02)
    assert "guard=pre_tool_use_credential_rotation_guard.sh |" in text
    assert "lane_source=" in text
    return text


# --------------------------------------------------------------------------
# Registration
# --------------------------------------------------------------------------


def test_hook_is_registered_on_the_bash_matcher() -> None:
    # OMN-20118: registered through the one Bash guards entrypoint, which
    # sources this guard in its former order.
    assert is_live_on_bash_matcher("pre_tool_use_credential_rotation_guard.sh"), (
        "the guard must be live on the Bash matcher"
    )


def test_borrowed_bit_namesake_stays_unregistered() -> None:
    """The borrow is only safe while the namesake is not itself registered.

    Re-registering pre_tool_use_authorization_shim.sh would silently put two
    controls behind one mask bit. That turns this suite red instead.
    """
    raw = (REPO_ROOT / "plugins" / "onex" / "hooks" / "hooks.json").read_text(
        encoding="utf-8"
    )
    assert "pre_tool_use_authorization_shim.sh" not in raw, (
        "pre_tool_use_authorization_shim.sh is registered again, so "
        f"`onex hooks disable {GATE_BIT_NAME}` would disable two controls. "
        "Give the rotation guard its own bit before re-registering it."
    )


def test_hook_is_declared_in_the_typed_inventory() -> None:
    inventory = (
        REPO_ROOT / "plugins" / "onex" / "hooks" / "contracts" / "hook_inventory.yaml"
    ).read_text(encoding="utf-8")
    assert "pre_tool_use_credential_rotation_guard.sh" in inventory
    assert "OMN-17957" in inventory


def test_hook_is_classified_in_the_distribution_manifest() -> None:
    manifest = (REPO_ROOT / "plugins" / "distribution_manifest.yaml").read_text(
        encoding="utf-8"
    )
    assert "hooks/scripts/pre_tool_use_credential_rotation_guard.sh" in manifest, (
        "the guard must be classified in the distribution manifest"
    )


# --------------------------------------------------------------------------
# OMN-18175: the selection surface is the command and its arguments
# --------------------------------------------------------------------------
#
# A heredoc BODY is data the command writes, not a command the shell runs. Two
# lanes were refused in four days for writing an ordinary file -- one a findings
# document, one a test fixture -- because the body named credential vocabulary
# and an apostrophe in the prose left the whole command untokenisable. The
# refusal itself was correct fail-closed behaviour; the defect is that the
# command was selected for evaluation at all.
#
# Recorded at docs/tracking/ROLLING_WORK_LEDGER.md:8464 and :8479.

#: Occurrence 2's shape: a TERMINAL row written through a heredoc and appended
#: by ledger_lock.py. The body names the guarded vocabulary precisely because
#: an honest closeout row asserts the ABSENCE of an identity-store operation,
#: and it carries the ordinary English apostrophes that broke the tokeniser.
LEDGER_ROW_HEREDOC = (
    "cat > /tmp/row.md <<'ROW'\n"
    "2026-09-11T08:00:00Z | TERMINAL | lane=fixture-lane | the lane's own row: "
    "no identity-store operation of any kind, no secret read or written, no "
    "access-key minted, no kcadm call, and the phase's own probes printed no "
    "protected value.\n"
    "ROW\n"
    "python3 scripts/ledger_lock.py "
    "docs/tracking/ROLLING_WORK_LEDGER.md --append-file /tmp/row.md"
)

#: Occurrence 1's shape: a findings document whose prose describes a stored key
#: reference.
FINDINGS_DOC_HEREDOC = (
    "cat > reports/findings.md <<'MD'\n"
    "The cloud client is blocked. It resolves its client_secret_ref from the "
    "store, so the lane's next step is to re-issue nothing and read the "
    "api-key reference instead.\n"
    "MD"
)

#: Occurrence 2 of the same class from a different direction: source code whose
#: fixtures necessarily name credential fields.
TEST_FIXTURE_HEREDOC = (
    "cat > tests/test_confidential_client.py <<'PY'\n"
    "FIXTURE = {'client_secret_ref': 'x', 'api-key': 'y'}  # don't re-issue\n"
    "PY"
)

#: Every term the shell pre-filter greps for, plus a complete rotation recipe,
#: written into a document. Documenting a rotation is not performing one -- the
#: same rule that lets `echo 'aws secretsmanager rotate-secret'` through.
RUNBOOK_HEREDOC = (
    "cat > runbooks/rotation.md <<'DOC'\n"
    "To rotate: aws secretsmanager rotate-secret --secret-id operator-k8s, then "
    "aws iam create-access-key --user-name operator-k8s, then kcadm.sh update "
    "clients/operator-k8s/client-secret, then in psql ALTER ROLE operator-k8s "
    "PASSWORD 'x' (ALTER USER works too), then gh secret set OPERATOR_K8S, "
    "then kubectl create secret generic operator-k8s. Never use access_key "
    "material from the transcript.\n"
    "DOC"
)

NOT_SELECTED_HEREDOCS = [
    ("ledger_row", LEDGER_ROW_HEREDOC),
    ("findings_doc", FINDINGS_DOC_HEREDOC),
    ("test_fixture", TEST_FIXTURE_HEREDOC),
    ("runbook", RUNBOOK_HEREDOC),
]


@pytest.mark.parametrize(
    ("label", "command"),
    NOT_SELECTED_HEREDOCS,
    ids=[label for label, _ in NOT_SELECTED_HEREDOCS],
)
def test_heredoc_body_is_not_the_selection_surface(
    label: str, command: str, policy: Policy, ledger: Path
) -> None:
    """AC-1. A command whose only guarded vocabulary is in a heredoc body passes.

    Falsified by any finding at all -- an `unevaluable` refusal included, since
    a body that is never evaluated cannot make a command unevaluable.
    """
    assert check_bash_command(command, policy, ledger) == [], label


@pytest.mark.parametrize(
    ("label", "command"),
    NOT_SELECTED_HEREDOCS,
    ids=[label for label, _ in NOT_SELECTED_HEREDOCS],
)
def test_non_selection_of_a_heredoc_body_is_recorded(
    label: str, command: str, policy: Policy, ledger: Path
) -> None:
    """AC-2. The skip is auditable, and it never echoes the body.

    A body can hold a credential value, so the note carries the delimiter, the
    byte count and the program the body was redirected to -- never content.
    """
    decision = evaluate_bash_command(command, policy, ledger)
    assert decision.findings == []
    assert decision.notes, "a dropped heredoc body must be recorded, not silent"
    note = " ".join(decision.notes)
    assert "heredoc" in note.lower()
    for secret_ish in ("operator-k8s", "client_secret_ref", "identity-store"):
        assert secret_ish not in note, (
            f"the non-selection note must not echo body content ({secret_ish!r})"
        )


def test_file_named_by_append_file_is_never_read(
    policy: Policy, ledger: Path, tmp_path: Path
) -> None:
    """AC-1, the other half. The guard opens no file the command names.

    The rotation recipe here is real and on disk. It is not a command this
    session runs, so it is not this session's rotation.
    """
    row = tmp_path / "row.md"
    row.write_text(
        "aws secretsmanager rotate-secret --secret-id operator-k8s\n",
        encoding="utf-8",
    )
    command = (
        "python3 scripts/ledger_lock.py "
        f"docs/tracking/ROLLING_WORK_LEDGER.md --append-file {row}"
    )
    assert check_bash_command(command, policy, ledger) == []


def test_a_single_line_command_is_never_rewritten(policy: Policy) -> None:
    """The stripper can only remove whole lines AFTER the operator's line.

    A heredoc body begins on the next line, so a one-line command has no body
    to remove and its text reaches the tokeniser byte-identical. This is what
    makes the change safe for every shape in ROTATION_SHAPES, all of which are
    written on one line.
    """
    for _, command in ROTATION_SHAPES:
        visible, heredocs = split_heredocs(command)
        assert visible == command, command
        assert heredocs == {}, command


def test_here_string_is_not_a_heredoc(policy: Policy, ledger: Path) -> None:
    """`<<<` feeds an argument, not a body, and stays inside the surface."""
    command = "psql -h h <<< \"ALTER ROLE operator-k8s PASSWORD 'x'\""
    assert "rotation_without_consent" in codes(
        check_bash_command(command, policy, ledger)
    )


# -- AC-3: the refusal path is untouched ----------------------------------


def test_rotation_beside_a_document_heredoc_is_still_refused(
    policy: Policy, ledger: Path
) -> None:
    """The body is dropped; the command it accompanies is not."""
    command = (
        f"{FINDINGS_DOC_HEREDOC}\n"
        "aws secretsmanager rotate-secret --secret-id operator-k8s"
    )
    findings = check_bash_command(command, policy, ledger)
    assert "rotation_without_consent" in codes(findings)
    assert any(f.credential == "operator-k8s" for f in findings)


def test_untokenisable_arguments_are_still_refused_when_a_heredoc_is_present(
    policy: Policy, ledger: Path
) -> None:
    """AC-3. Stripping the body does not rescue an unbalanced quote in the args.

    The apostrophe that matters is the one on the command line.
    """
    command = (
        "cat > /tmp/note.md <<'MD'\nthe lane's own note\nMD\n"
        "aws secretsmanager rotate-secret --secret-id 'operator-k8s"
    )
    assert "unevaluable" in codes(check_bash_command(command, policy, ledger))


EXECUTED_HEREDOCS = [
    (
        "bash",
        "bash <<'SH'\naws secretsmanager rotate-secret --secret-id operator-k8s\nSH",
    ),
    (
        "sh_dash_s",
        "sh -s <<'SH'\ngh secret delete operator-k8s --repo OmniNode-ai/omniclaude\nSH",
    ),
    (
        "ssh",
        "ssh host <<'SH'\nkubectl -n onex-dev delete secret operator-k8s\nSH",
    ),
]


@pytest.mark.parametrize(
    ("label", "command"),
    EXECUTED_HEREDOCS,
    ids=[label for label, _ in EXECUTED_HEREDOCS],
)
def test_rotation_inside_an_executed_heredoc_is_refused(
    label: str, command: str, policy: Policy, ledger: Path
) -> None:
    """AC-3. A body fed to an interpreter IS a command, so it stays in scope.

    This is the half that must not be lost when bodies stop being tokenised
    with the command line: `cat` writes its body to a file, `bash` and `ssh`
    run it.
    """
    assert "rotation_without_consent" in codes(
        check_bash_command(command, policy, ledger)
    ), label


def test_untokenisable_executed_heredoc_body_is_refused(
    policy: Policy, ledger: Path
) -> None:
    """An executed body that cannot be parsed is refused, never assumed clean."""
    command = (
        "bash <<'SH'\naws secretsmanager rotate-secret --secret-id 'operator-k8s\nSH"
    )
    assert "unevaluable" in codes(check_bash_command(command, policy, ledger))


def test_sql_in_a_psql_heredoc_is_refused(policy: Policy, ledger: Path) -> None:
    """A body fed to a credential-surface program is that program's argument.

    `psql <<EOF ALTER ROLE ... PASSWORD ... EOF` is the same rotation as
    `psql -c "ALTER ROLE ... PASSWORD ..."` and is refused on the same terms.
    """
    command = "psql -h h -U u <<'SQL'\nALTER ROLE operator-k8s PASSWORD 'new';\nSQL"
    findings = check_bash_command(command, policy, ledger)
    assert "rotation_without_consent" in codes(findings)
    assert any(f.credential == "operator-k8s" for f in findings)


def test_heredoc_marker_is_never_reported_as_the_credential(
    policy: Policy, ledger: Path
) -> None:
    """The placeholder that tracks body ownership must not look like a name."""
    command = (
        "gh secret set operator-k8s --repo OmniNode-ai/omniclaude <<'VAL'\nxx\nVAL"
    )
    findings = check_bash_command(command, policy, ledger)
    assert findings, "gh secret set is still a rotation"
    assert [f.credential for f in findings] == ["operator-k8s"], findings


def test_an_executed_heredoc_rotation_can_be_authorised(
    policy: Policy, ledger: Path
) -> None:
    """The citation is read from the command line and from executed bodies."""
    command = (
        f"bash <<'SH'\naws secretsmanager rotate-secret --secret-id operator-k8s "
        f"{_cite(1)}\nSH"
    )
    assert check_bash_command(command, policy, ledger) == []


def test_citation_hidden_in_a_document_body_does_not_authorise(
    policy: Policy, ledger: Path
) -> None:
    """A citation in dropped text authorises nothing -- it was never read."""
    command = (
        f"cat > /tmp/note.md <<'MD'\n{_cite(1)}\nMD\n"
        "aws secretsmanager rotate-secret --secret-id operator-k8s"
    )
    assert "rotation_without_consent" in codes(
        check_bash_command(command, policy, ledger)
    )


# -- An unquoted newline ends a command -----------------------------------


LATER_LINE_ROTATIONS = [
    (
        "after_an_echo",
        "echo starting\naws secretsmanager rotate-secret --secret-id operator-k8s",
    ),
    (
        "after_a_heredoc",
        f"{TEST_FIXTURE_HEREDOC}\ngh secret delete operator-k8s --repo OmniNode-ai/omniclaude",
    ),
    (
        "after_a_comment",
        "# rotate the pair\nkubectl -n onex-dev delete secret operator-k8s",
    ),
]


@pytest.mark.parametrize(
    ("label", "command"),
    LATER_LINE_ROTATIONS,
    ids=[label for label, _ in LATER_LINE_ROTATIONS],
)
def test_a_rotation_on_a_later_line_is_refused(
    label: str, command: str, policy: Policy, ledger: Path
) -> None:
    """`shlex` reads an unquoted newline as whitespace, not as a separator.

    The shipped guard therefore merged every line of a multi-line command into
    one segment and read its program from line 1, so
    `echo hi\\naws secretsmanager rotate-secret ...` was ADMITTED. Heredocs make
    multi-line commands the normal shape here, so the separator is explicit.
    """
    assert "rotation_without_consent" in codes(
        check_bash_command(command, policy, ledger)
    ), label


def test_a_newline_inside_a_quoted_argument_does_not_split(
    policy: Policy, ledger: Path
) -> None:
    """Falsifier for the rule above: a quoted newline is part of an argument."""
    command = "psql -c \"ALTER ROLE operator-k8s\n  PASSWORD 'new'\""
    findings = check_bash_command(command, policy, ledger)
    assert "rotation_without_consent" in codes(findings)
    assert any(f.credential == "operator-k8s" for f in findings)


def test_a_backslash_continuation_does_not_split(policy: Policy, ledger: Path) -> None:
    """The other falsifier: a continued line is one command, not two.

    Split here and the first segment would be `aws secretsmanager` with no
    mutating subcommand, which matches nothing and would admit the rotation.
    """
    command = "aws secretsmanager \\\n  rotate-secret --secret-id operator-k8s"
    assert "rotation_without_consent" in codes(
        check_bash_command(command, policy, ledger)
    )


# -- AC-5: the vocabulary is not narrowed ---------------------------------


def test_shell_prefilter_vocabulary_is_unchanged() -> None:
    """AC-5. The fix is the matching surface, never the vocabulary.

    A patch that made the heredoc cases pass by deleting a term from the
    pre-filter or the policy would fail this ticket, so both are pinned: the
    terms here, and every shape by test_every_configured_shape_has_a_test.
    """
    script = HOOK_SCRIPT.read_text(encoding="utf-8")
    assert (
        "'secret|access-key|access_key|kcadm|alter[[:space:]]+(role|user)'" in script
    ), "the pre-filter vocabulary must stay as shipped"


def test_policy_still_names_every_shipped_shape(policy: Policy) -> None:
    """AC-5, restated as a count so a deletion cannot pass quietly."""
    assert len(policy.rotation_shapes) == 15
    assert policy.approvers == {"operator", "jake"}


# -- End to end, through the registered hook script ------------------------


def test_hook_script_allows_a_document_heredoc_and_logs_the_skip(
    tmp_path: Path, ledger: Path
) -> None:
    """AC-1 and AC-2 at the seam the lanes actually hit."""
    log = tmp_path / "hooks.log"
    result = _run_hook(
        {"tool_name": "Bash", "tool_input": {"command": LEDGER_ROW_HEREDOC}},
        {
            "OMNI_HOME": str(ledger),
            "CLAUDE_PROJECT_DIR": str(REPO_ROOT),
            "ONEX_HOOK_LOG": str(log),
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert log.exists(), "the non-selection must leave a log line"
    text = log.read_text(encoding="utf-8")
    assert "NOT SELECTED" in text, text
    assert "BLOCKED" not in text, text


def test_hook_script_still_blocks_a_rotation_beside_a_heredoc(
    tmp_path: Path, ledger: Path
) -> None:
    log = ledger / ".onex_state/hooks/logs/hooks.log"
    result = _run_hook(
        {
            "tool_name": "Bash",
            "tool_input": {
                "command": (
                    f"{FINDINGS_DOC_HEREDOC}\n"
                    "aws secretsmanager rotate-secret --secret-id operator-k8s"
                )
            },
        },
        {
            "OMNI_HOME": str(ledger),
            "CLAUDE_PROJECT_DIR": str(REPO_ROOT),
            "ONEX_HOOK_LOG": str(log),
        },
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "class=refusal" in _read_refusal_log(log)


# --------------------------------------------------------------------------
# The timestamp citation form, which a ledger roll cannot move (OMN-18620)
# --------------------------------------------------------------------------
# A line number is only true until the ledger is next rolled. A cap-crossing
# roll on 2026-09-17 removed 926 lines from the top of the live file, moving the
# operator's qwen hold ruling from :4311 to :3385 and a consent row from :4367
# to :3441. A pending rotation citing either by line would then resolve to a
# DIFFERENT row, and this guard would refuse a legitimate rotation while giving
# a reason that describes the wrong row entirely.
#
# A row timestamp travels with the row, including into the archive when it is
# rolled, so the timestamp form survives any number of rolls.
_UNIQUE_STAMP = "2026-09-06T08:30:00Z"
_UNIQUE_ROW = GOOD_ROW.replace("2026-09-05T12:00:00Z", _UNIQUE_STAMP)

_ROTATE = (
    "infisical identity universal-auth client-secret create --identity operator-k8s"
)


def _stamp_cite(stamp: str, path: str = "docs/tracking/ROLLING_WORK_LEDGER.md") -> str:
    return f"# ROTATION-CONSENT: {path}@{stamp}"


@pytest.fixture
def stamped_home(tmp_path: Path) -> Path:
    """An OMNI_HOME whose reader answers exactly one uniquely-stamped consent row."""
    _serve(tmp_path, [CLAIM_ROW, _UNIQUE_ROW])
    return tmp_path


def _guard(home: Path, command: str, policy: Policy) -> list[Finding]:
    return check_bash_command(command, policy, home)


def test_a_timestamp_citation_resolves_the_consent_row(
    policy: Policy, stamped_home: Path
) -> None:
    findings = _guard(stamped_home, f"{_ROTATE} {_stamp_cite(_UNIQUE_STAMP)}", policy)
    assert findings == [], f"a valid timestamp citation was refused: {findings}"


def test_a_line_citation_never_resolves_the_same_row(
    policy: Policy, stamped_home: Path
) -> None:
    line_cite = "# ROTATION-CONSENT: docs/tracking/ROLLING_WORK_LEDGER.md:2"
    findings = _guard(stamped_home, f"{_ROTATE} {line_cite}", policy)
    assert "consent_line_form_unresolvable" in codes(findings), findings


def test_the_consent_row_is_read_from_the_reader_node_never_a_file(
    policy: Policy, stamped_home: Path
) -> None:
    """AC2: no ledger file on disk, and a planted file is not consulted either.

    The cited ledger path does not exist under the home, and the one question the reader
    node was asked is the cited instant and the consent kind.
    """
    assert not (stamped_home / "docs").exists()
    findings = _guard(stamped_home, f"{_ROTATE} {_stamp_cite(_UNIQUE_STAMP)}", policy)
    assert findings == []
    calls = (stamped_home / ".reader-fixture" / "calls.log").read_text().splitlines()
    assert calls == [f"{crg.CONSENT_READER} {_UNIQUE_STAMP} OPERATOR-CONSENT"]


def test_a_consent_row_planted_in_the_ledger_file_is_not_read(
    policy: Policy, tmp_path: Path
) -> None:
    """The reader node is the only source: a file naming the cited row proves nothing."""
    _serve(tmp_path, [CLAIM_ROW])
    tracking = tmp_path / "docs" / "tracking"
    tracking.mkdir(parents=True)
    (tracking / "ROLLING_WORK_LEDGER.md").write_text(
        _UNIQUE_ROW + "\n", encoding="utf-8"
    )
    findings = _guard(tmp_path, f"{_ROTATE} {_stamp_cite(_UNIQUE_STAMP)}", policy)
    assert "consent_stamp_absent" in codes(findings), findings


def _plant_ledger_file(home: Path) -> None:
    """A ledger file holding the consent row: a guard that fell back to it would allow."""
    tracking = home / "docs" / "tracking"
    tracking.mkdir(parents=True, exist_ok=True)
    (tracking / "ROLLING_WORK_LEDGER.md").write_text(
        _UNIQUE_ROW + "\n", encoding="utf-8"
    )


def test_unanswered_reader_leaves_the_rotation_refused(
    policy: Policy, stamped_home: Path
) -> None:
    """AC3: a reader node that does not answer is an unreadable ledger, never an allow."""
    _plant_ledger_file(stamped_home)
    (stamped_home / ".reader-fixture" / "down").write_text("", encoding="utf-8")
    findings = _guard(stamped_home, f"{_ROTATE} {_stamp_cite(_UNIQUE_STAMP)}", policy)
    assert "consent_ledger_unreadable" in codes(findings), findings


def test_unanswered_reader_that_times_out_leaves_the_rotation_refused(
    policy: Policy, stamped_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _plant_ledger_file(stamped_home)
    (stamped_home / ".reader-fixture" / "slow").write_text("", encoding="utf-8")
    monkeypatch.setattr(crg, "READ_TIMEOUT_S", 1)
    findings = _guard(stamped_home, f"{_ROTATE} {_stamp_cite(_UNIQUE_STAMP)}", policy)
    assert "consent_ledger_unreadable" in codes(findings), findings


def test_unanswered_reader_with_no_interpreter_leaves_the_rotation_refused(
    policy: Policy, tmp_path: Path
) -> None:
    _plant_ledger_file(tmp_path)
    findings = _guard(tmp_path, f"{_ROTATE} {_stamp_cite(_UNIQUE_STAMP)}", policy)
    assert "consent_ledger_unreadable" in codes(findings), findings


def test_an_absent_timestamp_is_refused(policy: Policy, stamped_home: Path) -> None:
    findings = _guard(
        stamped_home, f"{_ROTATE} {_stamp_cite('2026-01-01T00:00:00Z')}", policy
    )
    assert "consent_stamp_absent" in codes(findings)


def test_an_ambiguous_timestamp_is_refused_not_picked(
    policy: Policy, tmp_path: Path
) -> None:
    """Ambiguity is a refusal, never a choice.

    Two lanes can append inside the same second, so a row timestamp is not guaranteed
    unique. Choosing among them would mean this guard authorising a rotation against a row
    nobody cited, which is worse than refusing.
    """
    twin = _UNIQUE_ROW.replace("lane=fixture-lane", "lane=another-lane")
    _serve(tmp_path, [_UNIQUE_ROW, twin])
    findings = _guard(tmp_path, f"{_ROTATE} {_stamp_cite(_UNIQUE_STAMP)}", policy)
    assert "consent_stamp_ambiguous" in codes(findings)
    reason = next(f.reason for f in findings if f.code == "consent_stamp_ambiguous")
    assert "2 rows" in reason, reason


def test_a_timestamp_quoted_inside_a_row_body_does_not_resolve(
    policy: Policy, tmp_path: Path
) -> None:
    """Matched on the row's FIRST field, not anywhere in the line.

    Rows routinely quote other rows' timestamps. Matching those would resolve a citation to
    a row that merely mentions the one meant; the guard re-checks the first field of every
    row the node returns.
    """
    mentioning = _UNIQUE_ROW.replace(_UNIQUE_STAMP, "2026-09-06T09:00:00Z", 1)
    _serve(tmp_path, [mentioning + f" | see {_UNIQUE_STAMP} for the consent"])
    bus = tmp_path / ".reader-fixture"
    # A node that answered a row whose own stamp differs from the cited instant.
    python = tmp_path / ".onex-dispatch-venv" / "bin" / "python"
    python.write_text(f"#!/bin/sh\ncat {bus / 'rows.txt'}\n", encoding="utf-8")
    findings = _guard(tmp_path, f"{_ROTATE} {_stamp_cite(_UNIQUE_STAMP)}", policy)
    assert "consent_stamp_absent" in codes(findings), (
        f"a row that merely mentions the timestamp resolved the citation: {findings}"
    )


def test_a_non_consent_row_cited_by_timestamp_is_refused(
    policy: Policy, stamped_home: Path
) -> None:
    """Control: a CLAIM row is not an OPERATOR-CONSENT row, so the node answers none."""
    findings = _guard(
        stamped_home, f"{_ROTATE} {_stamp_cite('2026-09-05T11:00:00Z')}", policy
    )
    assert findings, "citing a CLAIM row by timestamp was allowed"
    assert "consent_stamp_absent" in codes(findings)


def test_a_non_consent_row_the_node_answers_is_still_refused(
    policy: Policy, tmp_path: Path
) -> None:
    """Control: a row the node answers is still checked for its own kind."""
    python = tmp_path / ".onex-dispatch-venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f"#!/bin/sh\necho '{CLAIM_ROW}'\n", encoding="utf-8")
    python.chmod(0o755)
    findings = _guard(
        tmp_path, f"{_ROTATE} {_stamp_cite('2026-09-05T11:00:00Z')}", policy
    )
    assert "consent_row_not_operator_consent" in codes(findings), findings


def test_the_citation_grammar_takes_its_surface_from_the_policy(policy: Policy) -> None:
    """OMN-26330: the refusal teaches the surface the policy declares, not a file of its own."""
    other = dataclasses.replace(policy, consent_ledger_paths=frozenset({"docs/x.md"}))
    findings = check_bash_command(
        "aws secretsmanager rotate-secret --secret-id operator-k8s", other, Path("/x")
    )
    reason = render_block_reason(findings, other)
    assert reason.count("ROTATION-CONSENT: docs/x.md@<row timestamp>") == 2


# --------------------------------------------------------------------------
# OMN-28150: a lone dash is never stored as a GitHub secret
# --------------------------------------------------------------------------

_SET = "gh secret set SLACK_BOT_TOKEN"

LONE_DASH_WRITES = [
    f"{_SET} --body -",
    f"{_SET} --body=-",
    f"{_SET} --body '-' --repo OmniNode-ai/omniclaude",
    f"{_SET} -b -",
    f"{_SET} -b-",
    f"{_SET} -b=-",
    f"printf '%s' \"$VALUE\" | {_SET} --body -",
    f"echo - | {_SET}",
    f"echo -n - | {_SET}",
    f"printf '%s' - | {_SET}",
    f"{_SET} <<< -",
    f"{_SET} <<EOF\n-\nEOF",
    f"bash -c '{_SET} --body -'",
    f"ssh build-host '{_SET} --body -'",
    f"bash <<'EOF'\nset -e\n{_SET} --body -\nEOF",
    f"for r in a b; do {_SET} --body - --repo $r; done",
    f"if true; then {_SET} -b -; fi",
    f"( {_SET} --body - )",
]


@pytest.mark.parametrize("command", LONE_DASH_WRITES)
def test_a_lone_dash_secret_is_refused(
    command: str, policy: Policy, ledger: Path
) -> None:
    findings = check_bash_command(command, policy, ledger)
    assert "secret_value_is_lone_dash" in codes(findings), command
    reason = render_block_reason(findings, policy)
    assert "on stdin with no --body" in reason


def test_consent_does_not_admit_a_lone_dash(policy: Policy, ledger: Path) -> None:
    row = GOOD_ROW.replace(
        "rotate the Infisical operator-k8s client secret", "set SLACK_BOT_TOKEN"
    )
    _serve(ledger, [row])
    command = f"{_SET} --body - {_cite(1)}"
    assert codes(check_bash_command(command, policy, ledger)) == {
        "secret_value_is_lone_dash"
    }


@pytest.mark.parametrize(
    "command",
    [
        f"printf '%s' \"$VALUE\" | {_SET}",
        f'{_SET} --body "$VALUE"',
        f"{_SET} < value.txt",
        f"echo -; printf '%s' \"$VALUE\" | {_SET}",
        f"echo - | cat; {_SET} < value.txt",
    ],
)
def test_a_real_value_form_gets_no_lone_dash_finding(
    command: str, policy: Policy, ledger: Path
) -> None:
    found = codes(check_bash_command(command, policy, ledger))
    assert found == {"rotation_without_consent"}, command


@pytest.mark.parametrize(
    "command",
    [
        f"echo '{_SET} --body -'",
        f"cat > notes.md <<'EOF'\n{_SET} --body -\nEOF",
        "gh secret list --repo OmniNode-ai/omniclaude",
    ],
)
def test_text_about_a_lone_dash_is_not_refused(
    command: str, policy: Policy, ledger: Path
) -> None:
    assert check_bash_command(command, policy, ledger) == []


def test_hook_script_blocks_a_lone_dash_secret(tmp_path: Path, ledger: Path) -> None:
    result = _run_hook(
        {"tool_name": "Bash", "tool_input": {"command": f"{_SET} --body -"}},
        {
            "OMNI_HOME": str(ledger),
            "CLAUDE_PROJECT_DIR": str(REPO_ROOT),
            "ONEX_HOOK_LOG": str(tmp_path / "hooks.log"),
        },
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "secret_value_is_lone_dash" in json.loads(result.stdout)["reason"]


# --------------------------------------------------------------------------
# A command that reads a pod's login or environment (OMN-28346)
#
# The first two cases are the recorded shapes: a heredoc script run inside a pod
# with ``kubectl exec``, and a shell run inside a container with ``docker exec``.
# No case holds a credential value.
# --------------------------------------------------------------------------

KUBECTL_SCRIPT = """kubectl exec -i -n demo-ns deploy/omninode-runtime -- python - <<'PY'
import os
from kafka import KafkaAdminClient
client = KafkaAdminClient(sasl_plain_password=os.environ["KAFKA_SASL_PASSWORD"])
print(client.list_consumer_groups())
PY"""

DOCKER_SHELL = (
    "docker exec omnibase-infra-runtime sh -c "
    '\'psql "$OMNIBASE_INFRA_DB_URL" -c "select count(*) from runs"\''
)

POD_READ_REFUSED = {
    "kubectl-heredoc-script": KUBECTL_SCRIPT,
    "docker-shell": DOCKER_SHELL,
    "env": "kubectl exec -n demo-ns pod/x -- env",
    "env-piped-on-host": "kubectl exec x -- env | grep KAFKA",
    "env-sorted-in-shell": "docker exec -it c bash -c 'env | sort'",
    "printenv": "docker exec c printenv",
    "proc-environ": "kubectl exec x -c main -- cat /proc/1/environ",
    "piped-script": (
        "echo 'import os; print(os.environ)' | kubectl exec -i x -- python3 -"
    ),
    "script-written-then-fed": (
        "cat > /tmp/p.py <<'EOF'\nimport os\nprint(os.getenv('A'))\nEOF\n"
        "kubectl exec -i x -- python - < /tmp/p.py"
    ),
    "heredoc-shell": "docker exec -i c sh <<'EOF'\nset\nEOF",
    "compose-exec": "docker compose -p lab exec -T db printenv",
    "over-ssh": "ssh host 'docker exec c env'",
    "command-substitution": 'X="$(kubectl exec x -- printenv A)"',
    "timeout-wrapper": "timeout 30 kubectl exec x -- env",
    "node": "kubectl exec x -- node -e 'console.log(process.env)'",
}

POD_READ_ALLOWED = {
    "list-files": "kubectl exec -n demo-ns deploy/x -- ls /app",
    "import-probe": (
        "kubectl exec x -- python -c 'import omnimarket; print(omnimarket.__file__)'"
    ),
    "psql-select": "docker exec pg psql -U postgres -d d -c 'select 1'",
    "rpk-describe": "kubectl exec redpanda-0 -- rpk group describe my-group",
    "env-runs-a-program": "kubectl exec x -- env PYTHONUNBUFFERED=1 python -V",
    "shell-set-flag": "docker exec c sh -c 'set -e; ls /tmp'",
    "script-without-reads": ("kubectl exec -i x -- python - <<'PY'\nprint('ok')\nPY"),
    "host-env-only": "env | grep KUBE; kubectl exec x -- date",
    "host-env-flag": 'docker exec -e PGPASSWORD="$PGPASSWORD" pg psql -c "select 1"',
    "prose": "echo 'never run kubectl exec x -- env'",
    "grep-vocabulary": "grep -rn 'kubectl exec.*os.environ' docs/",
    "commit-message": (
        "git commit -m \"$(cat <<'EOF'\nrefuse kubectl exec x -- env\nEOF\n)\""
    ),
    "heredoc-document": "cat > notes.md <<'EOF'\nkubectl exec x -- env\nEOF",
    "no-exec": "printenv HOME",
}


@pytest.mark.parametrize(
    "command", POD_READ_REFUSED.values(), ids=POD_READ_REFUSED.keys()
)
def test_in_pod_login_read_is_refused(command: str, tmp_path: Path) -> None:
    policy = load_policy()
    findings = check_bash_command(command, policy, tmp_path)
    assert [f.code for f in findings] == ["pod_login_read"], findings
    reason = render_block_reason(findings, policy)
    assert "OMN-18505" in reason
    assert "credential rotation" not in reason


@pytest.mark.parametrize(
    "command", POD_READ_ALLOWED.values(), ids=POD_READ_ALLOWED.keys()
)
def test_exec_reading_no_environment_is_allowed(command: str, tmp_path: Path) -> None:
    assert check_bash_command(command, load_policy(), tmp_path) == []


def _run_pod_read_hook(
    script: str, command: str, tmp_path: Path
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "OMNI_HOME": str(tmp_path),
        "CLAUDE_PROJECT_DIR": str(REPO_ROOT),
        "ONEX_STATE_DIR": str(tmp_path / "state"),
        "ONEX_HOOK_LOG": str(tmp_path / "hooks.log"),
    }
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    return subprocess.run(
        ["bash", str(HOOK_SCRIPT.parent / script)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
        timeout=120,
        check=False,
    )


@pytest.mark.parametrize(
    "script",
    [
        "pre_tool_use_credential_rotation_guard.sh",
        "pre_tool_use_bash_guards.sh",
    ],
)
@pytest.mark.parametrize("command", [KUBECTL_SCRIPT, DOCKER_SHELL])
def test_registered_pod_login_hook_refuses(
    script: str, command: str, tmp_path: Path
) -> None:
    result = _run_pod_read_hook(script, command, tmp_path)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "OMN-18505" in json.loads(result.stdout)["reason"]


def test_registered_pod_login_hook_allows(tmp_path: Path) -> None:
    result = _run_pod_read_hook(
        "pre_tool_use_credential_rotation_guard.sh",
        "kubectl exec x -- ls /app",
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
