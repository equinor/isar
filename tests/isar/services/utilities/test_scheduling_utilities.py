import time
from collections.abc import Callable
from http import HTTPStatus
from threading import Event as ThreadingEvent
from threading import Thread
from typing import Any

import pytest
from fastapi import HTTPException
from pytest_mock import MockerFixture

from isar.apis.models.models import ControlMissionResponse
from isar.config.settings import settings
from isar.models.events import (
    APIEvent,
    APIRequests,
    EmptyMessage,
    Event,
    EventTimeoutError,
)
from isar.services.utilities.scheduling_utilities import SchedulingUtilities
from isar.state_machine.state import State
from isar.state_machine.states_enum import States
from tests.test_mocks.mission_definition import DummyMissionDefinition


def test_timeout_send_command(
    mocker: MockerFixture, scheduling_utilities: SchedulingUtilities
) -> None:
    mocker.patch.object(settings, "QUEUE_TIMEOUT", 2)
    mocker.patch.object(Event, "consume_event", side_effect=EventTimeoutError)
    mocker.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    q: APIEvent = APIEvent("test")
    with pytest.raises(EventTimeoutError):
        scheduling_utilities._send_command(True, q)
    assert q.request.empty()


def test_robot_capable_of_mission(scheduling_utilities: SchedulingUtilities) -> None:
    assert scheduling_utilities.verify_robot_capable_of_mission(
        mission=DummyMissionDefinition.default_mission,
        robot_capabilities=["return_to_home", "take_image"],
    )


def test_robot_not_capable_of_mission(
    scheduling_utilities: SchedulingUtilities,
) -> None:
    with pytest.raises(HTTPException) as err:
        scheduling_utilities.verify_robot_capable_of_mission(
            mission=DummyMissionDefinition.default_mission,
            robot_capabilities=["return_to_home"],
        )
    assert err.value.status_code == HTTPStatus.BAD_REQUEST


def test_state_machine_ready_to_receive_mission(
    scheduling_utilities: SchedulingUtilities,
    mocker: MockerFixture,
    all_states_dict: dict[States, State],
) -> None:
    events = scheduling_utilities.state_machine.events
    api_events = events.api_requests

    all_states = list(all_states_dict.keys())

    event_mappings: dict[APIEvent, list[States]] = {
        api_events.schedule_mission: all_states,
        api_events.stop_mission: [
            States.Monitor,
            States.GoingToRechargingWithMission,
            States.RechargingWithMission,
            States.Paused,
        ],
        api_events.pause_mission: [States.Monitor, States.ReturningHome],
        api_events.resume_mission: [States.Paused, States.ReturnHomePaused],
        api_events.send_to_lockdown: all_states,
        api_events.release_from_lockdown: [
            States.Lockdown,
            States.LockdownWithMission,
            States.GoingToLockdown,
            States.GoingToLockdownWithMission,
        ],
        api_events.set_maintenance_mode: all_states,
        api_events.release_from_maintenance_mode: [States.Maintenance],
        api_events.release_intervention_needed: [States.InterventionNeeded],
        api_events.return_home: [
            States.Home,
            States.InterventionNeeded,
        ],
        api_events.update_exclusion_polygons: [
            States.Home,
        ],
    }

    for event, valid_states in event_mappings.items():
        mocker.patch.object(event.request, "trigger_event", lambda input, timeout: None)
        mocker.patch.object(event.response, "consume_event", lambda timeout: None)
        for state_name, state_object in all_states_dict.items():
            scheduling_utilities.state_machine.current_state = state_object
            if state_name in valid_states:
                try:
                    scheduling_utilities._send_command(True, event)
                except HTTPException:
                    assert (
                        False
                    ), f"Failed to send event {event.request.name} in state {state_name}"
            else:
                try:
                    scheduling_utilities._send_command(True, event)
                    pytest.fail(
                        f"Event {event.request.name} succeeded in state {state_name}"
                    )
                except Exception as e:  # noqa: BLE001
                    assert (
                        e.__class__ == HTTPException
                    ), f"Event {event.request.name} failed in state {state_name} with an incorrect exception type {e.__class__}"
    assert True


def test_api_with_unsuccessful_return_home_stop(
    mocker: MockerFixture, scheduling_utilities: SchedulingUtilities
) -> None:
    stopped_mission_response: ControlMissionResponse = ControlMissionResponse(
        success=False, failure_reason="ISAR failed to stop mission"
    )
    mocker.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    mocker.patch.object(
        Event,
        "consume_event",
        return_value=stopped_mission_response,
    )

    with pytest.raises(HTTPException) as exception_details:
        scheduling_utilities.stop_mission()

    assert exception_details.value.status_code == HTTPStatus.SERVICE_UNAVAILABLE.value


CommandCase = tuple[
    Callable[[SchedulingUtilities], Any],
    Callable[[APIRequests], APIEvent],
    Any,
]

COMMAND_CASES: dict[str, CommandCase] = {
    "schedule_mission": (
        lambda s: s.schedule_mission(DummyMissionDefinition.default_mission),
        lambda e: e.schedule_mission,
        ControlMissionResponse(success=True),
    ),
    "unschedule_mission": (
        lambda s: s.delete_scheduled_mission(DummyMissionDefinition.default_mission.id),
        lambda e: e.delete_queued_mission,
        ControlMissionResponse(success=True),
    ),
    "pause_mission": (
        lambda s: s.pause_mission(),
        lambda e: e.pause_mission,
        ControlMissionResponse(success=True),
    ),
    "resume_mission": (
        lambda s: s.resume_mission(),
        lambda e: e.resume_mission,
        ControlMissionResponse(success=True),
    ),
    "stop_mission": (
        lambda s: s.stop_mission(),
        lambda e: e.stop_mission,
        ControlMissionResponse(success=True),
    ),
    "return_home": (
        lambda s: s.return_home(),
        lambda e: e.return_home,
        EmptyMessage(),
    ),
}


@pytest.mark.parametrize(
    "command, get_api_event, success_response",
    COMMAND_CASES.values(),
    ids=COMMAND_CASES.keys(),
)
def test_concurrent_command_on_same_api_event_raises_conflict_without_clearing_inflight(
    scheduling_utilities: SchedulingUtilities,
    mocker: MockerFixture,
    command: Callable[[SchedulingUtilities], Any],
    get_api_event: Callable[[APIRequests], APIEvent],
    success_response: Any,
) -> None:
    mocker.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    mocker.patch.object(settings, "API_LOCK_TIMEOUT", 0.05)

    api_event = get_api_event(scheduling_utilities.api_events)
    errors: list[BaseException] = []
    first_waiting = ThreadingEvent()
    original_consume = api_event.response.consume_event

    def consume_with_signal(timeout: int | None = None) -> Any:
        first_waiting.set()
        return original_consume(timeout=timeout)

    mocker.patch.object(
        api_event.response, "consume_event", side_effect=consume_with_signal
    )

    def first_call() -> None:
        try:
            command(scheduling_utilities)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    first_thread = Thread(target=first_call)
    first_thread.start()
    try:
        assert first_waiting.wait(timeout=2.0)

        with pytest.raises(HTTPException) as err:
            command(scheduling_utilities)
        assert err.value.status_code == HTTPStatus.CONFLICT
        assert "still being processed" in err.value.detail
        assert api_event.request.has_event()

        api_event.trigger_response(success_response)
    finally:
        first_thread.join(timeout=2.0)

    assert not first_thread.is_alive()
    assert errors == []
    assert not api_event.lock.locked()


def test_queued_prioritized_commands_on_same_api_event_all_succeed(
    scheduling_utilities: SchedulingUtilities,
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    mocker.patch.object(settings, "QUEUE_TIMEOUT", 1)
    # Each request holds the lock for most of QUEUE_TIMEOUT, so the last caller
    # waits longer than QUEUE_TIMEOUT for the lock
    handling_time = 0.7
    number_of_callers = 3

    api_event = scheduling_utilities.api_events.set_maintenance_mode
    stop_state_machine = ThreadingEvent()
    handled_requests: list[EmptyMessage] = []

    def fake_state_machine() -> None:
        while not stop_state_machine.is_set():
            request: EmptyMessage | None = api_event.request.consume_event()
            if request is None:
                time.sleep(0.01)
                continue
            time.sleep(handling_time)
            handled_requests.append(request)
            api_event.trigger_response(ControlMissionResponse(success=True))

    errors: list[BaseException] = []

    def caller() -> None:
        try:
            scheduling_utilities.set_maintenance_mode()
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    state_machine_thread = Thread(target=fake_state_machine)
    caller_threads = [Thread(target=caller) for _ in range(number_of_callers)]
    state_machine_thread.start()
    try:
        for thread in caller_threads:
            thread.start()
        for thread in caller_threads:
            thread.join(timeout=10)
    finally:
        stop_state_machine.set()
        state_machine_thread.join(timeout=2)

    assert errors == []
    assert len(handled_requests) == number_of_callers
    assert not api_event.lock.locked()
