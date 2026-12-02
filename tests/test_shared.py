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

"""Tests for shared workflow helpers."""

from __future__ import annotations

import pytest
from orchestrator.core.forms import SubmitFormPage
from pydantic_forms.exceptions import FormValidationError

from services.aggregator_proxy import AggregatorProxyError
from services.dds_proxy import DdsProxyError
from workflows.shared import fetch_for_form, raise_form_validation_error, summary_form


def test_fetch_for_form_passes_through_result() -> None:
    assert fetch_for_form(lambda: [1, 2]) == [1, 2]


@pytest.mark.parametrize("error", [DdsProxyError("dds-proxy unavailable"), AggregatorProxyError("aggregator down")])
def test_fetch_for_form_converts_proxy_errors_to_form_validation_error(error: Exception) -> None:
    def boom() -> list[str]:
        raise error

    with pytest.raises(FormValidationError, match=str(error)):
        fetch_for_form(boom)


def test_summary_form_is_a_submit_page() -> None:
    (form,) = summary_form("Topology", {"labels": ["topology_id"], "columns": [["t1"]]})
    assert issubclass(form, SubmitFormPage)


def test_raise_form_validation_error_raises_with_message() -> None:
    with pytest.raises(FormValidationError, match="something is wrong"):
        raise_form_validation_error("something is wrong")
