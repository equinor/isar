from collections.abc import Callable, Iterable
from threading import Event as ThreadEvent

from pytest_mock import MockerFixture

from isar.config.settings import settings
from isar.models.events import EmptyMessage, Event, RobotAsyncEvents
from isar.robot.robot_battery import RobotBatteryThread
from isar.robot.robot_status import RobotStatusThread
from robot_interface.models.exceptions.robot_exceptions import (
    ErrorReason,
    RobotException,
)
from robot_interface.models.mission.status import RobotStatus
from tests.test_mocks.robot_interface import StubRobot


class _SyncSignalExit(ThreadEvent):

    def __init__(
        self, polls: int, on_after_poll: Callable[[], None] | None = None
    ) -> None:
        super().__init__()
        self._polls = polls
        self._remaining = polls
        self._on_after_poll = on_after_poll

    def wait(self, timeout: float | None = None) -> bool:
        if self._remaining < self._polls and self._on_after_poll is not None:
            self._on_after_poll()
        if self._remaining <= 0:
            return True
        self._remaining -= 1
        return False


def _run_battery_polling(
    readings: Iterable[float | None | Exception],
    mocker: MockerFixture,
) -> list[tuple[bool, bool]]:
    mocker.patch.object(settings, "ROBOT_API_BATTERY_POLL_INTERVAL", 0.0)
    mocker.patch.object(settings, "ROBOT_MISSION_BATTERY_START_THRESHOLD", 25.0)
    mocker.patch.object(settings, "ROBOT_BATTERY_RECHARGE_THRESHOLD", 80.0)

    readings_list = list(readings)
    iterator = iter(readings_list)

    def next_battery_level() -> float | None:
        value = next(iterator)
        if isinstance(value, Exception):
            raise value
        return value

    robot = StubRobot()
    mocker.patch.object(robot, "get_battery_level", side_effect=next_battery_level)

    below_event: Event[EmptyMessage] = Event("battery_below_mission_threshold")
    above_event: Event[EmptyMessage] = Event("battery_above_recharge_threshold")
    snapshots: list[tuple[bool, bool]] = []

    signal_exit = _SyncSignalExit(
        polls=len(readings_list),
        on_after_poll=lambda: snapshots.append(
            (below_event.has_event(), above_event.has_event())
        ),
    )

    thread = RobotBatteryThread(
        robot=robot,
        signal_exit=signal_exit,
        battery_below_mission_threshold_event=below_event,
        battery_above_recharge_threshold_event=above_event,
    )
    thread.run()
    return snapshots


def test_battery_thread_triggers_and_clears_mission_start_threshold(
    mocker: MockerFixture,
) -> None:
    snapshots = _run_battery_polling([20.0, 15.0, 30.0], mocker)

    assert snapshots == [
        (True, False),
        (True, False),
        (False, False),
    ]


def test_battery_thread_triggers_and_clears_recharge_threshold(
    mocker: MockerFixture,
) -> None:
    snapshots = _run_battery_polling([70.0, 80.0, 79.9], mocker)

    assert snapshots == [
        (False, False),
        (False, True),
        (False, False),
    ]


def test_battery_thread_ignores_none_without_resetting_last_value(
    mocker: MockerFixture,
) -> None:
    snapshots = _run_battery_polling([20.0, None, 30.0], mocker)

    assert snapshots == [
        (True, False),
        (True, False),
        (False, False),
    ]


def test_battery_thread_recovers_after_robot_exception(
    mocker: MockerFixture,
) -> None:
    error = RobotException(
        ErrorReason.RobotCommunicationException, "battery read failed"
    )
    snapshots = _run_battery_polling([error, 10.0], mocker)

    assert snapshots == [
        (False, False),
        (True, False),
    ]


def test_status_thread_publishes_changes_without_duplicates(
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(settings, "ROBOT_API_STATUS_POLL_INTERVAL", 0.0)
    statuses = [RobotStatus.Home, RobotStatus.Home, RobotStatus.Busy]
    robot = StubRobot()
    mocker.patch.object(robot, "robot_status", side_effect=statuses)

    async_events = RobotAsyncEvents()
    trigger_spy = mocker.spy(async_events.robot_status_update, "trigger_event")
    observed: list[tuple[RobotStatus | None, int]] = []

    signal_exit = _SyncSignalExit(
        polls=len(statuses),
        on_after_poll=lambda: observed.append(
            (async_events.robot_status_update.check(), trigger_spy.call_count)
        ),
    )

    thread = RobotStatusThread(
        robot=robot,
        signal_exit=signal_exit,
        robot_async_events=async_events,
    )
    thread.run()

    assert observed == [
        (RobotStatus.Home, 1),
        (RobotStatus.Home, 1),
        (RobotStatus.Busy, 2),
    ]


def test_status_thread_recovers_after_robot_exception(
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(settings, "ROBOT_API_STATUS_POLL_INTERVAL", 0.0)
    error = RobotException(
        ErrorReason.RobotCommunicationException, "status read failed"
    )
    robot = StubRobot()
    mocker.patch.object(
        robot, "robot_status", side_effect=[error, RobotStatus.Available]
    )

    async_events = RobotAsyncEvents()
    observed: list[RobotStatus | None] = []

    signal_exit = _SyncSignalExit(
        polls=2,
        on_after_poll=lambda: observed.append(async_events.robot_status_update.check()),
    )

    thread = RobotStatusThread(
        robot=robot,
        signal_exit=signal_exit,
        robot_async_events=async_events,
    )
    thread.run()

    assert observed == [None, RobotStatus.Available]
