from collections import deque
from dataclasses import dataclass
from queue import Empty, Full, Queue, ShutDown
from threading import Lock

from isar.apis.models.models import ControlMissionResponse
from isar.models.mqtt_queue import (
    IncomingMissionClaim,
    MissionClaimResponse,
    MissionCompletedStatus,
    MQTTQueue,
    SimpleMissionQueue,
)
from isar.state_machine.states_enum import States
from robot_interface.models.exceptions.event_exceptions import (
    EventConflictError,
    EventTimeoutError,
)
from robot_interface.models.exceptions.robot_exceptions import ErrorMessage
from robot_interface.models.inspection.inspection import Inspection
from robot_interface.models.mission.mission import Mission
from robot_interface.models.mission.polygon import Polygon
from robot_interface.models.mission.status import RobotStatus
from robot_interface.models.mission.task import InspectionTask


class EmptyMessage:
    def __str__(self) -> str:
        return "Empty message"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, EmptyMessage)


@dataclass
class MissionCompleted:
    status: MissionCompletedStatus


AbortedMission = Mission


class Event[T](Queue[T]):
    def __init__(self, name: str, maxsize: int = 1) -> None:
        super().__init__(maxsize=maxsize)
        self.name = name

    def trigger_event(self, data: T, timeout: int | None = None) -> None:
        try:
            # We always want a timeout when blocking for results, so that
            # the thread will never get stuck waiting for a result
            self.put(data, block=timeout is not None, timeout=timeout)
        except Full, ShutDown, ValueError:
            if timeout is not None:
                raise EventTimeoutError
            return

    def consume_event(self, timeout: float | None = None) -> T | None:
        try:
            return self.get(block=timeout is not None, timeout=timeout)
        except Empty:
            if timeout is not None:
                raise EventTimeoutError
            return None
        except ValueError, ShutDown:
            raise EventConflictError

    def clear_event(self) -> bool:
        while True:
            try:
                self.get(block=False)
                return True
            except Empty:
                return False
            except ValueError:
                return False

    def has_event(self) -> bool:
        return (
            self.qsize() != 0
        )  # Queue size is not reliable, but should be sufficient for this case

    def check(self) -> T | None:
        with self.mutex:
            if not self.queue:
                return None
            return self.queue[-1]

    def update(self, item: T) -> None:
        with self.mutex:
            self.queue: deque[T] = deque()
            self.queue.append(item)


class Events:
    def __init__(self) -> None:
        self.api_requests: APIRequests = APIRequests()
        self.action_requests: RobotActionRequests = RobotActionRequests()
        self.async_events: AsyncEvents = AsyncEvents()

        self.upload_inspection_event: Event[tuple[Inspection, Mission]] = Event(
            "uploader", maxsize=10
        )
        self.upload_task_event: Event[tuple[InspectionTask, Mission]] = Event(
            "request_inspection_upload", maxsize=0
        )

        self.mqtt_queue: MQTTQueue = MQTTQueue(maxsize=30)

        self.external_mission_queue_updated: Event[EmptyMessage] = Event(
            "external_mission_queue_updates"
        )
        self.external_mission_queues: dict[str, SimpleMissionQueue] = {}
        self.incoming_mission_claim: Event[IncomingMissionClaim] = Event(
            "incoming_mission_claim", maxsize=20
        )
        self.mission_claim_response: Event[MissionClaimResponse] = Event(
            "mission_claim_response", maxsize=20
        )
        self.current_state: Event[States] = Event("current_state")


class APIEvent[T1, T2]:
    """
    Creates request and response event. The events are defined such that the request is from
    api to state machine while the response is from state machine to api.
    """

    prioritized: bool

    def __init__(self, name: str, prioritized: bool = False):
        self.request: Event[T1] = Event("api-" + name + "-request")
        self.response: Event[T2] = Event("api-" + name + "-response")
        self.prioritized = (
            prioritized  # For when we want to try even if the statemachine is not ready
        )
        self.lock: Lock = Lock()

    def trigger_request(self, value: T1, timeout: int | None = None) -> None:
        self.response.clear_event()
        self.request.clear_event()
        self.request.trigger_event(value, timeout=timeout)

    def trigger_response(self, value: T2) -> None:
        self.response.clear_event()
        self.response.trigger_event(value)


class APIRequests:
    def __init__(self) -> None:
        self.schedule_mission: APIEvent[Mission, ControlMissionResponse] = APIEvent(
            "schedule_mission",
            prioritized=True,  # Prioritized since it is accepted in any state
        )
        self.delete_queued_mission: APIEvent[str, ControlMissionResponse] = APIEvent(
            "delete_queued_mission",
            prioritized=True,
        )
        self.stop_mission: APIEvent[EmptyMessage, EmptyMessage] = APIEvent(
            "stop_mission"
        )
        self.pause_mission: APIEvent[EmptyMessage, EmptyMessage] = APIEvent(
            "pause_mission"
        )
        self.resume_mission: APIEvent[EmptyMessage, EmptyMessage] = APIEvent(
            "resume_mission"
        )
        self.return_home: APIEvent[EmptyMessage, EmptyMessage] = APIEvent("return_home")
        self.release_intervention_needed: APIEvent[EmptyMessage, EmptyMessage] = (
            APIEvent("release_intervention_needed")
        )
        self.send_to_lockdown: APIEvent[EmptyMessage, EmptyMessage] = APIEvent(
            "send_to_lockdown", prioritized=True
        )
        self.release_from_lockdown: APIEvent[EmptyMessage, EmptyMessage] = APIEvent(
            "release_from_lockdown"
        )
        self.set_maintenance_mode: APIEvent[EmptyMessage, EmptyMessage] = APIEvent(
            "set_maintenance_mode", prioritized=True
        )
        self.release_from_maintenance_mode: APIEvent[EmptyMessage, EmptyMessage] = (
            APIEvent("release_from_maintenance_mode")
        )
        self.update_exclusion_polygons: APIEvent[list[Polygon], EmptyMessage] = (
            APIEvent("update_exclusion_polygons", prioritized=True)
        )


class RobotActionEvent[T1, T2, T3]:
    """
    Creates request and response event. The events are defined such that the request is from
    state machine to robot service, and vice versa for the response. Only one response per
    request is expected, and other events are cleared before the next one is triggered.
    """

    def __init__(self, name: str) -> None:
        self.request: Event[T1] = Event("robot-" + name + "-request")
        self.success: Event[T2] = Event("robot-" + name + "-success")
        self.failure: Event[T3] = Event("robot-" + name + "-failure")

    def trigger_request(self, event_value: T1) -> None:
        self.failure.clear_event()
        self.success.clear_event()
        self.request.trigger_event(event_value)

    def trigger_success_response(self, event_value: T2) -> None:
        self.failure.clear_event()
        self.success.trigger_event(event_value)

    def trigger_failure_response(self, event_value: T3) -> None:
        self.success.clear_event()
        self.failure.trigger_event(event_value)


class RobotActionRequests:
    def __init__(self) -> None:
        self.execute_mission: RobotActionEvent[Mission, EmptyMessage, ErrorMessage] = (
            RobotActionEvent("execute_mission")
        )
        self.return_home: RobotActionEvent[EmptyMessage, EmptyMessage, ErrorMessage] = (
            RobotActionEvent("return_home")
        )
        self.stop_mission: RobotActionEvent[
            EmptyMessage, AbortedMission | MissionCompleted, EmptyMessage
        ] = RobotActionEvent("stop_mission")
        self.pause_mission: RobotActionEvent[
            EmptyMessage, EmptyMessage, EmptyMessage
        ] = RobotActionEvent("pause_mission")
        self.resume_mission: RobotActionEvent[
            EmptyMessage, EmptyMessage, EmptyMessage
        ] = RobotActionEvent("resume_mission")
        self.update_exclusion_polygons: RobotActionEvent[
            list[Polygon], EmptyMessage, EmptyMessage
        ] = RobotActionEvent("update_exclusion_polygons")


class AsyncEvents:
    def __init__(self) -> None:
        self.robot_status_update: Event[RobotStatus] = Event("robot_status_update")
        self.battery_below_mission_threshold: Event[EmptyMessage] = Event(
            "battery_below_mission_threshold"
        )
        self.battery_above_recharge_threshold: Event[EmptyMessage] = Event(
            "battery_above_recharge_threshold"
        )
        self.mission_ready: Event[Mission] = Event("mission_ready")
        self.polygon_update_ready: Event[list[Polygon]] = Event("polygon_update_ready")
