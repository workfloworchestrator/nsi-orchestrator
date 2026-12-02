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

"""End-to-end tests for the multi domain point-to-point (callback-driven) workflows."""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest
from orchestrator.core.forms import SubmitFormPage
from orchestrator.core.types import SubscriptionLifecycle
from pydantic_forms.exceptions import FormValidationError

from products.product_types.mdp2p import MultiDomainPoint2Point
from services import aggregator_proxy
from services.aggregator_proxy import AggregatorReservation
from settings import settings
from tests import held_reservation
from tests.workflows import (
    assert_awaiting_callback,
    assert_complete,
    assert_failed,
    assert_waiting,
    extract_state,
    product_id,
    resume_callback,
    resume_waiting,
    run_workflow,
)
from tests.workflows.conftest import MDP2P_CREATE_FORM as _CREATE_FORM
from tests.workflows.conftest import PATH_STPS
from workflows.mdp2p.shared import forms


def test_create_mdp2p(stp_subscriptions: dict[str, str], sdp_subscription: str, aggregator: None) -> None:
    result, process, step_log = run_workflow(
        "create_mdp2p", [{"product": product_id("MultiDomainPoint2Point")}, _CREATE_FORM, {}]
    )
    assert_awaiting_callback(result)

    result, _ = resume_callback(process, step_log, {"status": "RESERVED", "connectionId": "conn-1"})

    assert_complete(result)
    subscription = MultiDomainPoint2Point.from_subscription(extract_state(result)["subscription_id"])
    assert subscription.status == SubscriptionLifecycle.ACTIVE
    assert subscription.vc.state == "RESERVED"
    assert subscription.vc.connection_id == "conn-1"
    assert {sap.stp.stp_id for sap in subscription.vc.saps} == {"urn:stp1", "urn:stp2"}


@pytest.mark.parametrize(
    ("vlan_page", "stored_vlans", "expected_ero"),
    [
        pytest.param({}, [None, None], [PATH_STPS["a_to_b"], PATH_STPS["b_to_c"]], id="pce-chooses"),
        pytest.param(
            {"sdp_vlan_1": 1500},
            [1500, None],
            [f"{PATH_STPS['a_to_b']}?vlan=1500", PATH_STPS["b_to_c"]],
            id="first-sdp-pinned",
        ),
    ],
)
def test_create_mdp2p_stores_and_sends_the_ero_in_path_order(
    path_subscriptions: dict[str, str],
    aggregator: None,
    monkeypatch: pytest.MonkeyPatch,
    vlan_page: dict[str, int],
    stored_vlans: list[int | None],
    expected_ero: list[str],
) -> None:
    """The user's SDP order and VLANs must survive the DB round trip and reach the aggregator as an ERO."""
    captured: dict = {}

    def fake_reserve(**kwargs: object) -> str:
        captured.update(kwargs)
        return "conn-1"

    monkeypatch.setattr(aggregator_proxy, "reserve", fake_reserve)

    form = _path_form(path_subscriptions["A <-> B"], path_subscriptions["B <-> C"])
    result, process, step_log = run_workflow(
        "create_mdp2p", [{"product": product_id("MultiDomainPoint2Point")}, form, vlan_page, {}]
    )
    assert_awaiting_callback(result)
    result, _ = resume_callback(process, step_log, {"status": "RESERVED", "connectionId": "conn-1"})
    assert_complete(result)

    subscription = MultiDomainPoint2Point.from_subscription(extract_state(result)["subscription_id"])
    constraints = subscription.vc.sdp_constraints
    assert [constraint.sdp.sdp_name for constraint in constraints] == ["A <-> B", "B <-> C"]
    assert {constraint.constraint_type for constraint in constraints} == {"INCLUDE"}
    assert [constraint.vlan for constraint in constraints] == stored_vlans

    # One STP per SDP, each the end facing the source, in the order the user chose.
    assert captured["ero"] == expected_ero


@pytest.fixture
def failed_mdp2p_subscription(stp_subscriptions: dict[str, str], sdp_subscription: str, aggregator: None) -> str:
    """An MDP2P whose reserve failed: ACTIVE, in-sync, vc.state == FAILED."""
    result, process, step_log = run_workflow(
        "create_mdp2p", [{"product": product_id("MultiDomainPoint2Point")}, _CREATE_FORM, {}]
    )
    assert_awaiting_callback(result)
    result, _ = resume_callback(
        process, step_log, {"status": "FAILED", "connectionId": "conn-1", "lastError": "no path found"}
    )
    assert_complete(result)
    subscription_id = str(extract_state(result)["subscription_id"])
    vc = MultiDomainPoint2Point.from_subscription(subscription_id).vc
    assert vc.state == "FAILED"
    assert vc.last_error == "no path found"
    return subscription_id


def _stub_terminate(
    monkeypatch: pytest.MonkeyPatch, *statuses: str, last_error: str | None = None
) -> list[tuple[object, ...]]:
    """Stub terminate and the status read back after it, one of ``statuses`` per read; return the terminates."""
    served = iter(statuses)
    terminates: list[tuple[object, ...]] = []
    monkeypatch.setattr(aggregator_proxy, "terminate", lambda *args: terminates.append(args))
    monkeypatch.setattr(
        aggregator_proxy,
        "get_reservation",
        lambda cid: AggregatorReservation(
            connection_id=cid, description="d", status=next(served), last_error=last_error
        ),
    )
    return terminates


def test_retry_reservation_terminates_the_old_connection_and_reserves_again(
    failed_mdp2p_subscription: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old id is dropped, and a new reservation made, only once the aggregator reports TERMINATED."""
    terminates = _stub_terminate(monkeypatch, "TERMINATING", "TERMINATED", last_error="no reply")
    reserves: list[object] = []

    def fake_reserve(**kwargs: object) -> str:
        reserves.append(kwargs)
        return "conn-2"

    monkeypatch.setattr(aggregator_proxy, "reserve", fake_reserve)
    before = MultiDomainPoint2Point.from_subscription(failed_mdp2p_subscription).vc

    form = _CREATE_FORM | {"service_speed": 2000}
    result, process, step_log = run_workflow(
        "retry_reservation", [{"subscription_id": failed_mdp2p_subscription}, form, {}]
    )
    assert_awaiting_callback(result)
    result, step_log = resume_callback(process, step_log, {"status": "TERMINATING"})

    # Still terminating: the terminate is sent again, without a callbackURL, and nothing is reserved.
    assert_waiting(result)
    assert extract_state(result)["class"] == "TerminateNotConfirmedError"
    assert "no reply" in str(extract_state(result)["error"])
    assert terminates[0][0] == "conn-1"
    assert terminates[1:] == [("conn-1",)]
    assert reserves == []
    assert MultiDomainPoint2Point.from_subscription(failed_mdp2p_subscription).vc.connection_id == "conn-1"

    result, step_log = resume_waiting(process, step_log)
    assert_awaiting_callback(result)
    result, _ = resume_callback(process, step_log, {"status": "RESERVED", "connectionId": "conn-2"})
    assert_complete(result)

    assert len(reserves) == 1
    after = MultiDomainPoint2Point.from_subscription(failed_mdp2p_subscription).vc
    assert after.state == "RESERVED"
    assert after.connection_id == "conn-2"
    assert after.service_speed == 2000
    assert after.last_error is None
    # A fresh id, or the proxy would dedup on the old one and ignore every correction.
    assert after.global_reservation_id != before.global_reservation_id


def test_retry_reservation_prefills_sdp_vlans_by_sdp(
    path_subscriptions: dict[str, str], aggregator: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A VLAN pinned on create follows its SDP into the retry form, even when the order changes."""
    from workflows.mdp2p import retry_reservation

    sdp_ab, sdp_bc = path_subscriptions["A <-> B"], path_subscriptions["B <-> C"]
    form = _path_form(sdp_ab, sdp_bc)
    result, process, step_log = run_workflow(
        "create_mdp2p", [{"product": product_id("MultiDomainPoint2Point")}, form, {"sdp_vlan_2": 1600}, {}]
    )
    result, _ = resume_callback(process, step_log, {"status": "FAILED", "connectionId": "conn-1"})
    subscription_id = str(extract_state(result)["subscription_id"])

    # The failed connection still holds its VLANs, on the endpoints and on the SDP, until retry
    # terminates it; retry must leave it out so they can be kept.
    failed = _path_reservation("FAILED", "conn-1", [(PATH_STPS["b_to_c"], PATH_STPS["c_to_b"], 1600)])
    monkeypatch.setattr(forms, "list_reservations", lambda **_kwargs: [failed])

    generator = retry_reservation.initial_input_form_generator(subscription_id)
    connection_form = next(generator)
    vlan_form = generator.send(connection_form(**(form | {"include_sdps": [sdp_bc]})))

    # B <-> C is now first, and keeps the VLAN it was pinned to as the second SDP.
    assert vlan_form.model_json_schema()["properties"]["sdp_vlan_1"]["default"] == 1600
    assert vlan_form(sdp_vlan_1=1600) is not None


def test_create_mdp2p_rejects_a_vlan_in_use_on_an_included_sdp(
    path_subscriptions: dict[str, str], aggregator: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A VLAN another of our reservations holds on the SDP is refused before the workflow starts."""
    # Other edge VLANs, so only the SDP clashes.
    held = _path_reservation("RESERVED", "other", [(PATH_STPS["a_to_b"], PATH_STPS["b_to_a"], 1500)], (1100, 1200))
    monkeypatch.setattr(forms, "list_reservations", lambda **_kwargs: [held])
    form = _path_form(path_subscriptions["A <-> B"])

    with pytest.raises(FormValidationError, match="already in use on the SDP"):
        run_workflow(
            "create_mdp2p", [{"product": product_id("MultiDomainPoint2Point")}, form, {"sdp_vlan_1": 1500}, {}]
        )


def _path_form(*include_sdps: str) -> dict[str, object]:
    """The create form between the path's edges, through ``include_sdps`` in that order."""
    return _CREATE_FORM | {
        "source_stp": PATH_STPS["source"],
        "source_vlan": 1001,
        "destination_stp": PATH_STPS["destination"],
        "destination_vlan": 1002,
        "allow_stps_in_sdp": False,
        "include_sdps": list(include_sdps),
    }


def _path_reservation(
    status: str, connection_id: str, sdps: list[tuple[str, str, int]], edge_vlans: tuple[int, int] = (1001, 1002)
) -> AggregatorReservation:
    """A reservation between the path's edges crossing ``sdps``; by default on ``_path_form``'s VLANs."""
    source_vlan, destination_vlan = edge_vlans
    return held_reservation(
        status,
        f"{PATH_STPS['source']}?vlan={source_vlan}",
        f"{PATH_STPS['destination']}?vlan={destination_vlan}",
        connection_id=connection_id,
        sdps=sdps,
    )


@pytest.mark.parametrize("state", ["RESERVED", "ACTIVATED"])
def test_retry_reservation_refuses_a_live_connection(mdp2p_subscription: str, state: str) -> None:
    """Retrying tears the connection down, so it must be unreachable while one is actually held."""
    from workflows.mdp2p import retry_reservation

    subscription = MultiDomainPoint2Point.from_subscription(mdp2p_subscription)
    subscription.vc.state = state
    subscription.save()

    with pytest.raises(FormValidationError, match="holds no reservation"):
        next(retry_reservation.initial_input_form_generator(mdp2p_subscription))


@pytest.mark.parametrize(
    ("module", "state"),
    [
        pytest.param("provision_mdp2p", "RESERVED", id="provision"),
        pytest.param("release_mdp2p", "ACTIVATED", id="release"),
    ],
)
def test_provision_and_release_forms_are_submit_pages(mdp2p_subscription: str, module: str, state: str) -> None:
    subscription = MultiDomainPoint2Point.from_subscription(mdp2p_subscription)
    subscription.vc.state = state
    subscription.save()

    form = next(importlib.import_module(f"workflows.mdp2p.{module}").initial_input_form_generator(mdp2p_subscription))

    assert issubclass(form, SubmitFormPage)


def test_terminate_mdp2p_form_is_a_submit_page(mdp2p_subscription: str) -> None:
    from workflows.mdp2p import terminate_mdp2p

    form = terminate_mdp2p.terminate_initial_input_form_generator(mdp2p_subscription, "")

    assert issubclass(form, SubmitFormPage)


def test_provision_mdp2p(mdp2p_subscription: str) -> None:
    result, process, step_log = run_workflow("provision_mdp2p", [{"subscription_id": mdp2p_subscription}, {}])
    assert_awaiting_callback(result)

    result, _ = resume_callback(process, step_log, {"status": "ACTIVATED"})

    assert_complete(result)
    assert MultiDomainPoint2Point.from_subscription(mdp2p_subscription).vc.state == "ACTIVATED"


@pytest.fixture
def activated_mdp2p_subscription(mdp2p_subscription: str) -> str:
    result, process, step_log = run_workflow("provision_mdp2p", [{"subscription_id": mdp2p_subscription}, {}])
    result, _ = resume_callback(process, step_log, {"status": "ACTIVATED"})
    assert_complete(result)
    return mdp2p_subscription


def test_release_mdp2p(activated_mdp2p_subscription: str) -> None:
    result, process, step_log = run_workflow("release_mdp2p", [{"subscription_id": activated_mdp2p_subscription}, {}])
    assert_awaiting_callback(result)

    result, _ = resume_callback(process, step_log, {"status": "RESERVED"})

    assert_complete(result)
    assert MultiDomainPoint2Point.from_subscription(activated_mdp2p_subscription).vc.state == "RESERVED"


def test_modify_mdp2p(mdp2p_subscription: str) -> None:
    result, _, _ = run_workflow(
        "modify_mdp2p", [{"subscription_id": mdp2p_subscription}, {"circuit_description": "Renamed VC"}, {}]
    )

    assert_complete(result)
    assert MultiDomainPoint2Point.from_subscription(mdp2p_subscription).vc.circuit_description == "Renamed VC"


def test_validate_mdp2p(mdp2p_subscription: str, monkeypatch: pytest.MonkeyPatch) -> None:
    vc = MultiDomainPoint2Point.from_subscription(mdp2p_subscription).vc
    reservation = AggregatorReservation.model_validate(
        {
            "connectionId": "conn-1",
            "description": vc.circuit_description,
            "status": "RESERVED",
            "globalReservationId": vc.global_reservation_id,
            "criteria": {
                "p2ps": {"capacity": 1000, "sourceSTP": "urn:stp1?vlan=1500", "destSTP": "urn:stp2?vlan=2500"}
            },
        }
    )
    monkeypatch.setattr(aggregator_proxy, "get_reservation", lambda _cid, **_kwargs: reservation)

    result, _, _ = run_workflow("validate_mdp2p", [{"subscription_id": mdp2p_subscription}])

    assert_complete(result)


@pytest.mark.parametrize(
    ("path_vlan", "complete"),
    [pytest.param(1500, True, id="path-holds-the-pinned-vlan"), pytest.param(1501, False, id="path-on-another-vlan")],
)
def test_validate_mdp2p_checks_a_pinned_sdp_vlan_against_the_path(
    path_subscriptions: dict[str, str],
    aggregator: None,
    monkeypatch: pytest.MonkeyPatch,
    path_vlan: int,
    complete: bool,
) -> None:
    """The pinned VLAN is stored on the subscription, and the path the aggregator reports must hold it."""
    form = _path_form(path_subscriptions["A <-> B"])
    result, process, step_log = run_workflow(
        "create_mdp2p", [{"product": product_id("MultiDomainPoint2Point")}, form, {"sdp_vlan_1": 1500}, {}]
    )
    result, _ = resume_callback(process, step_log, {"status": "RESERVED", "connectionId": "conn-1"})
    subscription_id = str(extract_state(result)["subscription_id"])
    reservation = _path_reservation("RESERVED", "conn-1", [(PATH_STPS["a_to_b"], PATH_STPS["b_to_a"], path_vlan)])
    reservation.global_reservation_id = MultiDomainPoint2Point.from_subscription(
        subscription_id
    ).vc.global_reservation_id
    monkeypatch.setattr(aggregator_proxy, "get_reservation", lambda _cid, **_kwargs: reservation)

    result, _, _ = run_workflow("validate_mdp2p", [{"subscription_id": subscription_id}])

    if complete:
        assert_complete(result)
    else:
        assert_failed(result)
        assert extract_state(result)["class"] == "InconsistentDataError"
        assert f"{PATH_STPS['a_to_b']}?vlan=1500" in str(extract_state(result)["error"])


def test_terminate_mdp2p(mdp2p_subscription: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The subscription closes once the aggregator itself reports TERMINATED, whatever the callback said."""
    terminates = _stub_terminate(monkeypatch, "TERMINATED")

    result, process, step_log = run_workflow("terminate_mdp2p", [{"subscription_id": mdp2p_subscription}, {}])
    assert_awaiting_callback(result)
    result, _ = resume_callback(process, step_log, {"status": "TERMINATING"})

    assert_complete(result)
    subscription = MultiDomainPoint2Point.from_subscription(mdp2p_subscription)
    assert (subscription.vc.state, subscription.status) == ("TERMINATED", SubscriptionLifecycle.TERMINATED)
    assert len(terminates) == 1  # only the one carrying the callbackURL


def test_terminate_mdp2p_waits_until_a_later_attempt_is_confirmed(
    mdp2p_subscription: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until the aggregator reports TERMINATED the subscription stays; core resumes the waiting process hourly."""
    terminates = _stub_terminate(monkeypatch, "TERMINATING", "TERMINATED")

    result, process, step_log = run_workflow("terminate_mdp2p", [{"subscription_id": mdp2p_subscription}, {}])
    result, step_log = resume_callback(process, step_log, {"status": "TERMINATING"})

    assert_waiting(result)
    assert extract_state(result)["class"] == "TerminateNotConfirmedError"
    subscription = MultiDomainPoint2Point.from_subscription(mdp2p_subscription)
    assert (subscription.vc.state, subscription.status) == ("RESERVED", SubscriptionLifecycle.ACTIVE)
    assert terminates[1:] == [("conn-1",)]  # the resend has no callbackURL

    result, _ = resume_waiting(process, step_log)

    assert_complete(result)
    subscription = MultiDomainPoint2Point.from_subscription(mdp2p_subscription)
    assert (subscription.vc.state, subscription.status) == ("TERMINATED", SubscriptionLifecycle.TERMINATED)


def test_terminate_mdp2p_fails_once_the_deadline_passes_and_a_retry_can_still_close_it(
    mdp2p_subscription: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Waiting is bounded, so a stuck terminate shows as failed; retrying reads the aggregator again."""
    monkeypatch.setattr(settings, "terminate_confirm_timeout", 0)  # the deadline is the callback itself
    terminates = _stub_terminate(monkeypatch, "TERMINATING", "TERMINATED")

    result, process, step_log = run_workflow("terminate_mdp2p", [{"subscription_id": mdp2p_subscription}, {}])
    result, step_log = resume_callback(process, step_log, {"status": "TERMINATING"})

    assert_failed(result)
    assert extract_state(result)["class"] == "TerminateNotConfirmedError"
    assert "gave up waiting" in str(extract_state(result)["error"])
    subscription = MultiDomainPoint2Point.from_subscription(mdp2p_subscription)
    assert (subscription.vc.state, subscription.status) == ("RESERVED", SubscriptionLifecycle.ACTIVE)
    assert terminates[1:] == [("conn-1",)]  # the failed step's own resend, without a callbackURL

    # Not resume_waiting's usual case, but core's recovery of a failed process is the same replay.
    result, _ = resume_waiting(process, step_log)

    assert_complete(result)
    subscription = MultiDomainPoint2Point.from_subscription(mdp2p_subscription)
    assert (subscription.vc.state, subscription.status) == ("TERMINATED", SubscriptionLifecycle.TERMINATED)
    assert len(terminates) == 2  # the failed step sits outside the callback group, which is not replayed


def test_retry_reservation_fails_without_reserving_once_the_deadline_passes(
    failed_mdp2p_subscription: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A terminate that never confirms must neither drop the old connection id nor reserve again."""
    monkeypatch.setattr(settings, "terminate_confirm_timeout", 0)  # the deadline is the callback itself
    _stub_terminate(monkeypatch, "TERMINATING")
    reserves: list[object] = []
    monkeypatch.setattr(aggregator_proxy, "reserve", lambda **kwargs: reserves.append(kwargs))

    result, process, step_log = run_workflow(
        "retry_reservation", [{"subscription_id": failed_mdp2p_subscription}, _CREATE_FORM, {}]
    )
    assert_awaiting_callback(result)
    result, _ = resume_callback(process, step_log, {"status": "TERMINATING"})

    assert_failed(result)
    assert extract_state(result)["class"] == "TerminateNotConfirmedError"
    assert reserves == []
    assert MultiDomainPoint2Point.from_subscription(failed_mdp2p_subscription).vc.connection_id == "conn-1"


def test_terminate_mdp2p_closes_an_already_terminated_connection(
    mdp2p_subscription: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connection terminated outside this orchestrator must not strand its subscription."""
    subscription = MultiDomainPoint2Point.from_subscription(mdp2p_subscription)
    subscription.vc.state = "TERMINATED"
    subscription.save()

    def _fail(*_args: object) -> None:
        raise AssertionError("the aggregator must not be asked to terminate an already-terminated connection")

    monkeypatch.setattr(aggregator_proxy, "terminate", _fail)

    result, _, _ = run_workflow("terminate_mdp2p", [{"subscription_id": mdp2p_subscription}, {}])

    assert_complete(result)
    assert MultiDomainPoint2Point.from_subscription(mdp2p_subscription).status == SubscriptionLifecycle.TERMINATED


def test_reconcile_mdp2p_syncs_state(mdp2p_subscription: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # The aggregator reports the connection drifted to ACTIVATED (a missed provision callback).
    monkeypatch.setattr(
        aggregator_proxy, "get_reservation", lambda _cid: SimpleNamespace(status="ACTIVATED", last_error=None)
    )

    result, _, _ = run_workflow("reconcile_mdp2p", [{"subscription_id": mdp2p_subscription}])

    assert_complete(result)
    assert MultiDomainPoint2Point.from_subscription(mdp2p_subscription).vc.state == "ACTIVATED"


def test_reconcile_mdp2p_stores_the_aggregator_error(mdp2p_subscription: str, monkeypatch: pytest.MonkeyPatch) -> None:
    error = "activateFailed: 00800: GENERIC_RM_ERROR: Could not open socket (nsaId=urn:supa)"
    monkeypatch.setattr(
        aggregator_proxy, "get_reservation", lambda _cid: SimpleNamespace(status="FAILED", last_error=error)
    )

    result, _, _ = run_workflow("reconcile_mdp2p", [{"subscription_id": mdp2p_subscription}])

    assert_complete(result)
    vc = MultiDomainPoint2Point.from_subscription(mdp2p_subscription).vc
    assert (vc.state, vc.last_error) == ("FAILED", error)
