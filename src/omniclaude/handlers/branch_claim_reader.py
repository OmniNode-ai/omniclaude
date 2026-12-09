# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The branch claim check over the work-ledger reader node's rows (OMN-26527).

``scripts/branch_claim.py`` is a baselined script that may only shrink, so the reader path of the
pre-push hook lives here: :func:`check` loads the script's resolution by path, reads the claim rows
from the work-ledger reader node (reader name ``branch-claim``, the last 72 hours) and returns the
verdict lines ``branch_claim.py check`` would print. It opens no ledger file. A reader that does not
answer gives exit 2 and ``THE CHECK DID NOT RUN``: no rows reads exactly like every branch being
unclaimed, which is a clean bill of health.

The hook loads this file by path with the standard library only and prints what :func:`check` returns.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace

HERE = Path(__file__).resolve().parent
CLAIM_READER = "branch-claim"
CLAIM_READ_HOURS = 72
DEFAULT_STORE_NAME = "work ledger (reader branch-claim)"
DID_NOT_RUN = "THE CHECK DID NOT RUN."
REFUSE_OUTCOMES = frozenset({"held-elsewhere", "fence-behind"})


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"{path} is not importable as a Python module")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    return module


def check(
    branch: str,
    *,
    repo: str = ".",
    rev_range: str = "",
    not_on_remote: str = "",
    messages_from: str = "",
    reader_python: str = "",
    store_name: str = DEFAULT_STORE_NAME,
) -> tuple[int, list[str], list[str]]:
    """Resolve ``branch`` against the reader's claim rows: ``(exit code, stdout lines, stderr lines)``.

    Exit 0 is clean (or a finding that is reported and not refused), 1 a refusal, 2 a check that did
    not run.
    """
    script = HERE.parents[2] / "scripts" / "branch_claim.py"
    sys.path.insert(0, str(script.parent))
    try:
        bc = _load("onex_branch_claim", script)
        rows_client = _load("onex_work_ledger_rows", HERE / "work_ledger_rows.py")
    except (ImportError, OSError) as exc:
        return 2, [], [f"branch-claim: {exc}\n{DID_NOT_RUN}"]
    finally:
        sys.path.remove(str(script.parent))
    try:
        claim_index = bc.load_claim_index()
    except bc.ResolutionUnavailable as exc:
        return 2, [], [f"branch-claim: {exc}"]
    try:
        commits = bc._commits_from_args(
            SimpleNamespace(
                messages_from=messages_from,
                rev_range=rev_range,
                not_on_remote=not_on_remote,
                repo=repo,
            )
        )
        now = datetime.now(UTC)
        try:
            rows = rows_client.read_rows(
                CLAIM_READER, CLAIM_READ_HOURS, interpreter=reader_python
            )
        except rows_client.LedgerRowsUnavailable as exc:
            raise bc.ResolutionUnavailable(
                f"the work-ledger reader node did not answer the claim read ({exc}). "
                "The check refuses rather than resolving against an empty store."
            ) from exc
        rows.sort(key=lambda row: row.split(" ", 1)[0])
        index = claim_index.build_index_from_sources(
            [claim_index.Source(store_name, "\n".join(rows) + "\n")], now=now
        )
        verdict = bc.resolve_with_index(
            claim_index,
            index,
            branch=branch,
            commits=commits,
            ledger_name=store_name,
            now=now,
        )
    except (bc.ResolutionUnavailable, claim_index.ClaimStoreIncomplete) as exc:
        return 2, [], [f"branch-claim: {exc}\n{DID_NOT_RUN}"]
    out = [
        f"branch-claim: {verdict.outcome} branch={branch} ticket={verdict.ticket or '-'} "
        f"lanes={','.join(verdict.lanes) or '-'} holder={verdict.holder or '-'}"
    ]
    if verdict.clean:
        return 0, out, []
    return (1 if verdict.outcome in REFUSE_OUTCOMES else 0), out, list(verdict.findings)
