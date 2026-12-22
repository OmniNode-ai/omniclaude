# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Process entry for the drainer unit render (OMN-23976).

``install-hook-emit-drainer.sh`` runs this with ``python -m`` and installs what
it prints.
"""

from __future__ import annotations

import argparse
import sys

from omniclaude.nodes.node_hook_refusal_record_effect.container import container_hook
from omniclaude.nodes.node_hook_refusal_record_effect.models import (
    ModelDrainerUnitRenderRequest,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    for name in ("template_path", "workspace", "interpreter", "state_dir"):
        parser.add_argument(name)
    parser.add_argument("--revision", default="")
    parser.add_argument("--preserve-backlog", default="0", choices=("0", "1"))
    parser.add_argument("--mode", default="")
    args = parser.parse_args(argv)
    try:
        result = container_hook.build_drainer_unit_render().handle(
            ModelDrainerUnitRenderRequest(
                template_path=args.template_path,
                workspace=args.workspace,
                interpreter=args.interpreter,
                state_dir=args.state_dir,
                preserve_backlog=args.preserve_backlog == "1",
                revision=args.revision,
                materialize=args.mode != "--dry-run",
            )
        )
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 1
    sys.stdout.write(result.unit_text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
