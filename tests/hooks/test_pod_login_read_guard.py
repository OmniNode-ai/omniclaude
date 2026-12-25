# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""A lane command that reads a pod's login or environment is refused (OMN-28346).

The first two cases are the recorded shapes: a heredoc script run inside a pod
with ``kubectl exec``, and a shell run inside a container with ``docker exec``.
No case holds a credential value.
"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HOOKS = REPO_ROOT / "plugins" / "onex" / "hooks"
sys.path.insert(0, str(HOOKS / "lib"))

guard = importlib.import_module("credential_rotation_guard")
check_bash_command = guard.check_bash_command
load_policy = guard.load_policy
render_block_reason = guard.render_block_reason

pytestmark = pytest.mark.unit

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

REFUSED = {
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

ALLOWED = {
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


@pytest.mark.parametrize("command", REFUSED.values(), ids=REFUSED.keys())
def test_in_pod_login_read_is_refused(command: str, tmp_path: Path) -> None:
    policy = load_policy()
    findings = check_bash_command(command, policy, tmp_path)
    assert [f.code for f in findings] == ["pod_login_read"], findings
    reason = render_block_reason(findings, policy)
    assert "OMN-18505" in reason
    assert "credential rotation" not in reason


@pytest.mark.parametrize("command", ALLOWED.values(), ids=ALLOWED.keys())
def test_exec_reading_no_environment_is_allowed(command: str, tmp_path: Path) -> None:
    assert check_bash_command(command, load_policy(), tmp_path) == []


def _run(script: str, command: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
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
        ["bash", str(HOOKS / "scripts" / script)],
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
def test_registered_hook_refused(script: str, command: str, tmp_path: Path) -> None:
    result = _run(script, command, tmp_path)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "OMN-18505" in json.loads(result.stdout)["reason"]


def test_registered_hook_allowed(tmp_path: Path) -> None:
    result = _run(
        "pre_tool_use_credential_rotation_guard.sh",
        "kubectl exec x -- ls /app",
        tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
