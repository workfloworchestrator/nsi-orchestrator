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

import functools
from datetime import datetime, timedelta
from typing import Annotated
from uuid import UUID

import structlog
from orchestrator.core.forms import SubmitFormPage
from orchestrator.core.forms.validators import DisplaySubscription
from orchestrator.core.utils.datetime import nowtz
from orchestrator.core.workflow import (
    Failed,
    Process,
    Step,
    StepList,
    begin,
    callback_step,
    conditional,
    make_step_function,
    retrystep,
    step,
)
from orchestrator.core.workflows.utils import terminate_workflow
from pydantic import Field
from pydantic_forms.types import InputForm, State, UUIDstr

from products.product_types.mdp2p import MultiDomainPoint2Point
from products.services.description import description
from services import aggregator_proxy
from settings import settings
from workflows.mdp2p.shared.fsm import ConnectionState, apply
from workflows.shared import raise_form_validation_error

logger = structlog.get_logger(__name__)

# TERMINATED included so an externally ended connection can still be closed; see CLAUDE.md.
TERMINABLE_STATES = frozenset({ConnectionState.RESERVED, ConnectionState.FAILED, ConnectionState.TERMINATED})

# Nothing to tear down when the aggregator has already terminated the connection.
still_at_aggregator = conditional(lambda state: state["subscription"]["vc"]["state"] != ConnectionState.TERMINATED)


class TerminateNotConfirmedError(RuntimeError):
    """The aggregator has not terminated the connection yet."""


def terminate_initial_input_form_generator(subscription_id: UUIDstr, customer_id: UUIDstr) -> InputForm:
    subscription = MultiDomainPoint2Point.from_subscription(subscription_id)
    if subscription.vc.state not in TERMINABLE_STATES:
        raise_form_validation_error(
            f"Connection must be RESERVED, FAILED or TERMINATED to terminate, not {subscription.vc.state}; "
            "release it first"
        )
    SubscriptionId = Annotated[DisplaySubscription, Field(UUID(subscription_id))]

    class TerminateMultiDomainPoint2PointForm(SubmitFormPage):
        subscription_id: SubscriptionId

    return TerminateMultiDomainPoint2PointForm


@step("Terminate connection with the aggregator")
def terminate_connection(subscription: MultiDomainPoint2Point, callback_route: str) -> State:
    aggregator_proxy.terminate(
        subscription.vc.connection_id, f"{settings.orchestrator_callback_base_url}{callback_route}"
    )
    return {"subscription": subscription}


@step("Process terminate result")
def process_terminate_result(subscription: State, callback_result: dict) -> State:
    """Log the result and set the deadline ``confirm_terminated`` gives up at.

    Whether the connection is gone is decided by ``confirm_terminated``. The deadline travels in the
    state because a retrystep that raises is rerun from the state before it, so it cannot count.
    """
    logger.info(
        "terminate result",
        connection_id=subscription["vc"]["connection_id"],
        status=callback_result.get("status"),
        last_error=callback_result.get("lastError"),
    )
    deadline = nowtz() + timedelta(seconds=settings.terminate_confirm_timeout)
    return {"terminate_confirm_deadline": deadline.isoformat()}


def fail_after_deadline(retry: Step) -> Step:
    """Fail a retrystep that is still waiting once ``terminate_confirm_deadline`` has passed.

    A retrystep can only wait. The deadline is read from the state because it cannot count attempts:
    a raising step is rerun from the state before it. The last attempt still runs, so retrying the
    failed step reads the aggregator and resends terminate once more.
    """

    @functools.wraps(retry)
    def wrapper(state: State) -> Process:
        result = retry(state)
        deadline = state.get("terminate_confirm_deadline")
        if result.iswaiting() and deadline and datetime.fromisoformat(deadline) <= nowtz():
            return Failed(TerminateNotConfirmedError(f"{result.unwrap()}; gave up waiting"))
        return result

    return make_step_function(wrapper, retry.name, retry.form, retry.assignee)


@fail_after_deadline
@retrystep("Confirm the aggregator terminated the connection")
def confirm_terminated(subscription: State) -> State:
    """Retried until the aggregator reports TERMINATED, sending terminate again on each attempt.

    A callback is not enough: a child's lost reply leaves the aggregator still terminating. A child
    that already terminated refuses the resend with lifecycle TERMINATED, which counts as confirmed.
    """
    connection_id = subscription["vc"]["connection_id"]
    reservation = aggregator_proxy.get_reservation(connection_id)
    if reservation.status == ConnectionState.TERMINATED:
        return {}
    detail = f"Aggregator reports {reservation.status} for {connection_id}"
    if reservation.last_error:
        detail += f" ({reservation.last_error})"
    try:
        aggregator_proxy.terminate(connection_id)
        outcome = "terminate sent again"
    except aggregator_proxy.AggregatorProxyError as error:
        outcome = f"terminate not accepted: {error}"
    raise TerminateNotConfirmedError(f"{detail}; {outcome}")


@step("Record the connection as terminated")
def record_terminated(subscription: MultiDomainPoint2Point) -> State:
    subscription.vc.state = apply(subscription.vc.state, "terminate")
    subscription.description = description(subscription)
    return {"subscription": subscription}


def terminate_at_aggregator() -> StepList:
    """Terminate the connection, then wait until the aggregator reports it TERMINATED.

    The wait is bounded by ``terminate_confirm_timeout``.
    """
    return (
        begin
        >> callback_step(
            name=f"Terminate connection (timeout {settings.aggregator_callback_timeout} seconds)",
            action_step=terminate_connection,
            validate_step=process_terminate_result,
            timeout=settings.aggregator_callback_timeout,
        )
        >> confirm_terminated
    )


@terminate_workflow(initial_input_form=terminate_initial_input_form_generator)
def terminate_mdp2p() -> StepList:
    return begin >> still_at_aggregator(terminate_at_aggregator() >> record_terminated)
