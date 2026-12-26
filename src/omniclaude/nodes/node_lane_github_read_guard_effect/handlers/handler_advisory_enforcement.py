# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Which workflow jobs a required check can fail on (OMN-28420).

Two answers for ``scripts/advisory_job_gate.py``, both read from the workflow
text and never from a declaration: :func:`enforced_jobs` inside one workflow
file, and :func:`handle` for a test job in its own workflow, which no ``needs:``
can reach. This module uses only the standard library and PyYAML because the
exported gate installs nothing else. Nothing here reads a file or a network.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

import yaml

from omniclaude.models.model_advisory_enforcement_decision import (
    ModelAdvisoryEnforcementDecision,
)
from omniclaude.models.model_advisory_enforcement_request import (
    ModelAdvisoryEnforcementRequest,
)
from omniclaude.models.model_workflow_job import ModelWorkflowJob
from omniclaude.models.model_workflow_step import ModelWorkflowStep

# The shape of an umbrella: the one required job whose own default-deny sweep
# reads every job's conclusion in its file.
SUMMARY_WORDS = re.compile(r"summary", re.IGNORECASE)


def _get(node: yaml.Node | None, key: str) -> yaml.Node | None:
    """The value node under ``key``, or None."""
    if isinstance(node, yaml.MappingNode):
        for key_node, value_node in node.value:
            if (
                isinstance(key_node, yaml.ScalarNode)
                and key_node.value == key
                and isinstance(value_node, yaml.Node)
            ):
                return value_node
    return None


def _scalar(node: yaml.Node | None) -> str | None:
    return str(node.value) if isinstance(node, yaml.ScalarNode) else None


def may_fail_quietly(node: yaml.Node | None) -> bool:
    """Any `continue-on-error` that is not a literal false, expressions included."""
    setting = _get(node, "continue-on-error")
    return setting is not None and (_scalar(setting) or "").lower() != "false"


def read_step(step: yaml.Node) -> ModelWorkflowStep:
    """One ``steps:`` entry of a composed workflow document."""

    def text(key: str) -> str | None:
        found = _get(step, key)
        return _scalar(found)

    env_node = _get(step, "env")
    env = (
        {_scalar(key) or "": _scalar(value) or "" for key, value in env_node.value}
        if env_node is not None and isinstance(env_node, yaml.MappingNode)
        else {}
    )
    return ModelWorkflowStep(
        step_id=text("id"),
        condition=text("if"),
        run=text("run") or "",
        env=env,
        may_fail_quietly=may_fail_quietly(step),
    )


def enforced(contexts: list[str], candidates: tuple[str, ...]) -> bool:
    for candidate in candidates:
        if candidate.endswith(" / "):
            if any(context.startswith(candidate) for context in contexts):
                return True
        elif candidate in contexts:
            return True
    return False


def enforced_jobs(jobs: Sequence[ModelWorkflowJob], contexts: list[str]) -> set[str]:
    """Job ids in ONE workflow that a required context can fail on.

    Directly, by being a required context themselves -- and TRANSITIVELY, by
    being `needs:` of one that is. This half is not a nicety: the whole
    CI-summary pattern is one required umbrella job that `needs:` every other
    job in the file, and without the closure every job under an umbrella reads
    as unenforced. That mis-reading is not conservative, it is the opposite:
    it would have put roughly four hundred correctly-enforced jobs into the
    grandfather list, and a baseline that large is where a real finding hides.
    """
    by_id = {job.job_id: job for job in jobs}
    direct = {job.job_id for job in jobs if enforced(contexts, job.contexts)}
    if not direct:
        return set()

    # A NEEDS-LESS SUMMARY OWNS ITS FILE; nothing else does. omnibase_infra's
    # `CI Summary` carries NO `needs:` ON PURPOSE (ci.yml, the OMN-14127
    # comment): a needs-gated summary gets no check-run until its needs
    # terminalize, so under fleet saturation the required context was ABSENT
    # forever and the PR wedged BLOCKED. It polls the run's job conclusions
    # instead, default-deny, so a graph closure sees no edge there and would
    # report every job in that file unenforced -- 111 of them.
    #
    # That concession is scoped to a summary-shaped job. Granting it to ANY
    # required job (OMN-18796, P2) marked a whole file enforced when one job
    # matched, and 56 of 90 files share a boilerplate eligibility job that is
    # a required context: every other job beside it went unseen.
    if any(
        not by_id[job_id].needs
        and any(
            SUMMARY_WORDS.search(item) for item in (job_id, by_id[job_id].name or "")
        )
        for job_id in direct
    ):
        return {job.job_id for job in jobs}

    covered: set[str] = set()
    pending = list(direct)
    while pending:
        job_id = pending.pop()
        if job_id in covered or job_id not in by_id:
            continue
        covered.add(job_id)
        pending.extend(by_id[job_id].needs)
    return covered


def merge_gating_jobs(
    jobs: Sequence[ModelWorkflowJob], contexts: list[str]
) -> dict[str, str]:
    """Job ids in ONE workflow a required job reaches through `needs:`.

    Maps each reached job id to the required job that reaches it. Unlike
    `enforced_jobs` this is the edge-by-edge closure, not the per-file
    concession: it answers whether a failing job CAN block a merge, which is
    exactly the question an automation declaration has to answer no to.
    """
    by_id = {job.job_id: job for job in jobs}
    reached: dict[str, str] = {}
    for root in jobs:
        if not enforced(contexts, root.contexts):
            continue
        frontier = list(root.needs)
        while frontier:
            job_id = frontier.pop()
            if job_id in reached or job_id == root.job_id:
                continue
            reached[job_id] = root.job_id
            needed = by_id.get(job_id)
            if needed is not None:
                frontier.extend(needed.needs)
    return reached


def _code_lines(script: str) -> list[str]:
    """The lines a shell step executes: comments and here-document bodies are
    dropped, and a line continued with a backslash is joined to the next."""
    kept: list[str] = []
    terminator: str | None = None
    for line in script.replace("\\\n", " ").splitlines():
        if terminator is not None:
            if line.strip() == terminator:
                terminator = None
            continue
        if line.lstrip().startswith("#"):
            continue
        kept.append(line)
        opened = re.search(r"(?<!<)<<-?\s*['\"]?([A-Za-z_]\w*)", line)
        if opened:
            terminator = opened.group(1)
    return kept


def _outside_run_finder(
    steps: tuple[ModelWorkflowStep, ...], workflow: str
) -> int | None:
    """The step that looks up the run of `workflow` for the exact head commit."""
    for index, step in enumerate(steps):
        code = "\n".join(_code_lines(step.run))
        named = set(re.findall(r"workflows/([\w.-]+)/runs", code))
        if (
            step.step_id
            and step.condition is None
            and not step.may_fail_quietly
            and named == {workflow}
            and re.search(r"head_sha=\$\{?HEAD_SHA\b", code)
            and "github.event.pull_request.head.sha" in step.env.get("HEAD_SHA", "")
        ):
            return index
    return None


def _fails_unless_success(step: ModelWorkflowStep, finder_id: str) -> bool:
    """True when the step reads the found run's conclusion and exits non-zero
    unless it is `success`, with nothing above that line able to end it early.

    Only unindented lines count, so a test inside an `if` or a function is not
    accepted. An unrecognised spelling reads as not failing: the job is then
    reported, which is the safe direction.
    """
    run_variables = {
        name
        for name, value in step.env.items()
        if re.fullmatch(
            r"\$\{\{\s*steps\." + re.escape(finder_id) + r"\.outputs\.\w+\s*\}\}",
            value.strip(),
        )
    }
    conclusions: set[str] = set()
    for line in _code_lines(step.run):
        if re.search(r"\bexit\s+(0\b|\$)|\bexit\s*($|[;}])|\btrap\b|\bexec\b", line):
            return False
        checked = re.match(
            r"""\[\[?\s+"?\$\{?(\w+)\}?"?\s+==?\s+["']?success["']?\s+\]\]?\s*"""
            r"""\|\|\s*(\{.*;\s*)?exit\s+[1-9]""",
            line,
        )
        if checked and checked.group(1) in conclusions:
            return True
        assigned = re.match(r"(\w+)=(.*)", line)
        if assigned is None:
            continue
        name, value = assigned.groups()
        run_variables.discard(name)
        conclusions.discard(name)
        read = re.search(r"/runs/\$\{?(\w+)\}?(/jobs)?[\s\"'?]", value)
        if (
            read
            and read.group(1) in run_variables
            and re.match(r"\"?\$\(gh api ", value)
            and re.search(r"\.conclusion\b", value)
            and "success" not in value
        ):
            conclusions.add(name)
    return False


def _test_commands(job: ModelWorkflowJob, shape: re.Pattern[str]) -> set[str]:
    return {
        " ".join(step.run.split())
        for step in job.steps
        if shape.search("\n".join(_code_lines(step.run)))
    }


def handle(
    request: ModelAdvisoryEnforcementRequest,
) -> ModelAdvisoryEnforcementDecision:
    """Name the enforced job that fails on `request.outside`'s result, if any.

    `outside` is a job in its own workflow, which no required context names and
    no `needs:` can reach. It is enforced all the same when a job that IS
    enforced does every one of these, each read from the workflow text:

      1. finds the run of `outside`'s workflow for the exact head commit, so an
         older green run never counts;
      2. reads that run's conclusion and exits non-zero unless it is `success`,
         in a step whose failure is not swallowed;
      3. when that step is conditional on what the first one found, runs the
         very same test command itself in the opposite case, so a run that is
         missing, late or cancelled never stands in for a pass.

    `outside` must be the only job in its workflow: the conclusion read is then
    its own, and no sibling job passes on its credit.
    """
    outside = request.outside
    commands = _test_commands(outside, re.compile(request.test_commands, re.IGNORECASE))
    if request.siblings or outside.may_fail_quietly or not commands:
        return ModelAdvisoryEnforcementDecision(enforced_by=None)
    if any(step.may_fail_quietly for step in outside.steps):
        return ModelAdvisoryEnforcementDecision(enforced_by=None)
    for reader in request.readers:
        if reader.path == outside.path or reader.may_fail_quietly:
            continue
        found = _outside_run_finder(reader.steps, Path(outside.path).name)
        if found is None:
            continue
        finder_id = reader.steps[found].step_id or ""
        for step in reader.steps[found + 1 :]:
            if step.may_fail_quietly or not _fails_unless_success(step, finder_id):
                continue
            if step.condition is None:
                return ModelAdvisoryEnforcementDecision(enforced_by=reader.key)
            chosen = re.fullmatch(
                r"steps\." + re.escape(finder_id) + r"\.outputs\.(\w+) == ('\w+')",
                step.condition.strip(),
            )
            if chosen is None:
                continue
            opposite = (
                f"steps.{finder_id}.outputs.{chosen.group(1)} != {chosen.group(2)}"
            )
            own = {
                " ".join(other.run.split())
                for other in reader.steps[found + 1 :]
                if not other.may_fail_quietly
                and (other.condition or "").strip() == opposite
            }
            if commands <= own:
                return ModelAdvisoryEnforcementDecision(enforced_by=reader.key)
    return ModelAdvisoryEnforcementDecision(enforced_by=None)
