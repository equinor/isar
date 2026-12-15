import logging
from copy import deepcopy
from http import HTTPStatus
from typing import TypeVar

from fastapi import HTTPException

from isar.apis.models.models import ControlMissionResponse
from isar.config.settings import settings
from isar.models.events import (
    APIEvent,
    APIRequests,
    EmptyMessage,
    EventConflictError,
    Events,
    EventTimeoutError,
)
from isar.state_machine.state_machine import StateMachine
from robot_interface.models.mission.mission import Mission
from robot_interface.models.mission.polygon import Polygon

T1 = TypeVar("T1")
T2 = TypeVar("T2")

REQUEST_TRIGGER_TIMEOUT = 1


class SchedulingUtilities:
    """
    Contains utility functions for scheduling missions from the API. The class handles
    required thread communication through queues to the state machine.
    """

    def __init__(
        self,
        events: Events,
        state_machine: StateMachine,
    ):
        self.api_events: APIRequests = events.api_requests
        self.state_machine: StateMachine = state_machine
        self.logger = logging.getLogger("api")

    def verify_robot_capable_of_mission(
        self, mission: Mission, robot_capabilities: list[str]
    ) -> bool:
        """Verify that the robot is capable of performing this mission

        Raises
        ------
        HTTPException 400 Bad request
            If the robot is not capable of performing mission
        """
        required_capabilities = (
            {"stored_mission"}
            if mission.robot_mission_id is not None
            else {task.type for task in mission.tasks}
        )
        missing_capabilities = required_capabilities.difference(robot_capabilities)

        if missing_capabilities:
            error_message = (
                f"Bad Request - Robot is not capable of performing mission."
                f" Missing functionalities: {missing_capabilities}."
            )
            self.logger.error(error_message)
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail=error_message,
            )

        return True

    def log_mission_overview(self, mission: Mission) -> None:
        """Log an overview of the tasks in a mission"""
        log_statements: list[str] = []
        for task in mission.tasks:
            log_statements.append(
                f"{type(task).__name__:<20} {str(task.id)[:8]:<32} -- {task.status}"
            )
        log_statement: str = "\n".join(log_statements)

        self.logger.info("Scheduled mission:\n%s", log_statement)

    def schedule_mission(
        self,
        mission: Mission,
    ) -> None:
        """Schedule mission

        Raises
        ------
        HTTTPException 408 Request timeout
            If there is a timeout while communicating with the state machine
        HTTPException 409 Conflict
            If the state machine is not ready to receive a mission
        HTTPException 500 Internal Server Error
            If there is an unexpected error while sending the mission to the state machine
        """
        try:
            self.logger.info(
                "Requesting to schedule mission:\n"
                f"  Mission ID: {mission.id}\n"
                f"  Mission Name: {mission.name}\n"
                f"  Number of Tasks: {len(mission.tasks)}"
            )
            mission_schedule_response = self._send_command(
                deepcopy(mission),
                self.api_events.schedule_mission,
            )
            if not mission_schedule_response.success:
                self.logger.warning(
                    f"Mission failed to schedule - {mission_schedule_response.failure_reason}"
                )
                raise HTTPException(
                    status_code=HTTPStatus.CONFLICT,
                    detail=mission_schedule_response.failure_reason,
                )
        except EventConflictError:
            error_message = "Previous mission request is still being processed"
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        except EventTimeoutError:
            error_message = (
                "State machine has entered a state which cannot schedule a mission"
            )
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        self.log_mission_overview(mission)
        self.logger.info("OK - Mission schedule successfully initiated")

    def delete_scheduled_mission(
        self,
        mission_id: str,
    ) -> None:
        """Delete a scheduled mission

        Raises
        ------
        HTTPException 408 Request timeout
            If there is a timeout while communicating with the state machine
        HTTPException 409 Conflict
            If the state machine is not ready to receive a mission
        HTTPException 500 Internal Server Error
            If there is an unexpected error while sending the mission to the state machine
        """
        try:
            self.logger.info(
                "Requesting to delete scheduled mission:\n"
                f"  Mission ID: {mission_id}\n"
            )
            response = self._send_command(
                mission_id,
                self.api_events.delete_queued_mission,
            )
        except EventConflictError:
            error_message = (
                "Previous delete queued mission request is still being processed"
            )
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        except EventTimeoutError:
            error_message = "State machine took too long to respond to delete queued mission request"
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)

        if not response.success:
            error_message = (
                f"Failed to delete queued mission - {response.failure_reason}"
            )
            self.logger.warning(error_message)
            if response.failure_reason == "Mission not found in queue":
                raise HTTPException(
                    status_code=HTTPStatus.NOT_FOUND, detail=error_message
                )
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        self.logger.info("OK - Queued mission successfully deleted")

    def return_home(
        self,
    ) -> None:
        """Start return home mission

        Raises
        ------
        HTTPException 408 Request timeout
            If there is a timeout while communicating with the state machine
        HTTPException 409 Conflict
            If the state machine is not ready to receive a return home mission
        HTTPException 500 Internal Server Error
            If there is an unexpected error while sending the return home command
        """
        try:
            self._send_command(
                EmptyMessage(),
                self.api_events.return_home,
            )
        except EventConflictError:
            error_message = "Previous return home request is still being processed"
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        except EventTimeoutError:
            error_message = "State machine has entered a state which cannot start a return home mission"
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        self.logger.info("OK - Return home mission start successfully initiated")

    def pause_mission(self) -> ControlMissionResponse:
        """Pause mission

        Raises
        ------
        HTTTPException 408 Request timeout
            If there is a timeout while communicating with the state machine
        HTTPException 409 Conflict
            If the state machine is not in a state which can pause a mission
        """
        try:
            response = self._send_command(EmptyMessage(), self.api_events.pause_mission)
            if not response.success:
                self.logger.warning(
                    f"Mission failed to pause - {response.failure_reason}"
                )
                raise HTTPException(
                    status_code=HTTPStatus.CONFLICT,
                    detail=response.failure_reason,
                )
            self.logger.info("OK - Pause mission successfully initiated")
            return response
        except EventConflictError:
            error_message = "Previous pause mission request is still being processed"
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        except EventTimeoutError:
            error_message = (
                "State machine has entered a state which cannot pause a mission"
            )
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)

    def resume_mission(self) -> ControlMissionResponse:
        """Resume mission

        Raises
        ------
        HTTTPException 408 Request timeout
            If there is a timeout while communicating with the state machine
        HTTPException 409 Conflict
            If the state machine is not in a state which can resume a mission
        HTTPException 500 Internal Server Error
            If there is an unexpected error while resuming the mission
        """
        try:
            response = self._send_command(
                EmptyMessage(), self.api_events.resume_mission
            )
            self.logger.info("OK - Resume mission successfully initiated")
            return response
        except EventConflictError:
            error_message = "Previous resume mission request is still being processed"
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        except EventTimeoutError:
            error_message = "Internal Server Error - Failed to resume mission"
            self.logger.error(error_message)
            raise HTTPException(
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR, detail=error_message
            )

    def stop_mission(self) -> ControlMissionResponse:
        """Stop mission

        Raises
        ------
        HTTPException 503 Service Unavailable
            The request was understood, but attempting to stop the mission failed
        HTTPException 408 Request timeout
            If there is a timeout while communicating with the state machine
        HTTPException 409 Conflict
            If the state machine is not in a state which can stop a mission
        HTTPException 500 Internal Server Error
            If there is an unexpected error while stopping the mission
        """
        try:
            stop_mission_response: ControlMissionResponse = self._send_command(
                EmptyMessage(), self.api_events.stop_mission
            )

            if not stop_mission_response.success:
                error_message = (
                    f"Failed to stop mission: {stop_mission_response.failure_reason}"
                )
                self.logger.error(error_message)
                raise HTTPException(
                    status_code=HTTPStatus.SERVICE_UNAVAILABLE, detail=error_message
                )
        except EventConflictError:
            error_message = "Previous stop mission request is still being processed"
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        except EventTimeoutError:
            error_message = (
                "State machine has entered a state which cannot stop a mission"
            )
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        except HTTPException:
            raise
        self.logger.info("OK - Stop mission successfully initiated")
        return stop_mission_response

    def release_intervention_needed(self) -> None:
        """Release intervention needed state

        Raises
        ------
        HTTPException 409 Conflict
            If the state machine is not in intervention needed state
        HTTPException 408 Request timeout
            If there is a timeout while communicating with the state machine
        HTTPException 500 Internal Server Error
            If the intervention needed state could not be released
        """
        try:
            self._send_command(
                EmptyMessage(), self.api_events.release_intervention_needed
            )
            self.logger.info("OK - Intervention needed state released")
        except EventConflictError:
            error_message = (
                "Previous release intervention needed request is still being processed"
            )
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        except EventTimeoutError:
            error_message = "Cannot release intervention needed as it is not in intervention needed state"
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)

    def lock_down_robot(self) -> None:
        """Lock down robot

        Raises
        ------
        HTTPException 409 Conflict
            If the state machine is not in a state which can be locked down
        HTTPException 500 Internal Server Error
            If the robot could not be locked down
        """
        try:
            self._send_command(EmptyMessage(), self.api_events.send_to_lockdown)
            self.logger.info("OK - Robot sent into lockdown")
        except EventConflictError:
            error_message = "Previous lockdown request is still being processed"
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        except EventTimeoutError:
            error_message = "Cannot send robot to lockdown as it is already in lockdown"
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)

    def release_robot_lockdown(self) -> None:
        """Release robot from lockdown

        Raises
        ------
        HTTPException 409 Conflict
            If the state machine is not in lockdown
        HTTPException 500 Internal Server Error
            If the robot could not be released from lockdown
        """
        try:
            self._send_command(EmptyMessage(), self.api_events.release_from_lockdown)
            self.logger.info("OK - Robot released form lockdown")
        except EventConflictError:
            error_message = (
                "Previous release robot from lockdown request is still being processed"
            )
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        except EventTimeoutError:
            error_message = (
                "Cannot release robot from lockdown as it is not in lockdown"
            )
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)

    def set_maintenance_mode(self) -> None:
        """Set maintenance mode"""
        try:
            response: ControlMissionResponse = self._send_command(
                EmptyMessage(), self.api_events.set_maintenance_mode
            )
            if response.failure_reason is not None:
                self.logger.warning(response.failure_reason)
                raise HTTPException(
                    status_code=HTTPStatus.CONFLICT,
                    detail="Conflict attempting to set maintenance mode",
                )
            self.logger.info("OK - Robot sent into maintenance mode")
        except EventConflictError:
            error_message = "Previous maintenance request is still being processed"
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        except EventTimeoutError:
            error_message = (
                "Cannot send robot to maintenance as it is already in maintenance"
            )
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)

    def release_maintenance_mode(self) -> None:
        """Release robot from maintenance mode"""
        try:
            self._send_command(
                EmptyMessage(), self.api_events.release_from_maintenance_mode
            )
            self.logger.info("OK - Robot released form maintenance mode")
        except EventConflictError:
            error_message = "Previous release robot from maintenance request is still being processed"
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        except EventTimeoutError:
            error_message = (
                "Cannot release robot from maintenance as it is not in maintenance"
            )
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)

    def update_exclusion_polygons(self, polygons: list[Polygon]) -> None:
        try:
            self._send_command(polygons, self.api_events.update_exclusion_polygons)
            self.logger.info("OK - Exclusion polygons updated")
        except EventConflictError:
            error_message = (
                "Previous update exclusion polygons request is still being processed"
            )
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)
        except EventTimeoutError:
            error_message = (
                "Cannot update exclusion polygons as the robot is not in a valid state"
            )
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)

    def _verify_valid_state(self, api_event: APIEvent) -> None:
        if (
            not api_event.prioritized
            and not self.state_machine.current_state_handles_event(api_event.request)
        ):
            error_message = (
                "Conflict - Robot is not in a state where it can handle the request"
            )
            self.logger.warning(error_message)
            raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=error_message)

    def _send_command(self, input: T1, api_event: APIEvent[T1, T2]) -> T2:
        if not (
            api_event.lock.acquire(blocking=True, timeout=settings.API_LOCK_TIMEOUT)
            if api_event.prioritized
            else api_event.lock.acquire(blocking=False)
        ):
            raise EventConflictError

        try:
            self._verify_valid_state(api_event)

            if api_event.request.has_event():
                self.logger.error(
                    "API request already had pending request before sending request"
                )

            if api_event.response.has_event():
                self.logger.error(
                    "API request already had response before sending request"
                )

            api_event.trigger_request(input, timeout=REQUEST_TRIGGER_TIMEOUT)
            return api_event.response.consume_event(timeout=settings.QUEUE_TIMEOUT)
        except EventTimeoutError:
            self.logger.error(
                "Queue timed out - No output received for command to state machine"
            )
            raise
        finally:
            api_event.request.clear_event()
            api_event.response.clear_event()
            api_event.lock.release()
