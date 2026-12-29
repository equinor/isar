import json
import logging
import random
import time
from dataclasses import asdict
from threading import Event as ThreadEvent
from threading import Thread
from uuid import uuid4

from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

from isar.apis.models.models import ControlMissionResponse
from isar.config.settings import Settings, robot_settings, settings
from isar.models.events import APIEvent, EmptyMessage, Event, Events
from isar.models.mqtt_queue import (
    IncomingMissionClaim,
    MissionClaimRequest,
    MissionClaimResponse,
    MQTTQueue,
    SimpleMissionQueue,
    SimpleMissionQueueEntry,
)
from isar.state_machine.states_enum import States
from robot_interface.models.exceptions.event_exceptions import EventTimeoutError
from robot_interface.models.mission.mission import Mission
from robot_interface.models.mission.polygon import Polygon
from robot_interface.telemetry.payloads import MissionQueuePayload


class MissionQueueService(Thread):
    def __init__(
        self,
        events: Events,
        config: Settings = settings,
        capabilities: list[str] | None = None,
    ):
        self.logger = logging.getLogger("queue")
        self._settings: Settings = config
        self._capabilities: list[str] = (
            capabilities if capabilities is not None else robot_settings.CAPABILITIES
        )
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
        self._claimed_mission_event: Event[Mission] = Event(
            "claimed_mission", maxsize=1
        )
        self._handover_in_flight: bool = False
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

    def _in_valid_state_to_claim_mission(self) -> bool:
        return self.current_state_event.check() in (
            States.Home,
            States.ReturningHome,
        )

    def _has_required_capabilities(self, required_capabilities: list[str]) -> bool:
        return set(required_capabilities).issubset(self._capabilities)

    def _handle_incoming_claim(
        self,
        claim: IncomingMissionClaim,
        mission_queue: list[Mission],
        recent_handovers: dict[str, tuple[Mission, float]],
    ) -> None:
        now = time.monotonic()
        expired_ids = [
            hid
            for hid, (_, expires_at) in recent_handovers.items()
            if expires_at <= now
        ]
        for hid in expired_ids:
            del recent_handovers[hid]

        handover_id = claim.request.handover_id
        mission_id = claim.request.mission_id

        if handover_id in recent_handovers:
            claimed_mission = recent_handovers[handover_id][0]
            response = MissionClaimResponse(
                handover_id=handover_id, accepted=True, mission=claimed_mission
            )
        else:
            match_index = next(
                (i for i, m in enumerate(mission_queue) if m.id == mission_id),
                None,
            )
            if match_index is not None:
                claimed_mission = mission_queue.pop(match_index)
                recent_handovers[handover_id] = (
                    claimed_mission,
                    now + self._settings.CLAIM_MISSION_CACHE_TTL,
                )
                response = MissionClaimResponse(
                    handover_id=handover_id, accepted=True, mission=claimed_mission
                )
            else:
                response = MissionClaimResponse(
                    handover_id=handover_id, accepted=False, mission=None
                )

        props = Properties(PacketTypes.PUBLISH)
        if claim.correlation_data is not None:
            props.CorrelationData = claim.correlation_data

        self.mqtt_queue.publish(
            topic=claim.response_topic,
            payload=response.model_dump_json(),
            qos=1,
            properties=props,
        )

    def _claim_mission_async(self, donor_isar_id: str, mission_id: str) -> None:
        try:
            jitter = random.uniform(0.0, self._settings.CLAIM_MISSION_MAX_JITTER)
            if self.signal_exit.wait(jitter):
                return

            handover_id = str(uuid4())
            claim_suffix = self._settings.TOPIC_ISAR_CLAIM_MISSION.rsplit(
                "/", maxsplit=1
            )[-1]
            donor_topic = f"isar/{donor_isar_id}/{claim_suffix}"

            props = Properties(PacketTypes.PUBLISH)
            props.ResponseTopic = self._settings.TOPIC_ISAR_CLAIM_MISSION_RESPONSE
            props.CorrelationData = handover_id.encode("utf-8")

            request_payload = MissionClaimRequest(
                mission_id=mission_id,
                handover_id=handover_id,
            ).model_dump_json()

            for _ in range(self._settings.CLAIM_MISSION_MAX_RETRIES):
                if self.signal_exit.is_set():
                    return

                self.mqtt_queue.publish(
                    topic=donor_topic,
                    payload=request_payload,
                    qos=1,
                    properties=props,
                )

                deadline = time.monotonic() + self._settings.CLAIM_MISSION_TIMEOUT
                response: MissionClaimResponse | None = None
                while (remaining := deadline - time.monotonic()) > 0:
                    try:
                        candidate = self.mission_claim_response.consume_event(
                            timeout=remaining
                        )
                    except EventTimeoutError:
                        break
                    if candidate is not None and candidate.handover_id == handover_id:
                        response = candidate
                        break

                if response is not None:
                    if response.accepted and response.mission is not None:
                        self._claimed_mission_event.trigger_event(response.mission)
                    return
        finally:
            self._handover_in_flight = False

    def run(self) -> None:
        mission_queue: list[Mission] = []
        recent_handovers: dict[str, tuple[Mission, float]] = {}
        last_published_at: float = 0.0
        last_published_queue_ids: list[str] = []
        was_eligible_to_claim: bool = False

        while not self.signal_exit.wait(self._settings.FSM_SLEEP_TIME):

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
                if queued_count >= self._settings.MISSION_QUEUE_MAX_SIZE:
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

            claimed_mission = self._claimed_mission_event.consume_event()
            if claimed_mission is not None:
                queued_count = len(mission_queue) + int(
                    self.mission_ready_event.has_event()
                )
                if queued_count < self._settings.MISSION_QUEUE_MAX_SIZE:
                    mission_queue.append(claimed_mission)

            incoming_claim = self.incoming_mission_claim.consume_event()
            if incoming_claim is not None:
                self._handle_incoming_claim(
                    incoming_claim, mission_queue, recent_handovers
                )

            if not self.mission_ready_event.has_event() and mission_queue:
                self.mission_ready_event.trigger_event(mission_queue.pop(0))

            is_eligible_to_claim = (
                not self._handover_in_flight
                and len(mission_queue) == 0
                and self._in_valid_state_to_claim_mission()
            )
            became_eligible = is_eligible_to_claim and not was_eligible_to_claim
            was_eligible_to_claim = is_eligible_to_claim

            if is_eligible_to_claim and (
                self.external_mission_queue_updated.consume_event() is not None
                or became_eligible
            ):
                isar_queues_with_supported_capabilities = [
                    item
                    for item in self.external_mission_queues.items()
                    if any(
                        self._has_required_capabilities(mission.required_capabilities)
                        for mission in item[1].missions
                    )
                ]
                if isar_queues_with_supported_capabilities:
                    isar_id, queue_update = max(
                        isar_queues_with_supported_capabilities,
                        key=lambda item: item[1].total_weight,
                    )
                    mission_id_to_claim = [
                        mission.mission_id
                        for mission in queue_update.missions
                        if self._has_required_capabilities(
                            mission.required_capabilities
                        )
                    ][-1]
                    self._handover_in_flight = True
                    Thread(
                        target=self._claim_mission_async,
                        args=(isar_id, mission_id_to_claim),
                        name="Mission Claim thread",
                        daemon=True,
                    ).start()

            current_transferable_queue_ids = [mission.id for mission in mission_queue]
            if current_transferable_queue_ids != last_published_queue_ids:
                simple_missions = [
                    self._to_simple_queue_entry(mission) for mission in mission_queue
                ]
                self.mqtt_queue.publish(
                    topic=self._settings.TOPIC_ISAR_QUEUE_UPDATED,
                    payload=json.dumps(
                        asdict(
                            SimpleMissionQueue(
                                isar_id=self._settings.ISAR_ID,
                                missions=simple_missions,
                                total_weight=sum(
                                    mission.weight for mission in simple_missions
                                ),
                                asset_short_name=self._settings.PLANT_SHORT_NAME,
                                inspection_area_id=self._settings.INSPECTION_AREA_ID,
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
            ) >= self._settings.MISSION_QUEUE_REFRESH_INTERVAL:

                ready_mission = self.mission_ready_event.check()
                current_queue_ids = (
                    [ready_mission.id] if ready_mission is not None else []
                ) + [mission.id for mission in mission_queue]
                payload: MissionQueuePayload = MissionQueuePayload(
                    isar_id=self._settings.ISAR_ID,
                    robot_name=self._settings.ROBOT_NAME,
                    mission_queue_ids=current_queue_ids,
                )
                self.mqtt_queue.publish(
                    topic=self._settings.TOPIC_ISAR_MISSION_QUEUE,
                    payload=payload.model_dump_json(),
                )
                last_published_at = current_time

        self.logger.info("Exiting mission queue service thread")
