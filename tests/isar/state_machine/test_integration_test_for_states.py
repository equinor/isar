from collections import deque
from threading import Event as ThreadEvent
from threading import Thread

import pytest
from pytest_mock import MockerFixture

from isar.config.settings import settings
from isar.services.utilities.scheduling_utilities import SchedulingUtilities
from isar.state_machine.states_enum import States
from isar.storage.storage_interface import StorageInterface
from robot_interface.models.mission.mission import Mission
from robot_interface.models.mission.status import MissionStatus, RobotStatus
from robot_interface.models.mission.task import InspectionTask, TakeImage
from tests.test_mocks.inspection import stub_pose
from tests.test_mocks.robot_interface import (
    StubRobot,
    StubRobotRobotStatusBusyIfNotHomeOrUnknownStatus,
)
from tests.test_mocks.state_machine_mocks import (
    RobotServiceThreadMock,
    StateMachineThreadMock,
)
from tests.test_mocks.task import StubTask
from tests.wait import wait_until


@pytest.fixture(autouse=True)
def fast_poll_intervals(mocker: MockerFixture) -> None:
    mocker.patch.object(settings, "FSM_SLEEP_TIME", 0.01)
    mocker.patch.object(settings, "ROBOT_API_STATUS_POLL_INTERVAL", 0.01)
    mocker.patch.object(settings, "ROBOT_API_BATTERY_POLL_INTERVAL", 0.01)
    mocker.patch.object(settings, "MISSION_QUEUE_REFRESH_INTERVAL", 0.01)


def test_state_machine_transitions_when_running_full_mission(
    state_machine_thread: StateMachineThreadMock,
    robot_service_thread: RobotServiceThreadMock,
    scheduling_utilities: SchedulingUtilities,
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(settings, "RETURN_HOME_DELAY", 0.05)

    state_machine_thread.start()
    robot_service_thread.start()
    wait_until(
        lambda: States.AwaitNextMission
        in state_machine_thread.state_machine.transitions_list
        and robot_service_thread.robot_service.status_thread is not None,
        timeout=10,
    )
    stub_robot = StubRobotRobotStatusBusyIfNotHomeOrUnknownStatus(
        get_current_state=lambda: state_machine_thread.state_machine.current_state.name,
    )
    robot_service_thread.robot_service.robot = stub_robot
    assert robot_service_thread.robot_service.status_thread is not None
    robot_service_thread.robot_service.status_thread.robot = stub_robot

    task_1: InspectionTask = TakeImage(
        id="id", target=stub_pose().position, robot_pose=stub_pose()
    )
    task_2: InspectionTask = TakeImage(
        id="id", target=stub_pose().position, robot_pose=stub_pose()
    )
    mission: Mission = Mission(id="id", name="Dummy mission", tasks=[task_1, task_2])

    scheduling_utilities.schedule_mission(mission=mission)

    expected_transitions = deque(
        [
            States.UnknownStatus,
            States.AwaitNextMission,
            States.Monitor,
            States.AwaitNextMission,
            States.ReturningHome,
            States.Home,
        ]
    )
    wait_until(
        lambda: state_machine_thread.state_machine.transitions_list
        == expected_transitions,
        timeout=15.0,
    )


def test_state_machine_with_successful_collection(
    storage_handlers: list[StorageInterface],
    scheduling_utilities: SchedulingUtilities,
    state_machine_thread: StateMachineThreadMock,
    robot_service_thread: RobotServiceThreadMock,
    robot_inspection_service_thread: Thread,
    mocker: MockerFixture,
) -> None:
    robot_inspection_service_thread.start()
    mocker.patch.object(StubRobot, "robot_status", return_value=RobotStatus.Home)

    storage_mock: StorageInterface = storage_handlers[0]

    mission: Mission = Mission(
        id="id", name="Dummy misson", tasks=[StubTask.take_image()]
    )

    mocker.patch.object(settings, "RETURN_HOME_DELAY", 0.05)
    state_machine_thread.start()

    robot_service_thread.start()
    wait_until(
        lambda: States.Home in state_machine_thread.state_machine.transitions_list,
        timeout=10,
    )
    scheduling_utilities.schedule_mission(mission=mission)

    expected_transitions = deque(
        [
            States.UnknownStatus,
            States.Home,
            States.Monitor,
            States.AwaitNextMission,
            States.ReturningHome,
            States.Home,
        ]
    )
    wait_until(
        lambda: state_machine_thread.state_machine.transitions_list
        == expected_transitions
        and len(storage_mock.stored_inspections) == 1  # type: ignore
    )


def test_state_machine_with_unsuccessful_collection(
    storage_handlers: list[StorageInterface],
    scheduling_utilities: SchedulingUtilities,
    mocker: MockerFixture,
    state_machine_thread: StateMachineThreadMock,
    robot_service_thread: RobotServiceThreadMock,
    robot_inspection_service_thread: Thread,
) -> None:
    robot_inspection_service_thread.start()
    mocker.patch.object(StubRobot, "robot_status", return_value=RobotStatus.Home)

    storage_mock: StorageInterface = storage_handlers[0]

    inspections_requested = ThreadEvent()

    def empty_inspections(_task: InspectionTask) -> list:
        inspections_requested.set()
        return []

    mocker.patch.object(StubRobot, "get_inspections", side_effect=empty_inspections)
    mocker.patch.object(settings, "RETURN_HOME_DELAY", 0.05)
    state_machine_thread.start()
    robot_service_thread.start()
    wait_until(
        lambda: States.Home in state_machine_thread.state_machine.transitions_list
    )
    mission: Mission = Mission(
        id="id", name="Dummy misson", tasks=[StubTask.take_image()]
    )
    scheduling_utilities.schedule_mission(mission=mission)

    expected_transitions = deque(
        [
            States.UnknownStatus,
            States.Home,
            States.Monitor,
            States.AwaitNextMission,
            States.ReturningHome,
            States.Home,
        ]
    )
    wait_until(
        lambda: state_machine_thread.state_machine.transitions_list
        == expected_transitions
        and inspections_requested.is_set()
    )
    expected_stored_items = 0
    assert len(storage_mock.stored_inspections) == expected_stored_items  # type: ignore


def test_state_machine_with_mission_start_during_return_home_without_queueing_stop_response(
    scheduling_utilities: SchedulingUtilities,
    mocker: MockerFixture,
    state_machine_thread: StateMachineThreadMock,
    robot_service_thread: RobotServiceThreadMock,
) -> None:
    mocker.patch.object(StubRobot, "robot_status", return_value=RobotStatus.Home)
    mission: Mission = Mission(
        id="id", name="Dummy misson", tasks=[StubTask.take_image()]
    )
    mocker.patch.object(
        StubRobot, "mission_status", return_value=MissionStatus.InProgress
    )

    state_machine_thread.start()
    robot_service_thread.start()
    wait_until(
        lambda: States.Home in state_machine_thread.state_machine.transitions_list,
        timeout=10,
    )
    scheduling_utilities.return_home()
    wait_until(
        lambda: state_machine_thread.state_machine.current_state.name
        == States.ReturningHome
    )
    scheduling_utilities.schedule_mission(mission=mission)
    expected_transitions = deque(
        [
            States.UnknownStatus,
            States.Home,
            States.ReturningHome,
            States.StoppingReturnHome,
            States.Monitor,
        ]
    )
    wait_until(
        lambda: state_machine_thread.state_machine.transitions_list
        == expected_transitions
    )
    assert (
        not state_machine_thread.state_machine.events.async_events.mission_ready.has_event()
    )


def test_state_machine_battery_too_low_to_start_mission(
    state_machine_thread: StateMachineThreadMock,
    robot_service_thread: RobotServiceThreadMock,
    mocker: MockerFixture,
) -> None:
    state_machine_thread.start()
    mocker.patch.object(StubRobot, "robot_status", return_value=RobotStatus.Home)
    mocker.patch.object(StubRobot, "get_battery_level", return_value=10.0)
    robot_service_thread.start()

    expected_transitions = deque(
        [
            States.UnknownStatus,
            States.Home,
            States.Recharging,
        ]
    )
    wait_until(
        lambda: state_machine_thread.state_machine.transitions_list
        == expected_transitions
    )


def test_state_machine_with_successful_mission_stop(
    scheduling_utilities: SchedulingUtilities,
    robot_service_thread: RobotServiceThreadMock,
    state_machine_thread: StateMachineThreadMock,
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(StubRobot, "robot_status", return_value=RobotStatus.Home)
    mocker.patch.object(
        StubRobot, "mission_status", return_value=MissionStatus.InProgress
    )

    mission: Mission = Mission(
        id="id",
        name="Dummy misson",
        tasks=[StubTask.take_image() for _ in range(20)],
    )

    state_machine_thread.start()
    robot_service_thread.start()
    wait_until(
        lambda: States.Home in state_machine_thread.state_machine.transitions_list
    )
    scheduling_utilities.schedule_mission(mission=mission)
    wait_until(
        lambda: state_machine_thread.state_machine.current_state.name == States.Monitor
    )
    scheduling_utilities.stop_mission()

    expected_transitions = deque(
        [
            States.UnknownStatus,
            States.Home,
            States.Monitor,
            States.Stopping,
            States.AwaitNextMission,
        ]
    )
    wait_until(
        lambda: state_machine_thread.state_machine.transitions_list
        == expected_transitions
    )
