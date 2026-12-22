import asyncio
import logging
from collections.abc import Awaitable, Callable
from threading import Event as ThreadEvent
from typing import Any
from uuid import uuid4

from isar.config.settings import settings
from isar.models.events import (
    AbortedMission,
    AsyncEvents,
    EmptyMessage,
    Event,
    Events,
    MissionCompleted,
    MissionCompletedStatus,
    RobotActionEvent,
    RobotActionRequests,
)
from isar.models.mqtt_queue import MQTTQueue
from isar.robot.robot_battery import RobotBatteryThread
from isar.robot.robot_monitor_mission import (
    MissionMonitorResult,
    robot_monitor_mission,
    robot_monitor_return_home_mission,
)
from isar.robot.robot_pause_mission import robot_pause_mission
from isar.robot.robot_resume_mission import robot_resume_mission
from isar.robot.robot_return_home import robot_return_home
from isar.robot.robot_start_mission import robot_start_mission
from isar.robot.robot_status import RobotStatusThread
from isar.robot.robot_stop_mission import robot_stop_mission
from isar.robot.robot_update_exclusion_polygons import robot_update_exclusion_polygons
from isar.storage.recording_publisher import BlobRecordingPublisher
from robot_interface.mission_recording import MissionRecorder
from robot_interface.models.exceptions.robot_exceptions import ErrorMessage, ErrorReason
from robot_interface.models.mission.mission import Mission
from robot_interface.models.mission.status import MissionStatus
from robot_interface.models.mission.task import InspectionTask
from robot_interface.robot_interface import RobotInterface

type RobotAction[*Ts] = Callable[
    [ThreadEvent, RobotInterface, logging.Logger, *Ts], ErrorMessage | None
]

EVENT_LOOP_SLEEP_TIME = 0.01


class RobotService:
    def __init__(
        self,
        events: Events,
        robot: RobotInterface,
        mqtt_queue: MQTTQueue,
    ) -> None:
        self.logger = logging.getLogger("robot_service")
        self.action_requests: RobotActionRequests = events.action_requests
        self.robot_async_events: AsyncEvents = events.async_events
        self.mqtt_queue: MQTTQueue = mqtt_queue
        self.upload_task_event: Event[tuple[InspectionTask, Mission]] = (
            events.upload_task_event
        )
        self.robot: RobotInterface = robot
        self.battery_thread: RobotBatteryThread | None = None
        self.status_thread: RobotStatusThread | None = None
        self.signal_exit: ThreadEvent = ThreadEvent()
        self.mission_recorder: MissionRecorder | None = None
        self.recording_mission_id: str | None = None
        if settings.RECORDING_ENABLED:
            try:
                self.mission_recorder = robot.get_mission_recorder(
                    publisher=BlobRecordingPublisher(robot.isar_id, mqtt_queue)
                )
            except Exception as error:  # noqa: BLE001
                self.logger.warning("Recording unavailable (%s)", type(error).__name__)

    def _start_recording(self, mission_id: str, mission_name: str) -> None:
        if self.mission_recorder is None:
            return
        try:
            self.mission_recorder.start(mission_id, mission_name)
            self.recording_mission_id = mission_id
        except Exception as error:  # noqa: BLE001
            self.logger.warning("Recording start failed (%s)", type(error).__name__)

    def _stop_recording(self, mission_id: str, interrupted: bool = False) -> None:
        if self.recording_mission_id == mission_id:
            self.recording_mission_id = None
        if self.mission_recorder is None:
            return
        try:
            self.mission_recorder.stop(mission_id, interrupted)
        except Exception as error:  # noqa: BLE001
            self.logger.warning("Recording stop failed (%s)", type(error).__name__)

    def stop(self) -> None:
        self.signal_exit.set()
        if self.status_thread is not None and self.status_thread.is_alive():
            self.status_thread.join()
        if self.battery_thread is not None and self.battery_thread.is_alive():
            self.battery_thread.join()
        self.status_thread = None
        self.battery_thread = None

    def _handle_robot_action[*Ts](
        self,
        action: RobotAction[*Ts],
        action_event: RobotActionEvent[Any, Any, ErrorMessage],
        *args: *Ts,
        send_success_response: bool = True,
    ) -> bool:
        error_message = action(self.signal_exit, self.robot, self.logger, *args)

        if error_message:
            self.logger.warning(f"Failed to {action_event.name}. {error_message}")
            action_event.trigger_failure_response(error_message)
            return False

        if send_success_response:
            action_event.trigger_success_response(EmptyMessage())
        return True

    async def _stop_mission_handler(
        self,
        monitor_mission_task: asyncio.Task[AbortedMission | None] | None,
        monitoring_mission: Mission | None = None,
    ) -> bool:
        if not self._handle_robot_action(
            robot_stop_mission,
            self.action_requests.stop_mission,
            send_success_response=False,
        ):
            return False

        if self.recording_mission_id:
            self._stop_recording(self.recording_mission_id)

        aborted_mission: AbortedMission | None = monitoring_mission
        if monitor_mission_task is not None:
            if not monitor_mission_task.done():
                monitor_mission_task.cancel()
            try:
                aborted_mission = await monitor_mission_task
            except asyncio.CancelledError:
                aborted_mission = monitoring_mission

        if aborted_mission is None:  # Return home missions
            self.action_requests.stop_mission.trigger_success_response(
                MissionCompleted(MissionStatus.Cancelled)
            )
            return True

        response: AbortedMission | MissionCompleted
        if not aborted_mission.tasks:
            response = aborted_mission
        elif unfinished_tasks := aborted_mission._get_unfinished_tasks():
            response = AbortedMission(
                id=aborted_mission.id,
                name=aborted_mission.name,
                tasks=unfinished_tasks,
            )
        else:
            completed_status: MissionCompletedStatus = (
                MissionStatus.Successful
                if aborted_mission.is_successful()
                else (
                    MissionStatus.Failed
                    if aborted_mission.is_failed()
                    else MissionStatus.Cancelled
                )
            )
            response = MissionCompleted(completed_status)
        self.action_requests.stop_mission.trigger_success_response(response)
        return True

    async def _run_mission_monitor(
        self,
        mission_id: str,
        monitor: Awaitable[MissionMonitorResult],
        action_event: RobotActionEvent[Any, EmptyMessage, ErrorMessage],
        mission: Mission | None = None,
    ) -> None:
        try:
            error_message, is_aborted = await monitor

            if is_aborted:
                return

            self._stop_recording(mission_id, error_message is not None)

            if error_message is not None:
                self.logger.warning(
                    f"Error monitoring {action_event.name}. {error_message}"
                )
                action_event.trigger_failure_response(error_message)
            elif mission is not None and mission.tasks and mission.is_failed():
                action_event.trigger_failure_response(
                    ErrorMessage(
                        ErrorReason.RobotActionException, "All the tasks failed"
                    )
                )
            else:
                action_event.trigger_success_response(EmptyMessage())
        except asyncio.CancelledError:
            pass

    async def _monitor_return_home_handler(self, mission_id: str) -> None:
        await self._run_mission_monitor(
            mission_id=mission_id,
            monitor=robot_monitor_return_home_mission(mission_id, self.robot),
            action_event=self.action_requests.return_home,
        )

    async def _monitor_mission_handler(self, mission: Mission) -> AbortedMission:
        await self._run_mission_monitor(
            mission_id=mission.id,
            monitor=robot_monitor_mission(
                mission,
                self.robot,
                lambda task: self.upload_task_event.trigger_event((task, mission)),
                self.mqtt_queue,
            ),
            action_event=self.action_requests.execute_mission,
            mission=mission,
        )
        return mission

    def _register_status_threads(self) -> None:
        self.status_thread = RobotStatusThread(
            robot=self.robot,
            signal_exit=self.signal_exit,
            robot_async_events=self.robot_async_events,
        )
        self.status_thread.start()

        self.battery_thread = RobotBatteryThread(
            self.robot,
            self.signal_exit,
            self.robot_async_events.battery_below_mission_threshold,
            self.robot_async_events.battery_above_recharge_threshold,
        )
        self.battery_thread.start()

    async def _await_monitor_task(
        self, monitor_mission_task: asyncio.Task[AbortedMission | None] | None
    ) -> None:
        if monitor_mission_task is not None:
            try:
                await monitor_mission_task
            except asyncio.CancelledError:  # This is not expected
                self.logger.warning(
                    "Mission monitor task was cancelled outside stop mission handler"
                )

    async def _run_main_event_loop(self) -> None:
        monitor_mission_task: asyncio.Task[AbortedMission | None] | None = None
        monitoring_mission: Mission | None = None

        while not self.signal_exit.is_set():
            if self.action_requests.return_home.request.consume_event():
                return_home_mission_id = str(uuid4())
                if self._handle_robot_action(
                    robot_return_home,
                    self.action_requests.return_home,
                    return_home_mission_id,
                    send_success_response=False,
                ):
                    self.logger.info(
                        "Received confirmation that return home mission has started"
                    )
                    self._start_recording(return_home_mission_id, "Return home")
                    await self._await_monitor_task(monitor_mission_task)
                    monitor_mission_task = asyncio.create_task(
                        self._monitor_return_home_handler(return_home_mission_id)
                    )
                    monitoring_mission = None

            if (
                mission := self.action_requests.execute_mission.request.consume_event()
            ) and self._handle_robot_action(
                robot_start_mission,
                self.action_requests.execute_mission,
                mission,
                send_success_response=False,
            ):
                self.logger.info("Received confirmation that mission has started")
                self._start_recording(mission.id, mission.name)
                monitoring_mission = mission
                await self._await_monitor_task(monitor_mission_task)
                monitor_mission_task = asyncio.create_task(
                    self._monitor_mission_handler(mission)
                )

            if self.action_requests.pause_mission.request.consume_event():
                self._handle_robot_action(
                    robot_pause_mission,
                    self.action_requests.pause_mission,
                )

            if self.action_requests.resume_mission.request.consume_event():
                self._handle_robot_action(
                    robot_resume_mission,
                    self.action_requests.resume_mission,
                )

            if (
                polygons := self.action_requests.update_exclusion_polygons.request.consume_event()
            ) is not None:
                self._handle_robot_action(
                    robot_update_exclusion_polygons,
                    self.action_requests.update_exclusion_polygons,
                    polygons,
                )

            if self.action_requests.stop_mission.request.consume_event():
                if monitor_mission_task is None:
                    self.logger.warning(
                        "Tried to stop mission without an active monitor task"
                    )
                if await self._stop_mission_handler(
                    monitor_mission_task, monitoring_mission
                ):
                    monitor_mission_task = None
                    monitoring_mission = None

            await asyncio.sleep(EVENT_LOOP_SLEEP_TIME)

    def run(self) -> None:
        self._register_status_threads()
        asyncio.run(self._run_main_event_loop())
