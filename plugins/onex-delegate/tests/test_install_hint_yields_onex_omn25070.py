# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The published install command puts ``onex`` on PATH (OMN-25070).

omnibase-core 0.47.85 stopped declaring the ``onex`` launcher; the customer
package omninode-onex declares it. ``uv tool install`` and ``pipx install`` link
only the commands of the package they are told to install, so a command naming
omnibase-core now succeeds and leaves no ``onex``. test_install_works.py installs
into a venv, where every dependency's script lands in ``bin``, so it cannot see
which package the tool command links.

Failure modes:
  F1  a manifest, compat file or skill tells a customer to install another
      package as the tool (or to inject into one);
  F2  the published ``uv tool install`` command, run as written, leaves no
      ``onex`` on PATH, or one without the ``delegate`` subcommand.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess  # nosec B404 - fixed argv, never shell=True
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
PROVIDER = "omninode-onex"

_MANIFESTS = (
    ".claude-plugin/marketplace.json",
    "plugins/.claude-plugin/marketplace.json",
    "plugins/onex-delegate/.claude-plugin/plugin.json",
    "plugins/onex/.claude-plugin/plugin.json",
)
_COMPATS = (
    "plugins/onex-delegate/plugin-compat.yaml",
    "plugins/onex/plugin-compat.yaml",
)
_COMMAND = re.compile(
    r"(?:uv tool (?:install|upgrade)|pipx (?:install|inject|upgrade))\b[^`\"\n&|]*"
)
_VALUE_OPTIONS = {"--python", "--with"}


def tool_of(command: str) -> str | None:
    """The package a ``uv tool``/``pipx`` command acts on as the tool itself."""
    argv = shlex.split(command.rstrip(" .:;,)"))
    skip = 3 if argv[0] == "uv" else 2
    rest = iter(argv[skip:])
    for word in rest:
        if word in _VALUE_OPTIONS:
            next(rest, None)
        elif not word.startswith("-"):
            return re.split(r"[<>=!~\[]", word)[0]
    return None


def _blocks(relative: str) -> list[dict]:
    text = (REPO_ROOT / relative).read_text()
    if relative.endswith(".yaml"):
        return [yaml.safe_load(text)["onex_cli"]]
    data = json.loads(text)
    entries = data.get("plugins", [data])
    return [
        e["requires"]["onex_cli"]
        for e in entries
        if "onex_cli" in e.get("requires", {})
    ]


def _skills() -> list[Path]:
    return sorted(REPO_ROOT.glob("plugins/*/skills/*/SKILL.md"))


@pytest.mark.unit
def test_the_reader_tells_the_tool_from_its_additions() -> None:
    """Control: the old command is read as installing omnibase-core."""
    old = "uv tool install --python 3.12 --with 'omnibase-infra>=1' 'omnibase-core>=0.46.8'"
    assert tool_of(old) == "omnibase-core"
    assert tool_of("pipx inject omnibase-core 'omnibase-infra>=1'") == "omnibase-core"
    assert (
        tool_of("uv tool install --python 3.12 --no-build 'omninode-onex>=0.0.1'")
        == PROVIDER
    )


@pytest.mark.unit
@pytest.mark.parametrize("relative", _MANIFESTS + _COMPATS)
def test_manifest_installs_omninode_onex(relative: str) -> None:
    blocks = _blocks(relative)
    assert blocks, f"{relative} declares no onex_cli block"
    for block in blocks:
        provider = block.get("console_script_package", block.get("package"))
        assert provider == PROVIDER, f"{relative}: onex comes from {provider!r}"
        for key in ("install_hint", "install_hint_pipx"):
            if key not in block:
                continue
            commands = _COMMAND.findall(block[key])
            assert commands, f"{relative}: {key} has no install command"
            assert [tool_of(c) for c in commands] == [PROVIDER] * len(commands), (
                f"{relative}: {key} does not install {PROVIDER}: {block[key]!r}"
            )


@pytest.mark.unit
def test_no_skill_tells_a_customer_to_install_another_tool() -> None:
    wrong: list[str] = []
    seen = 0
    for path in _skills():
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            for command in _COMMAND.findall(line):
                tool = tool_of(command)
                if tool is None or not tool.startswith(("omni", "onex")):
                    continue
                seen += 1
                if tool != PROVIDER:
                    wrong.append(f"{path.relative_to(REPO_ROOT)}:{number}: {command}")
    assert seen, "no skill install command was found; the scan went blind"
    assert not wrong, "\n".join(wrong)


@pytest.mark.integration
@pytest.mark.parametrize("relative", _COMPATS)
def test_published_hint_puts_onex_on_path(relative: str, tmp_path: Path) -> None:
    """Run the command as published, against the real index."""
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not on PATH")
    argv = shlex.split(_blocks(relative)[0]["install_hint"])
    assert argv[:3] == ["uv", "tool", "install"], argv
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = home / "bin"
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update(
        HOME=str(home),
        UV_TOOL_DIR=str(home / "tools"),
        UV_TOOL_BIN_DIR=str(bin_dir),
        UV_CACHE_DIR=env.get("UV_CACHE_DIR", str(Path.home() / ".cache" / "uv")),
    )
    done = subprocess.run(  # nosec B603
        [uv, *argv[1:], "--refresh"],
        cwd=home,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    assert done.returncode == 0, done.stderr
    onex = bin_dir / "onex"
    assert onex.exists(), (
        f"{' '.join(argv)} left no onex on PATH:\n{done.stderr[-600:]}"
    )
    run = subprocess.run(  # nosec B603
        [str(onex), "delegate", "--help"],
        cwd=home,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "--json" in run.stdout
