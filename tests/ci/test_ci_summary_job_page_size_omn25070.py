# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""CI Summary reads its run's job list 20 jobs per page (OMN-25070).

On 2026-12-03 GitHub answered HTTP 502 for more than an hour to
``actions/runs/<id>/jobs?filter=all&per_page=100`` on omniclaude#3350's run
47033420720 (99 jobs, three attempts), and to the same request on other
omniclaude CI runs, while ``per_page=20`` returned every page. CI Summary only
asked for 100 per page, so it retried until its deadline and held a pull request
whose other required checks had all passed.

Failure mode caught: the job-list fetch asks for more than 20 jobs per page, or
stops reading every attempt's jobs (``filter=all``), or stops paginating; or the
check-runs or workflow-runs fetch of the same step asks for more than 20 per
page or stops paginating.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

CI_YML = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
JOBS_FETCH = re.compile(r"actions/runs/\$\{RUN_ID\}/jobs\?([^\"'\s]+)")
OTHER_FETCHES = (
    re.compile(r"commits/\$\{HEAD_SHA\}/check-runs\?([^\"'\s]+)"),
    re.compile(r"actions/runs\?(head_sha=[^\"'\s]+)"),
)
MAX_JOBS_PER_PAGE = 20


def _poll_step_script(ci_yml: Path) -> str:
    workflow = yaml.safe_load(ci_yml.read_text())
    steps = workflow["jobs"]["ci-summary"]["steps"]
    scripts = [s["run"] for s in steps if "jobs?" in s.get("run", "")]
    assert len(scripts) == 1, len(scripts)
    return scripts[0]


def check_job_list_fetch(script: str) -> None:
    """Raise AssertionError unless every job-list fetch pages by 20 or fewer."""
    fetches = list(JOBS_FETCH.finditer(script))
    assert fetches, "no job-list fetch found in the CI Summary poll step"
    for fetch in fetches:
        query = dict(part.split("=", 1) for part in fetch.group(1).split("&"))
        assert query.get("filter") == "all", query
        assert int(query["per_page"]) <= MAX_JOBS_PER_PAGE, query
        before = script[: fetch.start()].rsplit("gh api", 1)[-1]
        assert "--paginate" in before, before


def check_other_fetches(script: str) -> None:
    """Raise AssertionError unless the check-runs and workflow-runs fetches page by 20 or fewer."""
    for pattern in OTHER_FETCHES:
        fetches = list(pattern.finditer(script))
        assert len(fetches) == 1, (pattern.pattern, len(fetches))
        fetch = fetches[0]
        query = dict(part.split("=", 1) for part in fetch.group(1).split("&"))
        assert int(query["per_page"]) <= MAX_JOBS_PER_PAGE, query
        before = script[: fetch.start()].rsplit("gh api", 1)[-1]
        assert "--paginate" in before, before


@pytest.mark.unit
def test_ci_summary_reads_check_runs_and_workflow_runs_twenty_per_page() -> None:
    check_other_fetches(_poll_step_script(CI_YML))


@pytest.mark.unit
def test_a_hundred_per_page_check_runs_fetch_is_caught() -> None:
    # Negative control: the page size both fetches used before this change.
    script = _poll_step_script(CI_YML).replace(
        "check-runs?per_page=20", "check-runs?per_page=100"
    )
    with pytest.raises(AssertionError):
        check_other_fetches(script)


@pytest.mark.unit
def test_ci_summary_reads_the_job_list_twenty_per_page() -> None:
    check_job_list_fetch(_poll_step_script(CI_YML))


@pytest.mark.unit
def test_a_hundred_per_page_is_caught() -> None:
    # Negative control: the request GitHub failed with HTTP 502 on 2026-12-03.
    script = _poll_step_script(CI_YML).replace(
        f"per_page={MAX_JOBS_PER_PAGE}", "per_page=100"
    )
    with pytest.raises(AssertionError):
        check_job_list_fetch(script)
