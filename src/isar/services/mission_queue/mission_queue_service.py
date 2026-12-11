import logging
from datetime import UTC, datetime
from threading import Event as ThreadEvent
from threading import Thread

from isar.apis.models.models import MissionStartResponse
from isar.config.settings import settings
from isar.models.events import APIEvent, Event, Events
from isar.models.mqtt_queue import MQTTQueue
from robot_interface.models.mission.mission import Mission
from robot_interface.telemetry.payloads import MissionQueuePayload


def _comes_before(new_mission: Mission, existing_mission: Mission) -> bool:
    if existing_mission.start_time is None:
        return False
    if new_mission.start_time is None:
        return True
    return new_mission.start_time < existing_mission.start_time


def insert_mission(mission_queue: list[Mission], mission: Mission) -> None:
    for index, existing_mission in enumerate(mission_queue):
        if _comes_before(mission, existing_mission):
            mission_queue.insert(index, mission)
            return
    mission_queue.append(mission)


class MissionQueueService(Thread):
    def __init__(
        self,
        events: Events,
    ):
        self.logger = logging.getLogger("robot")
        self.schedule_mission_event: APIEvent[Mission, MissionStartResponse] = (
            events.api_requests.schedule_mission
        )
        self.mission_ready_event: Event[Mission] = events.async_events.mission_ready
        self.signal_exit: ThreadEvent = ThreadEvent()
        self.mqtt_queue: MQTTQueue = events.mqtt_queue
        Thread.__init__(self, name="Mission Queue Service thread")

    def stop(self) -> None:
        self.signal_exit.set()

    def run(self) -> None:

        mission_queue: list[Mission] = []
        last_published_queue_ids: list[str] | None = None

        while not self.signal_exit.wait(settings.MISSION_QUEUE_REFRESH_INTERVAL):

            requested_mission = self.schedule_mission_event.request.consume_event()
            if requested_mission is not None:
                if len(mission_queue) >= settings.MISSION_QUEUE_MAX_SIZE:
                    self.schedule_mission_event.trigger_response(
                        MissionStartResponse(
                            mission_scheduled=False,
                            mission_not_scheduled_reason="Mission queue is full",
                        )
                    )
                else:
                    insert_mission(mission_queue, requested_mission)
                    self.schedule_mission_event.trigger_response(
                        MissionStartResponse(mission_scheduled=True)
                    )

            if not self.mission_ready_event.has_event() and mission_queue:
                pending_mission = mission_queue[0]
                if (
                    pending_mission.start_time is None
                    or pending_mission.start_time <= datetime.now(UTC)
                ):
                    self.mission_ready_event.trigger_event(mission_queue.pop(0))

            current_queue_ids = [mission.id for mission in mission_queue]
            if current_queue_ids != last_published_queue_ids:
                payload: MissionQueuePayload = MissionQueuePayload(
                    isar_id=settings.ISAR_ID,
                    robot_name=settings.ROBOT_NAME,
                    mission_queue_ids=current_queue_ids,
                )
                self.mqtt_queue.publish(
                    topic=settings.TOPIC_ISAR_MISSION_QUEUE,
                    payload=payload.model_dump_json(),
                )
                last_published_queue_ids = current_queue_ids

        self.logger.info("Exiting mission queue service thread")
