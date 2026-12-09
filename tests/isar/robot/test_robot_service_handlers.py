import asyncio

from pytest_mock import MockerFixture

from isar.config.settings import settings
from isar.models.events import Events
from isar.robot.robot_service import RobotService
from robot_interface.models.exceptions.robot_exceptions import (
    ErrorReason,
    RobotException,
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
