import asyncio
import logging
import time
from threading import Event as ThreadEvent
from threading import Thread

from isar.apis.models.models import ControlMissionResponse
from isar.config.settings import Settings, robot_settings, settings
from isar.models.events import APIEvent, EmptyMessage, Event, Events
from isar.models.mqtt_queue import (
    IncomingMissionClaim,
    MissionClaimResponse,
    MQTTQueue,
    SimpleMissionQueue,
)
from isar.services.mission_queue.mission_claiming import (
    claim_mission_over_mqtt,
    handle_incoming_claim,
    publish_queue_updated,
    select_claim_target,
)
from isar.state_machine.states_enum import States
from robot_interface.models.mission.mission import Mission
from robot_interface.models.mission.polygon import Polygon
from robot_interface.telemetry.payloads import MissionQueuePayload


class MissionQueueService(Thread):
    def __init__(
        self,
        events: Events,
        config: Settings = settings,
    ):
        self.logger = logging.getLogger("queue")
        self._settings: Settings = config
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
        self.current_state_event: Event[States] = events.current_state
        self.external_mission_queue_updated: Event[EmptyMessage] = (
            events.external_mission_queue_updated
        )
        self.external_mission_queues: dict[str, SimpleMissionQueue] = (
            events.external_mission_queues
        )
        self.incoming_mission_claim: Event[IncomingMissionClaim] = (
            events.incoming_mission_claim
        )
        self.mission_claim_response: Event[MissionClaimResponse] = (
            events.mission_claim_response
        )
        self.signal_exit: ThreadEvent = ThreadEvent()
        self.mqtt_queue: MQTTQueue = events.mqtt_queue
        Thread.__init__(self, name="Mission Queue Service thread")

    def stop(self) -> None:
        self.signal_exit.set()

    def _in_valid_state_to_claim_mission(self) -> bool:
        return self.current_state_event.check() in (
            States.Home,
            States.ReturningHome,
        )

    def _mission_queue_is_full(self, mission_queue: list[Mission]) -> int:
        return (
            len(mission_queue) + int(self.mission_ready_event.has_event())
            >= self._settings.MISSION_QUEUE_MAX_SIZE
        )

    def _delete_queued_mission_handler(
        self, mission_id: str, mission_queue: list[Mission]
    ) -> list[Mission]:
        if any(mission.id == mission_id for mission in mission_queue):
            self.delete_queued_mission_event.trigger_response(
                ControlMissionResponse(success=True)
            )
            return [mission for mission in mission_queue if mission.id != mission_id]

        if (
            (ready_mission := self.mission_ready_event.check()) is not None
            and ready_mission.id == mission_id
            and self.mission_ready_event.consume_event() is not None
        ):
            self.delete_queued_mission_event.trigger_response(
                ControlMissionResponse(success=True)
            )
            return mission_queue

        self.delete_queued_mission_event.trigger_response(
            ControlMissionResponse(
                success=False,
                failure_reason="Mission not found in queue",
            )
        )
        return mission_queue

    def _schedule_mission_handler(
        self, mission: Mission, mission_queue: list[Mission]
    ) -> list[Mission]:
        if self._mission_queue_is_full(mission_queue):
            self.schedule_mission_event.trigger_response(
                ControlMissionResponse(
                    success=False,
                    failure_reason="Mission queue is full",
                )
            )
            return mission_queue

        self.schedule_mission_event.trigger_response(
            ControlMissionResponse(success=True)
        )
        return [*mission_queue, mission]

    def _promote_next_mission(self, mission_queue: list[Mission]) -> list[Mission]:
        if not self.mission_ready_event.has_event() and mission_queue:
            self.mission_ready_event.trigger_event(mission_queue[0])
            return mission_queue[1:]
        return mission_queue

    def _claim_mission_if_eligible(
        self,
        mission_queue: list[Mission],
        claim_task: asyncio.Task[Mission | None] | None,
        was_eligible_to_claim: bool,
    ) -> tuple[asyncio.Task[Mission | None] | None, bool]:
        is_eligible_to_claim = (
            claim_task is None
            and len(mission_queue) == 0
            and self._in_valid_state_to_claim_mission()
        )
        became_eligible = is_eligible_to_claim and not was_eligible_to_claim

        if is_eligible_to_claim and (
            self.external_mission_queue_updated.consume_event() is not None
            or became_eligible
        ):
            target = select_claim_target(
                self.external_mission_queues, robot_settings.CAPABILITIES
            )
            if target is not None:
                donor_isar_id, mission_id_to_claim = target
                claim_task = asyncio.create_task(
                    claim_mission_over_mqtt(
                        donor_isar_id=donor_isar_id,
                        mission_id=mission_id_to_claim,
                        mqtt_queue=self.mqtt_queue,
                        mission_claim_response=self.mission_claim_response,
                        config=self._settings,
                    )
                )

        return claim_task, is_eligible_to_claim

    def _publish_queue_updated_if_changed(
        self, mission_queue: list[Mission], last_published_queue_ids: list[str]
    ) -> list[str]:
        current_queue_ids = [mission.id for mission in mission_queue]
        if current_queue_ids != last_published_queue_ids:
            publish_queue_updated(mission_queue, self.mqtt_queue, self._settings)
            return current_queue_ids
        return last_published_queue_ids

    def _publish_queue_telemetry_if_due(
        self, mission_queue: list[Mission], last_published_at: float
    ) -> float:
        current_time = time.monotonic()
        if (
            current_time - last_published_at
        ) < self._settings.MISSION_QUEUE_REFRESH_INTERVAL:
            return last_published_at

        ready_mission = self.mission_ready_event.check()
        current_queue_ids = (
            [ready_mission.id] if ready_mission is not None else []
        ) + [mission.id for mission in mission_queue]
        payload = MissionQueuePayload(
            isar_id=self._settings.ISAR_ID,
            robot_name=self._settings.ROBOT_NAME,
            mission_queue_ids=current_queue_ids,
        )
        self.mqtt_queue.publish(
            topic=self._settings.TOPIC_ISAR_MISSION_QUEUE,
            payload=payload.model_dump_json(),
        )
        return current_time

    async def _run_main_event_loop(self) -> None:
        mission_queue: list[Mission] = []
        recent_handovers: dict[str, tuple[Mission, float]] = {}
        last_published_at: float = 0.0
        last_published_queue_ids: list[str] = []
        was_eligible_to_claim: bool = False
        claim_task: asyncio.Task[Mission | None] | None = None

        try:
            while not self.signal_exit.is_set():
                if (
                    polygons := self.polygon_update_api_event.request.consume_event()
                ) is not None:
                    self.polygon_update_ready_event.update(polygons)
                    self.polygon_update_api_event.trigger_response(EmptyMessage())

                if (
                    mission_id := self.delete_queued_mission_event.request.consume_event()
                ) is not None:
                    mission_queue = self._delete_queued_mission_handler(
                        mission_id, mission_queue
                    )

                if (
                    mission := self.schedule_mission_event.request.consume_event()
                ) is not None:
                    mission_queue = self._schedule_mission_handler(
                        mission, mission_queue
                    )

                mission_queue = self._promote_next_mission(mission_queue)

                if claim_task is not None and claim_task.done():
                    if not claim_task.cancelled():
                        claimed = claim_task.result()
                        if claimed is not None and not self._mission_queue_is_full(
                            mission_queue
                        ):
                            # Successfully claimed mission
                            mission_queue = [*mission_queue, claimed]
                    claim_task = None

                # Here we process all claims in the queue before moving on
                while (
                    claim := self.incoming_mission_claim.consume_event()
                ) is not None:
                    mission_queue, recent_handovers = handle_incoming_claim(
                        claim,
                        mission_queue,
                        recent_handovers,
                        self.mqtt_queue,
                        self._settings.CLAIM_MISSION_CACHE_TTL,
                    )

                claim_task, was_eligible_to_claim = self._claim_mission_if_eligible(
                    mission_queue, claim_task, was_eligible_to_claim
                )

                last_published_queue_ids = self._publish_queue_updated_if_changed(
                    mission_queue, last_published_queue_ids
                )
                last_published_at = self._publish_queue_telemetry_if_due(
                    mission_queue, last_published_at
                )

                await asyncio.sleep(self._settings.FSM_SLEEP_TIME)
        finally:
            if claim_task is not None and not claim_task.done():
                claim_task.cancel()
                await asyncio.gather(claim_task, return_exceptions=True)

        self.logger.info("Exiting mission queue service thread")

    def run(self) -> None:
        asyncio.run(self._run_main_event_loop())
