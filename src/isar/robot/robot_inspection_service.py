import logging
from collections.abc import Callable
from threading import Event as ThreadEvent
from threading import Thread
from typing import ParamSpec

from isar.config.settings import settings
from isar.models.events import Event, EventConflictError, Events, EventTimeoutError
from isar.storage.uploader import Uploader
from robot_interface.models.exceptions.robot_exceptions import (
    RobotException,
    RobotRetrieveInspectionException,
)
from robot_interface.models.inspection.inspection import Inspection
from robot_interface.models.mission.mission import Mission
from robot_interface.models.mission.task import InspectionTask
from robot_interface.robot_interface import RobotInterface

P = ParamSpec("P")


class FunctionThread(Thread):
    def __init__(
        self, handler_function: Callable[P, None], *args: P.args, **kwargs: P.kwargs
    ):
        self.handler_function = lambda: handler_function(*args, **kwargs)
        Thread.__init__(self, name=f"Function thread - {handler_function.__name__}")
        self.start()

    def run(self) -> None:
        self.handler_function()


def fetch_and_upload_inspection(
    get_inspection_function: Callable[[InspectionTask], list[Inspection]],
    logger: logging.Logger,
    upload_function: Callable[[Inspection, Mission], None],
    task: InspectionTask,
    mission: Mission,
) -> None:
    try:
        inspections: list[Inspection] = get_inspection_function(task)
        for inspection in inspections:
            if task.id != inspection.id:
                logger.warning(
                    f"The id of task ({task.id}) "
                    f"and result ({inspection.id}) is not matching. "
                    f"This may lead to confusions when accessing the inspection later"
                )

    except (RobotRetrieveInspectionException, RobotException) as e:
        logger.error(f"Failed to retrieve inspections because: {e.error_description}")
        return

    if not inspections:
        logger.error(f"No inspection result data retrieved for task {str(task.id)[:8]}")
        return

    for inspection in inspections:
        inspection.metadata.tag_id = task.tag_id
        inspection.metadata.analysis_types = task.analysis_types

        upload_function(inspection, mission)


class RobotInspectionService:
    def __init__(
        self,
        events: Events,
        robot: RobotInterface,
        uploader: Uploader,
    ) -> None:
        self.logger = logging.getLogger("uploader")
        self.upload_task_event: Event[tuple[InspectionTask, Mission]] = (
            events.upload_task_event
        )
        self.upload_inspection_event: Event[tuple[Inspection, Mission]] = (
            events.upload_inspection_event
        )
        self.uploader: Uploader = uploader
        self.robot: RobotInterface = robot
        self.upload_inspection_threads: list[FunctionThread] = []
        self.signal_exit: ThreadEvent = ThreadEvent()
        self.inspection_callback_thread: Thread | None = None
        self.inspection_callback_function: (
            Callable[[Inspection, Mission], None] | None
        ) = None

    def stop(self) -> None:
        self.signal_exit.set()
        for thread in self.upload_inspection_threads:
            if thread.is_alive():
                thread.join()
        self.upload_inspection_threads = []

    def _prune_upload_thread_list(self) -> None:
        if len(self.upload_inspection_threads) > 0:
            self.upload_inspection_threads[:] = [
                thread for thread in self.upload_inspection_threads if thread.is_alive()
            ]

    def _restart_inspection_thread_if_stopped(self) -> None:
        if (
            self.inspection_callback_thread is not None
            and not self.inspection_callback_thread.is_alive()
        ):
            self.logger.warning("Inspection callback thread died - restarting")
            self.inspection_callback_thread.join()
            if self.inspection_callback_function is None:
                self.inspection_callback_thread = None
                return
            try:
                self.register_and_monitor_inspection_callback(
                    self.inspection_callback_function
                )
            except RuntimeError as e:
                self.logger.error(f"Could not restart inspection callback thread: {e}")

    def register_and_monitor_inspection_callback(
        self,
        callback_function: Callable[[Inspection, Mission], None],
    ) -> None:
        self.inspection_callback_function = callback_function

        self.inspection_callback_thread = self.robot.register_inspection_callback(
            callback_function
        )
        if self.inspection_callback_thread is not None:
            self.inspection_callback_thread.start()
            self.logger.info("Inspection callback thread started and will be monitored")

    def run(self) -> None:
        try:
            while not self.signal_exit.wait(0.01):
                while (
                    upload_task_request := self.upload_task_event.consume_event()
                ) is not None:
                    self.upload_inspection_threads.append(
                        FunctionThread(
                            fetch_and_upload_inspection,
                            self.robot.get_inspections,
                            self.logger,
                            self.uploader.upload_inspection,
                            upload_task_request[0],
                            upload_task_request[1],
                        )
                    )

                upload_inspection_request: tuple[Inspection, Mission] | None = (
                    self.upload_inspection_event.consume_event()
                )

                if upload_inspection_request is not None:
                    self.upload_inspection_threads.append(
                        FunctionThread(
                            self.uploader.upload_inspection,
                            upload_inspection_request[0],
                            upload_inspection_request[1],
                        )
                    )

                self._prune_upload_thread_list()

                if settings.UPLOAD_INSPECTIONS_ASYNC:
                    self._restart_inspection_thread_if_stopped()
        except (EventTimeoutError, EventConflictError) as e:
            self.logger.error(f"An error occurred with the event queue: {e!s}")
        self.logger.info("Exiting robot inspection service")
