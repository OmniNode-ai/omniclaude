# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""Shared fixtures for the script suites.

WHY A LANE-IDENTITY WORKSPACE IS A SHARED FIXTURE (OMN-18800). The arming verbs
refuse to write a hook naming any `lane_identity.py` but the registry's
canonical one, `<OMNI_HOME>/omniclaude/scripts/lane_identity.py`. That refusal
is the fix for an arming run from a per-ticket worktree copy that left all 27
canonical clones naming a path the worktree prune deletes.

It follows that a test which arms anything has to say WHICH registry it is
arming, and the only way to say so is `OMNI_HOME`. Deliberately no override
variable exists for the module path: one would be the same hole under a new
name, since a lane invoking the verb from the wrong copy is exactly who would
reach for it. So the seam is this fixture, and it is a statement about the
workspace rather than an exemption from the check.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from scripts import lane_identity as li


def link_canonical_module(root: Path) -> Path:
    """Make `root` a registry whose canonical lane-identity module is this one.

    A SYMLINK to the module under test, so the fixture registry and the source
    tree are one file with two spellings. That is what the suites need: the
    installed hook is baked with the registry's spelling, which is the path the
    workspace reconciler and the drift finding both name, while the behaviour
    under test is the checkout's own code and not a stale copy of it.
    """
    canonical = li.canonical_module_path(root)
    canonical.parent.mkdir(parents=True, exist_ok=True)
    if not canonical.exists():
        canonical.symlink_to(Path(li.__file__).resolve())
    return canonical


@pytest.fixture
def lane_registry_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway registry root, with `OMNI_HOME` pointed at it.

    `monkeypatch` rather than a plain `os.environ` write so the ambient
    workspace is restored afterwards: a leaked `OMNI_HOME` would aim a later
    test's arming at the operator's real registry, which is the one directory
    a test must never write a hook into.
    """
    root = tmp_path / "registry"
    root.mkdir(parents=True, exist_ok=True)
    link_canonical_module(root)
    monkeypatch.setenv(li.WORKSPACE_ENV, str(root))
    assert os.environ[li.WORKSPACE_ENV] == str(root)
    return root


# The gh shim's lane read guard (OMN-20911) walks the caller's ancestors with
# `ps -o ppid= -o comm=`, and a suite run from a Claude Code session has Claude
# Code among its real ancestors while the same suite in CI does not. A suite
# that means "not a lane" or "a lane by ancestry" says so by putting this fake
# ps ahead of the real one: it answers that ancestry query with one parent and
# init, and hands every other ps query to the real ps unchanged.
def install_ancestry_ps(bin_dir: Path, ancestor_comm: str = "/usr/sbin/cron") -> Path:
    ps = bin_dir / "ps"
    ps.write_text(
        "#!/bin/bash\n"
        'case " $* " in\n'
        f"  *\" comm= \"*) printf '1 %s\\n' {_sh_quote(ancestor_comm)}; exit 0 ;;\n"
        "esac\n"
        'for _p in /bin/ps /usr/bin/ps; do [ -x "$_p" ] && exec "$_p" "$@"; done\n'
        "exit 1\n"
    )
    ps.chmod(0o755)
    return ps


def _sh_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


_FAKE_READER = r"""import re, sys
from datetime import datetime, timedelta, timezone

ledger = __LEDGER__
args = sys.argv[1:]
query = args[args.index("--query") + 1]
text = open(ledger, encoding="utf-8").read()
if query == "rows":
    sys.stdout.write(text)
    sys.exit(0)
assert query == "open-claims", query
now = datetime.now(timezone.utc)
since = now - timedelta(hours=int(args[args.index("--window-hours") + 1]))
claims = []
for line in text.splitlines():
    stamp = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) \| (CLAIM|TERMINAL) \|", line)
    lane = re.search(r"\blane=([^\s|]+)", line)
    if not stamp or not lane:
        continue
    if stamp.group(2) == "CLAIM":
        ticket = re.search(r"\bticket=([^\s|]+)", line)
        claims.append([lane.group(1), stamp.group(1), ticket.group(1) if ticket else "none"])
        continue
    cited = re.search(r"closes-CLAIM=(\S+)", line)
    claims = [
        c for c in claims
        if c[0] != lane.group(1) or (cited and c[1] != cited.group(1).rstrip("|"))
    ]
shown = [
    c for c in claims
    if datetime.strptime(c[1], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) >= since
]
print(f"open-claims since={since:%Y-%m-%dT%H:%M:%SZ} claims={len(claims)} open={len(shown)} ledger-newest=none now={now:%Y-%m-%dT%H:%M:%SZ}")
for lane, stamp, ticket in shown:
    print(f"OPEN-CLAIM lane={lane} claim={stamp} db:1 ticket={ticket} pr=none plan=none newest-row={stamp} kind=CLAIM age=1h rows=1 host=none run=none leases=none liveness=unknown")
"""


def fake_ledger_reader(ledger: Path) -> str:
    """An executable standing in for the work-ledger reader node's interpreter (OMN-26330).

    The worktree pruner runs ``<interpreter> -m <reader module> --reader <name> --query <rows or
    open-claims> ...``. This fake reads the ledger file as it stands when it is called, so a test
    that edits the file between two reads sees the change: a ``rows`` query prints its rows, and an
    ``open-claims`` query prints the claims no later TERMINAL of the lane closed, inside the
    ``--window-hours`` window, in the query node's ``OPEN-CLAIM`` shape (OMN-20544). It is a stand-in
    for the node, never a ledger path handed to the code under test.
    """
    script = ledger.with_name(f"{ledger.name}.reader")
    body = _FAKE_READER.replace("__LEDGER__", repr(str(ledger)))
    script.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    script.chmod(0o755)
    return str(script)
