import json
import logging
import time
from dataclasses import asdict
from threading import Event as ThreadEvent
from threading import Thread

from isar.apis.models.models import ControlMissionResponse
from isar.config.settings import settings
from isar.models.events import APIEvent, EmptyMessage, Event, Events
from isar.models.mqtt_queue import (
    MQTTQueue,
    SimpleMissionQueue,
    SimpleMissionQueueEntry,
)
from robot_interface.models.mission.mission import Mission
from robot_interface.models.mission.polygon import Polygon
from robot_interface.telemetry.payloads import MissionQueuePayload


class MissionQueueService(Thread):
    def __init__(
        self,
        events: Events,
    ):
        self.logger = logging.getLogger("queue")
        self.schedule_mission_event: APIEvent[Mission, ControlMissionResponse] = (
            events.api_requests.schedule_mission
        )
        self.polygon_update_api_event: APIEvent[list[Polygon], EmptyMessage] = (
            events.api_requests.update_exclusion_polygons
        )
        self.polygon_update_ready_event: Event[list[Polygon]] = (
            events.async_events.polygon_update_ready
        )
        self.delete_queued_mission_event: APIEvent[str, ControlMissionResponse] = (
            events.api_requests.delete_queued_mission
        )
        self.mission_ready_event: Event[Mission] = events.async_events.mission_ready
        self.signal_exit: ThreadEvent = ThreadEvent()
        self.mqtt_queue: MQTTQueue = events.mqtt_queue
        Thread.__init__(self, name="Mission Queue Service thread")

    def stop(self) -> None:
        self.signal_exit.set()

    @staticmethod
    def _to_simple_queue_entry(mission: Mission) -> SimpleMissionQueueEntry:
        required_capabilities = (
            ["stored_mission"]
            if mission.robot_mission_id is not None
            else sorted({task.type.value for task in mission.tasks})
        )
        return SimpleMissionQueueEntry(
            mission_id=mission.id,
            weight=float(len(mission.tasks)),
            required_capabilities=required_capabilities,
        )

    def run(self) -> None:
        mission_queue: list[Mission] = []
        last_published_at: float = 0.0
        last_published_queue_ids: list[str] = []

        while not self.signal_exit.wait(settings.FSM_SLEEP_TIME):

            requested_polygon_update = (
                self.polygon_update_api_event.request.consume_event()
            )
            if requested_polygon_update is not None:
                self.polygon_update_ready_event.update(requested_polygon_update)
                self.polygon_update_api_event.trigger_response(EmptyMessage())

            requested_deletion = (
                self.delete_queued_mission_event.request.consume_event()
            )
            if requested_deletion is not None:
                if requested_deletion in [mission.id for mission in mission_queue]:
                    mission_queue = [
                        mission
                        for mission in mission_queue
                        if mission.id != requested_deletion
                    ]
                    self.delete_queued_mission_event.trigger_response(
                        ControlMissionResponse(success=True)
                    )
                elif (
                    (ready_mission := self.mission_ready_event.check()) is not None
                    and ready_mission.id == requested_deletion
                    and self.mission_ready_event.consume_event() is not None
                ):
                    self.delete_queued_mission_event.trigger_response(
                        ControlMissionResponse(success=True)
                    )
                else:
                    self.delete_queued_mission_event.trigger_response(
                        ControlMissionResponse(
                            success=False,
                            failure_reason="Mission not found in queue",
                        )
                    )

            requested_mission = self.schedule_mission_event.request.consume_event()
            if requested_mission is not None:
                queued_count = len(mission_queue) + int(
                    self.mission_ready_event.has_event()
                )
                if queued_count >= settings.MISSION_QUEUE_MAX_SIZE:
                    self.schedule_mission_event.trigger_response(
                        ControlMissionResponse(
                            success=False,
                            failure_reason="Mission queue is full",
                        )
                    )
                else:
                    mission_queue.append(requested_mission)
                    self.schedule_mission_event.trigger_response(
                        ControlMissionResponse(success=True)
                    )

            if not self.mission_ready_event.has_event() and mission_queue:
                self.mission_ready_event.trigger_event(mission_queue.pop(0))

            current_transferable_queue_ids = [mission.id for mission in mission_queue]
            if current_transferable_queue_ids != last_published_queue_ids:
                simple_missions = [
                    self._to_simple_queue_entry(mission) for mission in mission_queue
                ]
                self.mqtt_queue.publish(
                    topic=settings.TOPIC_ISAR_QUEUE_UPDATED,
                    payload=json.dumps(
                        asdict(
                            SimpleMissionQueue(
                                isar_id=settings.ISAR_ID,
                                missions=simple_missions,
                                total_weight=sum(
                                    mission.weight for mission in simple_missions
                                ),
                                asset_short_name=settings.PLANT_SHORT_NAME,
                                inspection_area_id=settings.INSPECTION_AREA_ID,
                            )
                        )
                    ),
                    qos=1,
                    retain=True,
                )
                last_published_queue_ids = current_transferable_queue_ids

            current_time = time.monotonic()
            if (
                current_time - last_published_at
            ) >= settings.MISSION_QUEUE_REFRESH_INTERVAL:

                ready_mission = self.mission_ready_event.check()
                current_queue_ids = (
                    [ready_mission.id] if ready_mission is not None else []
                ) + [mission.id for mission in mission_queue]
                payload: MissionQueuePayload = MissionQueuePayload(
                    isar_id=settings.ISAR_ID,
                    robot_name=settings.ROBOT_NAME,
                    mission_queue_ids=current_queue_ids,
                )
                self.mqtt_queue.publish(
                    topic=settings.TOPIC_ISAR_MISSION_QUEUE,
                    payload=payload.model_dump_json(),
                )
                last_published_at = current_time

        self.logger.info("Exiting mission queue service thread")
