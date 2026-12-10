import json

import pytest
from pytest_mock import MockerFixture

from isar.config.settings import settings
from isar.models.events import Events
from isar.models.status import IsarStatus
from isar.services.service_connections.persistent_memory import (
    NoSuchRobotException,
    RobotStartupMode,
)
from isar.state_machine.state import State
from isar.state_machine.state_machine import (
    StateMachine,
    read_or_create_persistent_mode,
    state_to_status,
)
from isar.state_machine.states_enum import States


@pytest.mark.parametrize(
    ("use_db", "persisted_mode", "expected_state"),
    [
        (False, None, States.UnknownStatus),
        (True, RobotStartupMode.Normal, States.UnknownStatus),
        (True, RobotStartupMode.Maintenance, States.Maintenance),
        (True, RobotStartupMode.Lockdown, States.GoingToLockdown),
    ],
)
def test_startup_state_matches_persisted_mode(
    events: Events,
    mocker: MockerFixture,
    use_db: bool,
    persisted_mode: RobotStartupMode | None,
    expected_state: States,
) -> None:
    mocker.patch.object(settings, "USE_DB", use_db)
    read_mock = mocker.patch(
        "isar.state_machine.state_machine.read_or_create_persistent_mode",
        return_value=persisted_mode,
    )

    machine = StateMachine(events=events, mqtt_queue=events.mqtt_queue)

    assert machine.current_state.name == expected_state
    assert read_mock.called is use_db


def test_read_or_create_persistent_mode_defaults_new_robot_to_maintenance(
    mocker: MockerFixture,
) -> None:
    read_mock = mocker.patch(
        "isar.state_machine.state_machine.read_persistent_robot_state",
        side_effect=[NoSuchRobotException(), RobotStartupMode.Maintenance],
    )
    create_mock = mocker.patch(
        "isar.state_machine.state_machine.create_persistent_robot_state"
    )

    mode = read_or_create_persistent_mode()

    assert mode == RobotStartupMode.Maintenance
    create_mock.assert_called_once_with(settings.ISAR_ID, RobotStartupMode.Maintenance)
    assert read_mock.call_count == 2


@pytest.mark.parametrize(
    ("state_name", "expected_mode"),
    [
        (States.StoppingGoToLockdown, RobotStartupMode.Lockdown),
        (States.GoingToLockdown, RobotStartupMode.Lockdown),
        (States.GoingToLockdownWithMission, RobotStartupMode.Lockdown),
        (States.Lockdown, RobotStartupMode.Lockdown),
        (States.LockdownWithMission, RobotStartupMode.Lockdown),
        (States.Maintenance, RobotStartupMode.Maintenance),
        (States.StoppingDueToMaintenance, RobotStartupMode.Maintenance),
        (States.StoppingReturnHomeDueToMaintenance, RobotStartupMode.Maintenance),
        (States.Home, RobotStartupMode.Normal),
        (States.Monitor, RobotStartupMode.Normal),
        (States.InterventionNeeded, RobotStartupMode.Normal),
    ],
)
def test_update_state_persists_expected_mode_and_publishes_status(
    events: Events,
    all_states_dict: dict[States, State],
    mocker: MockerFixture,
    state_name: States,
    expected_mode: RobotStartupMode,
) -> None:
    mocker.patch.object(settings, "USE_DB", True)
    mocker.patch(
        "isar.state_machine.state_machine.read_or_create_persistent_mode",
        return_value=RobotStartupMode.Normal,
    )
    change_mock = mocker.patch(
        "isar.state_machine.state_machine.change_persistent_robot_state"
    )
    machine = StateMachine(events=events, mqtt_queue=events.mqtt_queue)

    machine.update_state(all_states_dict[state_name])

    change_mock.assert_called_once_with(settings.ISAR_ID, value=expected_mode)
    assert list(machine.transitions_list) == [state_name]
    message = events.mqtt_queue.get()
    assert message is not None
    assert json.loads(message.payload)["status"] == state_to_status(state_name).value


def test_update_state_skips_db_when_disabled(
    events: Events,
    all_states_dict: dict[States, State],
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(settings, "USE_DB", False)
    change_mock = mocker.patch(
        "isar.state_machine.state_machine.change_persistent_robot_state"
    )
    machine = StateMachine(events=events, mqtt_queue=events.mqtt_queue)

    machine.update_state(all_states_dict[States.Maintenance])

    change_mock.assert_not_called()
    assert list(machine.transitions_list) == [States.Maintenance]
    message = events.mqtt_queue.get()
    assert message is not None
    assert json.loads(message.payload)["status"] == IsarStatus.Maintenance.value
