import logging
import time
from threading import Event as ThreadEvent
from threading import Thread

from isar.apis.models.models import MissionStartResponse
from isar.config.settings import settings
from isar.models.events import APIEvent, Event, Events
from isar.models.mqtt_queue import MQTTQueue
from robot_interface.models.mission.mission import Mission
from robot_interface.telemetry.payloads import MissionQueuePayload


class MissionQueueService(Thread):
    def __init__(
        self,
        events: Events,
    ):
        self.logger = logging.getLogger("queue")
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
        last_published_at: float = 0.0

        while not self.signal_exit.wait(settings.FSM_SLEEP_TIME):

            requested_mission = self.schedule_mission_event.request.consume_event()
            if requested_mission is not None:
                queued_count = len(mission_queue) + int(
                    self.mission_ready_event.has_event()
                )
                if queued_count >= settings.MISSION_QUEUE_MAX_SIZE:
                    self.schedule_mission_event.trigger_response(
                        MissionStartResponse(
                            mission_scheduled=False,
                            mission_not_scheduled_reason="Mission queue is full",
                        )
                    )
                else:
                    mission_queue.append(requested_mission)
                    self.schedule_mission_event.trigger_response(
                        MissionStartResponse(mission_scheduled=True)
                    )

            if not self.mission_ready_event.has_event() and mission_queue:
                self.mission_ready_event.trigger_event(mission_queue.pop(0))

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
