# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""What Git admission asks about a fetch-family call."""

from pathlib import Path
from typing import Protocol

from omniclaude.nodes.node_git_effect.models.model_git_history_cut_request import (
    ModelGitHistoryCutRequest,
)


class ProtocolGitRemoteConfig(Protocol):
    where: Path

    def remotes(self) -> list[str]: ...

    def url(self, name: str) -> str | None: ...

    def group(self, name: str) -> list[str] | None: ...

    def default_remote(self) -> str: ...


class ProtocolGitFetchFamily(Protocol):
    def handle(self, request: ModelGitHistoryCutRequest) -> str: ...

    def read_remote_config(self, directory: Path) -> ProtocolGitRemoteConfig | None: ...

    def remote_host(self, url: str) -> str | None: ...

    def names_a_location(self, word: str) -> bool: ...

    def fetch_operands(
        self, subcommand: str, args: list[str]
    ) -> tuple[list[str], bool]: ...

    def refusal_text(
        self,
        ticket: str,
        clone_sync_engine: str,
        gate_bit_name: str,
        verb: str,
        repo: str,
        detail: str,
        branch: str | None,
    ) -> str: ...

    def branch_hint(
        self, subcommand: str, args: list[str], named: int
    ) -> str | None: ...

    def github_slug(self, url: str) -> str: ...
