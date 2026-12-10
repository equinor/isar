import asyncio
import logging
from threading import Event as ThreadEvent
from uuid import uuid4

from isar.config.settings import settings
from isar.models.events import (
    AbortedMission,
    EmptyMessage,
    Event,
    Events,
    MissionCompleted,
    MissionCompletedStatus,
    RobotActionRequests,
    RobotAsyncEvents,
)
from isar.models.mqtt_queue import MQTTQueue
from isar.robot.robot_battery import RobotBatteryThread
from isar.robot.robot_monitor_mission import (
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
from robot_interface.models.mission.polygon import Polygon
from robot_interface.models.mission.status import MissionStatus
from robot_interface.models.mission.task import InspectionTask
from robot_interface.robot_interface import RobotInterface


class RobotService:
    def __init__(
        self,
        events: Events,
        robot: RobotInterface,
        mqtt_queue: MQTTQueue,
    ) -> None:
        self.logger = logging.getLogger("robot_service")
        self.action_requests: RobotActionRequests = events.action_requests
        self.robot_async_events: RobotAsyncEvents = events.robot_async_events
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
        if self.mission_recorder is not None:
            try:
                self.mission_recorder.start(mission_id, mission_name)
                self.recording_mission_id = mission_id
            except Exception as error:  # noqa: BLE001
                self.logger.warning("Recording start failed (%s)", type(error).__name__)

    def _stop_recording(self, mission_id: str, interrupted: bool = False) -> None:
        if self.mission_recorder is not None:
            try:
                self.mission_recorder.stop(mission_id, interrupted)
            except Exception as error:  # noqa: BLE001
                self.logger.warning("Recording stop failed (%s)", type(error).__name__)
        if self.recording_mission_id == mission_id:
            self.recording_mission_id = None

    def stop(self) -> None:
        self.signal_exit.set()
        if self.status_thread is not None and self.status_thread.is_alive():
            self.status_thread.join()
        if self.battery_thread is not None and self.battery_thread.is_alive():
            self.battery_thread.join()
        self.status_thread = None
        self.battery_thread = None

    def _start_return_home_handler(self, mission_id: str) -> bool:
        error_message: ErrorMessage | None = robot_return_home(
            self.signal_exit, self.robot, self.logger, mission_id
        )

        if (
            error_message
            and error_message.error_reason == ErrorReason.RobotAlreadyHomeException
        ):
            self.logger.info("Did not start return home, since robot was already home")
            self.action_requests.return_home.trigger_success_response(EmptyMessage())
            return False
        elif error_message:
            error_message.error_description = (
                f"Failed to initiate due to: {error_message.error_description}"
            )
            self.logger.warning(f"Failed to return home mission. {error_message}")
            self.action_requests.return_home.trigger_failure_response(error_message)
            return False
        self.logger.info("Received confirmation that return home mission has started")
        self._start_recording(mission_id, "Return home")
        return True

    def _start_mission_handler(self, mission: Mission) -> bool:
        error_message: ErrorMessage | None = robot_start_mission(
            self.signal_exit, self.robot, self.logger, mission
        )

        if error_message:
            error_message.error_description = (
                f"Failed to initiate due to: {error_message.error_description}"
            )
            self.logger.warning(f"Failed to start mission. {error_message}")
            self.action_requests.execute_mission.trigger_failure_response(error_message)
            return False
        self.logger.info("Received confirmation that mission has started")
        self._start_recording(mission.id, mission.name)
        return True

    async def _stop_mission_handler(
        self,
        monitor_mission_task: asyncio.Task[AbortedMission | None] | None,
        monitoring_mission: Mission | None = None,
    ) -> bool:
        error_message: ErrorMessage | None = robot_stop_mission(
            self.signal_exit, self.robot, self.logger
        )

        if error_message:
            self.logger.warning(f"Failed to stop mission. {error_message}")
            self.action_requests.stop_mission.trigger_failure_response(EmptyMessage())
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

    def _pause_mission_handler(self) -> None:
        error_message: ErrorMessage | None = robot_pause_mission(
            self.signal_exit, self.robot, self.logger
        )

        if error_message:
            self.logger.warning(f"Failed to pause mission. {error_message}")
            self.action_requests.pause_mission.trigger_failure_response(EmptyMessage())
        else:
            self.action_requests.pause_mission.trigger_success_response(EmptyMessage())

    def _resume_mission_handler(self) -> None:
        error_message: ErrorMessage | None = robot_resume_mission(
            self.signal_exit, self.robot, self.logger
        )

        if error_message:
            self.logger.warning(f"Failed to resume mission. {error_message}")
            self.action_requests.resume_mission.trigger_failure_response(EmptyMessage())
        else:
            self.action_requests.resume_mission.trigger_success_response(EmptyMessage())

    def _update_exclusion_polygons(self, polygons: list[Polygon]) -> None:
        error_message: ErrorMessage | None = robot_update_exclusion_polygons(
            self.signal_exit, self.robot, self.logger, polygons
        )

        if error_message:
            self.logger.warning(f"Failed to update exclusion polygons. {error_message}")
            self.action_requests.update_exclusion_polygons.trigger_failure_response(
                EmptyMessage()
            )
        else:
            self.action_requests.update_exclusion_polygons.trigger_success_response(
                EmptyMessage()
            )

    async def _monitor_return_home_handler(self, mission_id: str) -> None:
        error_message: ErrorMessage | None = None
        try:
            error_message, is_aborted = await robot_monitor_return_home_mission(
                mission_id, self.robot
            )

            if is_aborted:
                return

            self._stop_recording(mission_id, error_message is not None)

            if error_message is not None:
                self.logger.warning(
                    f"Error monitoring return home mission. {error_message}"
                )
                self.action_requests.return_home.trigger_failure_response(error_message)
            else:
                self.action_requests.return_home.trigger_success_response(
                    EmptyMessage()
                )
        except asyncio.CancelledError:
            pass

    async def _monitor_mission_handler(self, mission: Mission) -> AbortedMission:
        try:
            error_message, is_aborted = await robot_monitor_mission(
                mission,
                self.robot,
                lambda task: self.upload_task_event.trigger_event((task, mission)),
                self.mqtt_queue,
            )

            if is_aborted:
                return mission

            self._stop_recording(mission.id, error_message is not None)

            if error_message is not None:
                self.logger.warning(f"Error monitoring mission. {error_message}")
                self.action_requests.execute_mission.trigger_failure_response(
                    error_message
                )
            elif mission.tasks and mission.is_failed():
                self.action_requests.execute_mission.trigger_failure_response(
                    ErrorMessage(
                        ErrorReason.RobotActionException, "All the tasks failed"
                    )
                )
            else:
                self.action_requests.execute_mission.trigger_success_response(
                    EmptyMessage()
                )
        except asyncio.CancelledError:
            pass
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
                if self._start_return_home_handler(return_home_mission_id):
                    await self._await_monitor_task(monitor_mission_task)
                    monitor_mission_task = asyncio.create_task(
                        self._monitor_return_home_handler(return_home_mission_id)
                    )
                    monitoring_mission = None

            start_mission_request = (
                self.action_requests.execute_mission.request.consume_event()
            )
            if start_mission_request:
                success = self._start_mission_handler(start_mission_request)
                if success:
                    monitoring_mission = start_mission_request
                    await self._await_monitor_task(monitor_mission_task)
                    monitor_mission_task = asyncio.create_task(
                        self._monitor_mission_handler(start_mission_request)
                    )

            if self.action_requests.pause_mission.request.consume_event():
                self._pause_mission_handler()

            if self.action_requests.resume_mission.request.consume_event():
                self._resume_mission_handler()

            update_exclusion_polygons_request = (
                self.action_requests.update_exclusion_polygons.request.consume_event()
            )
            if update_exclusion_polygons_request is not None:
                self._update_exclusion_polygons(update_exclusion_polygons_request)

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

            await asyncio.sleep(0.01)

    def run(self) -> None:
        self._register_status_threads()
        asyncio.run(self._run_main_event_loop())
