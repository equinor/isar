import asyncio
import json
import random
import time
from dataclasses import asdict
from uuid import uuid4

from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

from isar.config.settings import Settings
from isar.models.events import Event
from isar.models.mqtt_queue import (
    IncomingMissionClaim,
    MissionClaimRequest,
    MissionClaimResponse,
    MQTTQueue,
    SimpleMissionQueue,
    SimpleMissionQueueEntry,
)
from robot_interface.models.mission.mission import Mission


def _has_required_capabilities(
    required_capabilities: list[str],
    robot_capabilities: list[str],
) -> bool:
    return set(required_capabilities).issubset(robot_capabilities)


def select_claim_target(
    external_mission_queues: dict[str, SimpleMissionQueue],
    robot_capabilities: list[str],
) -> tuple[str, str] | None:
    eligible_peers = [
        (isar_id, queue_update)
        for isar_id, queue_update in list(external_mission_queues.items())
        if any(
            _has_required_capabilities(
                mission.required_capabilities, robot_capabilities
            )
            for mission in queue_update.missions
        )
    ]
    if not eligible_peers:
        return None

    donor_isar_id, donor_queue = max(
        eligible_peers,
        key=lambda item: item[1].total_weight,
    )
    tail_mission_id = next(
        mission.mission_id
        for mission in reversed(donor_queue.missions)
        if _has_required_capabilities(mission.required_capabilities, robot_capabilities)
    )
    return donor_isar_id, tail_mission_id


def handle_incoming_claim(
    claim: IncomingMissionClaim,
    mission_queue: list[Mission],
    recent_handovers: dict[str, tuple[Mission, float]],
    mqtt_queue: MQTTQueue,
    cache_ttl: float,
) -> tuple[list[Mission], dict[str, tuple[Mission, float]]]:
    now = time.monotonic()
    active_handovers = {
        hid: entry for hid, entry in recent_handovers.items() if entry[1] > now
    }

    handover_id = claim.request.handover_id
    mission_id = claim.request.mission_id
    updated_queue = mission_queue

    if handover_id in active_handovers:  # Accounts for retried requests
        claimed_mission = active_handovers[handover_id][0]
        response = MissionClaimResponse(
            handover_id=handover_id, accepted=True, mission=claimed_mission
        )
    else:
        match = next((m for m in mission_queue if m.id == mission_id), None)
        if match is not None:
            updated_queue = [m for m in mission_queue if m.id != mission_id]
            active_handovers[handover_id] = (match, now + cache_ttl)
            response = MissionClaimResponse(
                handover_id=handover_id, accepted=True, mission=match
            )
        else:
            response = MissionClaimResponse(
                handover_id=handover_id, accepted=False, mission=None
            )

    props = Properties(PacketTypes.PUBLISH)
    if claim.correlation_data is not None:
        props.CorrelationData = claim.correlation_data

    mqtt_queue.publish(
        topic=claim.response_topic,
        payload=response.model_dump_json(),
        qos=1,
        properties=props,
    )
    return updated_queue, active_handovers


async def claim_mission_over_mqtt(
    donor_isar_id: str,
    mission_id: str,
    mqtt_queue: MQTTQueue,
    mission_claim_response: Event[MissionClaimResponse],
    config: Settings,
) -> Mission | None:
    jitter = random.uniform(0.0, config.CLAIM_MISSION_MAX_JITTER)
    await asyncio.sleep(jitter)

    handover_id = str(uuid4())
    claim_suffix = config.TOPIC_ISAR_CLAIM_MISSION.rsplit("/", maxsplit=1)[-1]
    donor_topic = f"isar/{donor_isar_id}/{claim_suffix}"

    props = Properties(PacketTypes.PUBLISH)
    props.ResponseTopic = config.TOPIC_ISAR_CLAIM_MISSION_RESPONSE
    props.CorrelationData = handover_id.encode("utf-8")

    request_payload = MissionClaimRequest(
        mission_id=mission_id,
        handover_id=handover_id,
    ).model_dump_json()

    for _ in range(config.CLAIM_MISSION_MAX_RETRIES):
        mqtt_queue.publish(
            topic=donor_topic,
            payload=request_payload,
            qos=1,
            properties=props,
        )

        deadline = time.monotonic() + config.CLAIM_MISSION_TIMEOUT
        while time.monotonic() < deadline:
            candidate = mission_claim_response.consume_event()
            if candidate is not None and candidate.handover_id == handover_id:
                return candidate.mission if candidate.accepted else None
            await asyncio.sleep(min(0.01, max(0.0, deadline - time.monotonic())))

    return None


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


def publish_queue_updated(
    mission_queue: list[Mission],
    mqtt_queue: MQTTQueue,
    config: Settings,
) -> None:
    simple_missions = [_to_simple_queue_entry(mission) for mission in mission_queue]
    mqtt_queue.publish(
        topic=config.TOPIC_ISAR_QUEUE_UPDATED,
        payload=json.dumps(
            asdict(
                SimpleMissionQueue(
                    isar_id=config.ISAR_ID,
                    missions=simple_missions,
                    total_weight=sum(mission.weight for mission in simple_missions),
                    asset_short_name=config.PLANT_SHORT_NAME,
                    inspection_area_id=config.INSPECTION_AREA_ID,
                )
            )
        ),
        qos=1,
        retain=True,
    )
