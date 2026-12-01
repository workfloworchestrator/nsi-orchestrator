# Copyright 2026 SURF.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for schedules.py."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from orchestrator.core.schedules import service as core
from orchestrator.core.schemas.schedules import build_trigger
from orchestrator.core.workflows import ALL_WORKFLOWS

import workflows  # noqa: F401  registers the LazyWorkflowInstance entries
from schedules import NSI_SCHEDULES, load_project_schedules

SCHEDULE_IDS = [schedule["name"] for schedule in NSI_SCHEDULES]


@pytest.mark.parametrize("schedule", NSI_SCHEDULES, ids=SCHEDULE_IDS)
def test_workflow_name_is_registered(schedule: dict) -> None:
    """A name with no LazyWorkflowInstance can never be scheduled."""
    assert schedule["workflow_name"] in ALL_WORKFLOWS


@pytest.mark.parametrize("schedule", NSI_SCHEDULES, ids=SCHEDULE_IDS)
def test_trigger_builds(schedule: dict) -> None:
    """Bad trigger kwargs are only rejected when the job is created."""
    assert build_trigger(schedule["trigger"], schedule["trigger_kwargs"]) is not None


_CRON_SCHEDULES = [s for s in NSI_SCHEDULES if s["trigger"] == "cron"]


@pytest.mark.parametrize("schedule", _CRON_SCHEDULES, ids=[s["name"] for s in _CRON_SCHEDULES])
def test_avoids_the_hour_and_half_hour_marks(schedule: dict) -> None:
    """Everyone's cron fires on :00 and :30; staggering off them spreads load on shared upstreams."""
    assert schedule["trigger_kwargs"].get("minute") not in (0, 30), "pick an off-minute"


@pytest.fixture
def registered(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The workflow names core's lookup finds. The database is replaced, so these tests need no Postgres."""
    names = {schedule["workflow_name"] for schedule in NSI_SCHEDULES}
    monkeypatch.setattr(
        core, "get_workflow_by_name", lambda name: SimpleNamespace(workflow_id=uuid4()) if name in names else None
    )
    return names


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Core's queueing function, replaced so that nothing reaches Redis."""
    mock = Mock()
    monkeypatch.setattr(core, "add_unique_scheduled_task_to_queue", mock)
    return mock


@pytest.mark.parametrize("recreate", [False, True])
@pytest.mark.usefixtures("registered")
def test_load_project_schedules_queues_every_schedule(queue: Mock, recreate: bool) -> None:
    """Runs core's real load_schedules, which also rejects two schedules for one workflow."""
    load_project_schedules(recreate=recreate)

    payloads = [call.args[0] for call in queue.call_args_list]
    assert [payload.workflow_name for payload in payloads] == [s["workflow_name"] for s in NSI_SCHEDULES]
    assert all(call.kwargs == {"recreate": recreate} for call in queue.call_args_list)


@pytest.mark.parametrize("unknown", NSI_SCHEDULES, ids=SCHEDULE_IDS)
def test_load_project_schedules_fails_on_an_unknown_workflow(registered: set[str], queue: Mock, unknown: dict) -> None:
    """An unmigrated workflow fails the command and is named; core has queued the known ones by then."""
    registered.discard(unknown["workflow_name"])

    with pytest.raises(RuntimeError, match=unknown["workflow_name"]):
        load_project_schedules(recreate=False)

    assert queue.call_count == len(NSI_SCHEDULES) - 1
