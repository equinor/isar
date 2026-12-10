import asyncio
import logging
from collections.abc import Callable
from threading import Event as ThreadEvent

import pytest
from pytest_mock import MockerFixture

from isar.config.settings import settings
from isar.models.events import EmptyMessage, Events, MissionCompleted
from isar.robot.robot_pause_mission import robot_pause_mission
from isar.robot.robot_resume_mission import robot_resume_mission
from isar.robot.robot_return_home import robot_return_home
from isar.robot.robot_service import RobotService
from isar.robot.robot_start_mission import robot_start_mission
from isar.robot.robot_stop_mission import robot_stop_mission
from isar.robot.robot_update_exclusion_polygons import robot_update_exclusion_polygons
from robot_interface.models.exceptions.robot_exceptions import (
    ErrorMessage,
    ErrorReason,
    RobotAlreadyHomeException,
    RobotException,
    RobotInfeasibleMissionException,
    RobotNoMissionRunningException,
)
from robot_interface.models.mission.mission import Mission
from robot_interface.models.mission.status import MissionStatus, TaskStatus
from tests.test_mocks.robot_interface import (
    StubRobot,
    StubRobotInitiateReturnHomeRaisesException,
    StubRobotMissionStatusRaisesException,
)
from tests.test_mocks.task import StubTask


def _make_robot_service(robot: StubRobot) -> tuple[RobotService, Events]:
    events = Events()
    service = RobotService(events=events, robot=robot, mqtt_queue=events.mqtt_queue)
    return service, events


def test_mission_fails_to_schedule(
    mocked_robot_service: RobotService, mission: Mission, mocker: MockerFixture
) -> None:
    mocker.patch(
        "isar.robot.robot_service.robot_start_mission",
        return_value=ErrorMessage(ErrorReason.RobotUnknownErrorException, "test"),
    )

    success = mocked_robot_service._start_mission_handler(mission)

    assert not success
    assert (
        mocked_robot_service.action_requests.execute_mission.failure.consume_event()
        == ErrorMessage(
            ErrorReason.RobotUnknownErrorException, "Failed to initiate due to: test"
        )
    )


def test_mission_succeeds_to_schedule(
    mocked_robot_service: RobotService, mission: Mission, mocker: MockerFixture
) -> None:
    mocker.patch("isar.robot.robot_service.robot_start_mission", return_value=None)

    success = mocked_robot_service._start_mission_handler(mission)

    assert success


def test_mission_fails_to_stop(
    mocked_robot_service: RobotService, mocker: MockerFixture, mission: Mission
) -> None:
    mocker.patch(
        "isar.robot.robot_service.robot_stop_mission",
        return_value=ErrorMessage(ErrorReason.RobotUnknownErrorException, "test"),
    )
    response = mocked_robot_service.action_requests.stop_mission

    async def stop_mission() -> None:
        task = asyncio.create_task(
            mocked_robot_service._monitor_mission_handler(mission)
        )
        await asyncio.sleep(0)
        await mocked_robot_service._stop_mission_handler(task)

    asyncio.run(stop_mission())

    assert isinstance(response.failure.consume_event(), EmptyMessage)
    assert not response.success.has_event()


def test_successful_return_home_stop_returns_mission_completed(
    mocked_robot_service: RobotService,
    mocker: MockerFixture,
) -> None:
    service = mocked_robot_service
    mocker.patch("isar.robot.robot_service.robot_stop_mission", return_value=None)
    mocker.patch(
        "isar.robot.robot_service.robot_monitor_return_home_mission",
        return_value=(None, True),
    )

    async def stop_mission() -> None:
        monitor = asyncio.create_task(
            service._monitor_return_home_handler("mission id mock")
        )
        await asyncio.sleep(0)
        await service._stop_mission_handler(monitor)

    asyncio.run(stop_mission())

    response = service.action_requests.stop_mission.success.consume_event()
    assert isinstance(response, MissionCompleted)
    assert not service.action_requests.stop_mission.failure.has_event()
    assert (
        service.action_requests.execute_mission.success.consume_event(),
        service.action_requests.execute_mission.failure.consume_event(),
    ) == (None, None)


@pytest.mark.parametrize(
    "task_status",
    [
        pytest.param(TaskStatus.Cancelled, id="remaining-tasks"),
        pytest.param(TaskStatus.Successful, id="completed-tasks"),
    ],
)
def test_successful_stop_returns_remaining_work_without_completing_mission(
    mocked_robot_service: RobotService,
    mission: Mission,
    mocker: MockerFixture,
    task_status: TaskStatus | None,
) -> None:
    service = mocked_robot_service
    mocker.patch("isar.robot.robot_service.robot_stop_mission", return_value=None)
    if task_status is not None:
        mission.tasks[0].status = task_status
    mocker.patch(
        "isar.robot.robot_service.robot_monitor_mission",
        return_value=(None, True),
    )

    async def stop_mission() -> None:
        monitor = None
        if task_status is not None:
            monitor = asyncio.create_task(service._monitor_mission_handler(mission))
            await asyncio.sleep(0)
        await service._stop_mission_handler(monitor, mission)

    asyncio.run(stop_mission())

    response = service.action_requests.stop_mission.success.consume_event()
    if task_status == TaskStatus.Cancelled:
        assert response == mission
    else:
        assert isinstance(response, MissionCompleted)
    assert not service.action_requests.stop_mission.failure.has_event()
    assert (
        service.action_requests.execute_mission.success.consume_event(),
        service.action_requests.execute_mission.failure.consume_event(),
    ) == (None, None)


def test_monitor_mission_reports_nothing_after_mission_stopped(
    mocked_robot_service: RobotService, mission: Mission, mocker: MockerFixture
) -> None:
    mocker.patch(
        "isar.robot.robot_service.robot_monitor_mission",
        side_effect=asyncio.CancelledError(),
    )
    response = mocked_robot_service.action_requests.execute_mission

    asyncio.run(mocked_robot_service._monitor_mission_handler(mission))

    assert not response.failure.has_event()
    assert not response.success.has_event()


@pytest.mark.parametrize("failed", [False, True], ids=["success", "failure"])
def test_monitor_mission_reports_outcome(
    mocked_robot_service: RobotService,
    mission: Mission,
    mocker: MockerFixture,
    failed: bool,
) -> None:
    error = ErrorMessage(ErrorReason.RobotUnknownErrorException, "test")
    mocker.patch(
        "isar.robot.robot_service.robot_monitor_mission",
        return_value=(error if failed else None, False),
    )
    response = mocked_robot_service.action_requests.execute_mission

    asyncio.run(mocked_robot_service._monitor_mission_handler(mission))

    assert response.success.has_event() is not failed
    assert response.failure.consume_event() == (error if failed else None)


@pytest.mark.parametrize("action", ["pause", "resume"])
@pytest.mark.parametrize("failed", [False, True], ids=["success", "failure"])
def test_mission_control_reports_outcome(
    mocked_robot_service: RobotService,
    mocker: MockerFixture,
    action: str,
    failed: bool,
) -> None:
    mocker.patch(
        f"isar.robot.robot_service.robot_{action}_mission",
        return_value=(
            ErrorMessage(ErrorReason.RobotUnknownErrorException, "test")
            if failed
            else None
        ),
    )
    handler = getattr(mocked_robot_service, f"_{action}_mission_handler")
    response = getattr(mocked_robot_service.action_requests, f"{action}_mission")
    expected_event = response.failure if failed else response.success
    unexpected_event = response.success if failed else response.failure

    handler()

    assert isinstance(expected_event.consume_event(), EmptyMessage)
    assert not unexpected_event.has_event()


def test_start_mission_reports_robot_already_home(
    mocked_robot_service: RobotService, mocker: MockerFixture
) -> None:
    mocker.patch.object(
        mocked_robot_service.robot,
        "initiate_return_home",
        side_effect=RobotAlreadyHomeException("test"),
    )

    success = mocked_robot_service._start_return_home_handler("id")

    assert not success
    assert mocked_robot_service.action_requests.return_home.success.has_event()


def test_stop_mission_without_active_monitor_task_warns_and_succeeds(
    mocked_robot_service: RobotService, mocker: MockerFixture
) -> None:
    service = mocked_robot_service
    mocker.patch("isar.robot.robot_service.robot_stop_mission", return_value=None)
    warn_spy = mocker.spy(service.logger, "warning")

    async def run_once() -> None:
        service.action_requests.stop_mission.trigger_request(EmptyMessage())
        loop_task = asyncio.create_task(service._run_main_event_loop())
        while not service.action_requests.stop_mission.success.has_event():
            await asyncio.sleep(0.01)
        service.signal_exit.set()
        await loop_task

    asyncio.run(run_once())

    warn_spy.assert_called_once_with(
        "Tried to stop mission without an active monitor task"
    )
    assert service.action_requests.stop_mission.success.consume_event() == (
        MissionCompleted(MissionStatus.Cancelled)
    )
    assert not service.action_requests.stop_mission.failure.has_event()


def test_monitor_mission_reports_failure_when_robot_mission_fails() -> None:
    robot = StubRobot(
        mission_status=MissionStatus.Failed,
        task_status=TaskStatus.Failed,
    )
    service, events = _make_robot_service(robot)
    mission = Mission(
        id="id",
        name="Dummy mission",
        tasks=[StubTask.take_image(), StubTask.take_image()],
    )

    asyncio.run(service._monitor_mission_handler(mission))

    failure = events.action_requests.execute_mission.failure.consume_event()
    assert failure is not None
    assert events.action_requests.execute_mission.success.consume_event() is None
    assert mission.tasks[0].status == TaskStatus.Failed


def test_monitor_return_home_reports_failure_when_robot_mission_fails() -> None:
    robot = StubRobot(mission_status=MissionStatus.Failed)
    service, events = _make_robot_service(robot)

    asyncio.run(service._monitor_return_home_handler("return-home-id"))

    failure = events.action_requests.return_home.failure.consume_event()
    assert failure is not None
    assert events.action_requests.return_home.success.consume_event() is None


def test_start_return_home_reports_failure_on_robot_exception() -> None:
    service, events = _make_robot_service(StubRobotInitiateReturnHomeRaisesException())

    started = service._start_return_home_handler("return-home-id")

    assert started is False
    failure = events.action_requests.return_home.failure.consume_event()
    assert failure is not None
    assert failure.error_reason == ErrorReason.RobotCommunicationException
    assert events.action_requests.return_home.success.consume_event() is None


def test_stop_mission_retries_and_reports_failure_on_robot_exception(
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(settings, "FSM_SLEEP_TIME", 0.0)
    robot = StubRobot(mission_status=MissionStatus.InProgress)
    stop_mock = mocker.patch.object(
        robot,
        "stop",
        side_effect=RobotException(
            error_reason=ErrorReason.RobotUnknownErrorException,
            error_description="This is an example error description",
        ),
    )
    service, events = _make_robot_service(robot)

    async def run_stop() -> None:
        monitor_task: asyncio.Task = asyncio.create_task(asyncio.sleep(0))
        await service._stop_mission_handler(monitor_task)

    asyncio.run(run_stop())

    assert stop_mock.call_count == settings.ROBOT_REQUEST_ATTEMPTS_LIMIT
    assert events.action_requests.stop_mission.failure.consume_event() is not None
    assert events.action_requests.stop_mission.success.consume_event() is None


def test_monitor_mission_reports_failure_on_mission_status_exception() -> None:
    service, events = _make_robot_service(StubRobotMissionStatusRaisesException())
    mission = Mission(
        id="id",
        name="Dummy mission",
        tasks=[StubTask.take_image()],
    )

    asyncio.run(service._monitor_mission_handler(mission))

    failure = events.action_requests.execute_mission.failure.consume_event()
    assert failure is not None
    assert failure.error_reason == ErrorReason.RobotMissionStatusException
    assert events.action_requests.execute_mission.success.consume_event() is None


_RobotActionFunc = Callable[
    [ThreadEvent, StubRobot, logging.Logger], ErrorMessage | None
]

_RETRYING_ACTIONS: list[tuple[str, _RobotActionFunc]] = [
    ("pause", robot_pause_mission),
    ("resume", robot_resume_mission),
    ("stop", robot_stop_mission),
    (
        "update_exclusion_polygons",
        lambda signal_exit, robot, logger: robot_update_exclusion_polygons(
            signal_exit, robot, logger, []
        ),
    ),
]

_ALL_ROBOT_ACTIONS: list[tuple[str, _RobotActionFunc]] = [
    *_RETRYING_ACTIONS,
    (
        "initiate_mission",
        lambda signal_exit, robot, logger: robot_start_mission(
            signal_exit,
            robot,
            logger,
            Mission(id="id", name="Mission", tasks=[StubTask.take_image()]),
        ),
    ),
    (
        "initiate_return_home",
        lambda signal_exit, robot, logger: robot_return_home(
            signal_exit, robot, logger, "return-home-id"
        ),
    ),
]


@pytest.mark.parametrize(
    ("method_name", "helper"),
    _ALL_ROBOT_ACTIONS,
    ids=[m for m, _ in _ALL_ROBOT_ACTIONS],
)
def test_robot_action_cancels_when_signal_exit_is_set(
    mocker: MockerFixture,
    method_name: str,
    helper: _RobotActionFunc,
) -> None:
    robot = StubRobot()
    robot_method = mocker.patch.object(robot, method_name)
    signal_exit = ThreadEvent()
    signal_exit.set()

    error = helper(signal_exit, robot, logging.getLogger("robot"))

    assert error is not None
    robot_method.assert_not_called()


@pytest.mark.parametrize(
    ("method_name", "helper"), _RETRYING_ACTIONS, ids=[m for m, _ in _RETRYING_ACTIONS]
)
def test_retrying_robot_action_exhausts_retry_limit(
    mocker: MockerFixture,
    method_name: str,
    helper: _RobotActionFunc,
) -> None:
    mocker.patch.object(settings, "FSM_SLEEP_TIME", 0.0)
    mocker.patch.object(settings, "ROBOT_REQUEST_ATTEMPTS_LIMIT", 3)
    robot = StubRobot()
    robot_method = mocker.patch.object(
        robot,
        method_name,
        side_effect=RobotException(
            error_reason=ErrorReason.RobotCommunicationException,
            error_description="temporary failure",
        ),
    )

    error = helper(ThreadEvent(), robot, logging.getLogger("robot"))

    assert robot_method.call_count == 3
    assert error is not None
    assert error.error_reason == ErrorReason.RobotCommunicationException
    assert "temporary failure" in error.error_description


@pytest.mark.parametrize(
    ("method_name", "helper"), _RETRYING_ACTIONS, ids=[m for m, _ in _RETRYING_ACTIONS]
)
def test_retrying_robot_action_succeeds_after_temporary_failure(
    mocker: MockerFixture,
    method_name: str,
    helper: _RobotActionFunc,
) -> None:
    mocker.patch.object(settings, "FSM_SLEEP_TIME", 0.0)
    robot = StubRobot()
    robot_method = mocker.patch.object(
        robot,
        method_name,
        side_effect=[
            RobotException(
                error_reason=ErrorReason.RobotCommunicationException,
                error_description="temporary",
            ),
            None,
        ],
    )

    error = helper(ThreadEvent(), robot, logging.getLogger("robot"))

    assert error is None
    assert robot_method.call_count == 2


def test_robot_stop_mission_treats_no_mission_running_as_success(
    mocker: MockerFixture,
) -> None:
    robot = StubRobot()
    stop_mock = mocker.patch.object(
        robot, "stop", side_effect=RobotNoMissionRunningException("no mission")
    )

    error = robot_stop_mission(ThreadEvent(), robot, logging.getLogger("robot"))

    assert error is None
    assert stop_mock.call_count == 1


@pytest.mark.parametrize(
    ("method_name", "helper"),
    [("pause", robot_pause_mission), ("resume", robot_resume_mission)],
)
def test_pause_and_resume_do_not_retry_no_mission_running(
    mocker: MockerFixture,
    method_name: str,
    helper: _RobotActionFunc,
) -> None:
    robot = StubRobot()
    robot_method = mocker.patch.object(
        robot,
        method_name,
        side_effect=RobotNoMissionRunningException("no mission"),
    )

    error = helper(ThreadEvent(), robot, logging.getLogger("robot"))

    assert robot_method.call_count == 1
    assert error == ErrorMessage(
        error_reason=ErrorReason.RobotNoMissionRunningException,
        error_description="no mission",
    )


@pytest.mark.parametrize(
    "exception",
    [
        RobotInfeasibleMissionException("infeasible"),
        RobotException(ErrorReason.RobotCommunicationException, "comm error"),
    ],
)
def test_robot_start_mission_returns_error_on_exception(
    mocker: MockerFixture,
    mission: Mission,
    exception: RobotException,
) -> None:
    robot = StubRobot()
    mocker.patch.object(robot, "initiate_mission", side_effect=exception)

    error = robot_start_mission(
        ThreadEvent(), robot, logging.getLogger("robot"), mission
    )

    assert error == ErrorMessage(
        error_reason=exception.error_reason,
        error_description=exception.error_description,
    )


@pytest.mark.parametrize(
    "exception",
    [
        RobotAlreadyHomeException("already home"),
        RobotInfeasibleMissionException("infeasible"),
        RobotException(ErrorReason.RobotCommunicationException, "comm error"),
    ],
)
def test_robot_return_home_returns_error_on_exception(
    mocker: MockerFixture,
    exception: RobotException,
) -> None:
    robot = StubRobot()
    mocker.patch.object(robot, "initiate_return_home", side_effect=exception)

    error = robot_return_home(
        ThreadEvent(), robot, logging.getLogger("robot"), "return-home-id"
    )

    assert error == ErrorMessage(
        error_reason=exception.error_reason,
        error_description=exception.error_description,
    )
