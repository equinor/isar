import json

from pytest_mock import MockerFixture

from isar.config.settings import settings
from isar.models.events import EmptyMessage, Events
from isar.models.mqtt_queue import (
    IncomingMissionClaim,
    MissionClaimRequest,
    MissionClaimResponse,
    MQTTQueueMessage,
    SimpleMissionQueue,
    SimpleMissionQueueEntry,
)
from isar.services.mission_queue.mission_queue_service import MissionQueueService
from isar.state_machine.states_enum import States
from robot_interface.models.mission.mission import Mission
from robot_interface.models.mission.polygon import Polygon, Position2d
from tests.wait import wait_until


def _mission(mission_id: str) -> Mission:
    return Mission(id=mission_id, name=mission_id)


def _polygon(zmax: float) -> Polygon:
    return Polygon(
        zmin=0.0,
        zmax=zmax,
        positions=[
            Position2d(x=0.0, y=0.0),
            Position2d(x=1.0, y=0.0),
            Position2d(x=1.0, y=1.0),
            Position2d(x=0.0, y=1.0),
        ],
    )


def test_max_queue_size_includes_mission_ready_event(mocker: MockerFixture) -> None:
    mocker.patch.object(settings, "MISSION_QUEUE_MAX_SIZE", 2)
    mocker.patch.object(settings, "FSM_SLEEP_TIME", 0.005)

    events = Events()
    service = MissionQueueService(events)
    schedule_event = events.api_requests.schedule_mission
    ready_event = events.async_events.mission_ready

    service.start()
    try:
        schedule_event.trigger_request(_mission("m-1"))
        response = schedule_event.response.consume_event(timeout=5)
        assert response is not None
        assert response.success is True
        wait_until(
            lambda: (m := ready_event.check()) is not None and m.id == "m-1",
            timeout=5.0,
        )

        schedule_event.trigger_request(_mission("m-2"))
        response = schedule_event.response.consume_event(timeout=5)
        assert response is not None
        assert response.success is True

        schedule_event.trigger_request(_mission("m-3"))
        rejected_response = schedule_event.response.consume_event(timeout=5)
        assert rejected_response is not None
        assert rejected_response.success is False
        assert rejected_response.failure_reason == "Mission queue is full"
    finally:
        service.stop()
        service.join(timeout=5.0)


def test_scheduling_past_max_queue_size_is_rejected(mocker: MockerFixture) -> None:
    mocker.patch.object(settings, "MISSION_QUEUE_MAX_SIZE", 2)
    mocker.patch.object(settings, "FSM_SLEEP_TIME", 0.005)

    events = Events()
    service = MissionQueueService(events)
    schedule_event = events.api_requests.schedule_mission

    service.start()
    try:
        for mission_id in ("m-1", "m-2"):
            schedule_event.trigger_request(_mission(mission_id))
            response = schedule_event.response.consume_event(timeout=5)
            assert response is not None
            assert response.success is True

        schedule_event.trigger_request(_mission("m-3"))
        rejected_response = schedule_event.response.consume_event(timeout=5)
        assert rejected_response is not None
        assert rejected_response.success is False
        assert rejected_response.failure_reason == "Mission queue is full"
    finally:
        service.stop()
        service.join(timeout=5.0)


def test_mqtt_publishes_periodically_when_queue_unchanged(
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(settings, "FSM_SLEEP_TIME", 0.005)
    mocker.patch.object(settings, "MISSION_QUEUE_REFRESH_INTERVAL", 0.05)

    events = Events()
    service = MissionQueueService(events)

    service.start()
    try:
        published_queues: list[list[str]] = []

        def collect_three_publishes() -> bool:
            while (message := events.mqtt_queue.get()) is not None:
                published_queues.append(
                    json.loads(message.payload)["mission_queue_ids"]
                )
            return len(published_queues) >= 3

        wait_until(collect_three_publishes, timeout=2.0)
        assert all(queue == [] for queue in published_queues)
    finally:
        service.stop()
        service.join(timeout=5.0)


def test_delete_queued_mission_removes_mission_and_updates_mqtt(
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(settings, "MISSION_QUEUE_REFRESH_INTERVAL", 0.005)

    events = Events()
    service = MissionQueueService(events)
    schedule_event = events.api_requests.schedule_mission
    delete_event = events.api_requests.delete_queued_mission

    service.start()
    try:
        for mission_id in ("m-1", "m-2"):
            schedule_event.trigger_request(_mission(mission_id))
            response = schedule_event.response.consume_event(timeout=5)
            assert response is not None
            assert response.success is True

        delete_event.trigger_request("m-1")
        delete_response = delete_event.response.consume_event(timeout=5)
        assert delete_response is not None
        assert delete_response.success is True

        published_queues: list[list[str]] = []

        def drain_mqtt() -> bool:
            while (message := events.mqtt_queue.get()) is not None:
                if message.topic == settings.TOPIC_ISAR_MISSION_QUEUE:
                    published_queues.append(
                        json.loads(message.payload)["mission_queue_ids"]
                    )
            return ["m-2"] in published_queues

        wait_until(drain_mqtt, timeout=5.0)

        # Deleting the same mission again fails
        delete_event.trigger_request("m-1")
        second_delete_response = delete_event.response.consume_event(timeout=5)
        assert second_delete_response is not None
        assert second_delete_response.success is False
        assert second_delete_response.failure_reason == "Mission not found in queue"
    finally:
        service.stop()
        service.join(timeout=5.0)


def test_delete_queued_mission_not_found_returns_failure(
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(settings, "MISSION_QUEUE_REFRESH_INTERVAL", 0.005)

    events = Events()
    service = MissionQueueService(events)
    delete_event = events.api_requests.delete_queued_mission

    service.start()
    try:
        delete_event.trigger_request("non-existent")
        response = delete_event.response.consume_event(timeout=5)
        assert response is not None
        assert response.success is False
        assert response.failure_reason == "Mission not found in queue"
    finally:
        service.stop()
        service.join(timeout=5.0)


def test_delete_mission_in_mission_ready_event(mocker: MockerFixture) -> None:
    mocker.patch.object(settings, "MISSION_QUEUE_REFRESH_INTERVAL", 0.005)

    events = Events()
    service = MissionQueueService(events)
    schedule_event = events.api_requests.schedule_mission
    delete_event = events.api_requests.delete_queued_mission
    ready_event = events.async_events.mission_ready

    service.start()
    try:
        schedule_event.trigger_request(_mission("m-ready"))
        response = schedule_event.response.consume_event(timeout=5)
        assert response is not None
        assert response.success is True

        wait_until(
            lambda: (m := ready_event.check()) is not None and m.id == "m-ready",
            timeout=5.0,
        )

        published_queues: list[list[str]] = []

        def has_published(expected: list[str]) -> bool:
            while (message := events.mqtt_queue.get()) is not None:
                published_queues.append(
                    json.loads(message.payload)["mission_queue_ids"]
                )
            return expected in published_queues

        wait_until(lambda: has_published(["m-ready"]), timeout=5.0)

        delete_event.trigger_request("m-ready")
        delete_response = delete_event.response.consume_event(timeout=5)
        assert delete_response is not None
        assert delete_response.success is True
        assert ready_event.check() is None
        wait_until(lambda: has_published([]), timeout=5.0)
    finally:
        service.stop()
        service.join(timeout=5.0)


def test_polygon_update_responds_and_overwrites_pending_update(
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(settings, "FSM_SLEEP_TIME", 0.005)

    events = Events()
    service = MissionQueueService(events)
    polygon_api_event = events.api_requests.update_exclusion_polygons
    polygon_ready_event = events.async_events.polygon_update_ready

    first_polygons = [_polygon(1.0)]
    second_polygons = [_polygon(2.0), _polygon(3.0)]

    service.start()
    try:
        polygon_api_event.trigger_request(first_polygons)
        response = polygon_api_event.response.consume_event(timeout=5)
        assert isinstance(response, EmptyMessage)
        wait_until(
            lambda: polygon_ready_event.check() == first_polygons,
            timeout=5.0,
        )

        polygon_api_event.trigger_request(second_polygons)
        second_response = polygon_api_event.response.consume_event(timeout=5)
        assert isinstance(second_response, EmptyMessage)
        wait_until(
            lambda: polygon_ready_event.check() == second_polygons,
            timeout=5.0,
        )

        assert polygon_ready_event.consume_event() == second_polygons
        assert polygon_ready_event.check() is None
    finally:
        service.stop()
        service.join(timeout=5.0)


def test_claim_mission_sends_mqttv5_request_retries_on_timeout_and_enqueues(
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(settings, "FSM_SLEEP_TIME", 0.005)
    mocker.patch.object(settings, "CLAIM_MISSION_MAX_JITTER", 0.0)
    mocker.patch.object(settings, "CLAIM_MISSION_TIMEOUT", 0.05)
    mocker.patch.object(settings, "CLAIM_MISSION_MAX_RETRIES", 2)

    events = Events()
    events.current_state.update(States.Home)
    service = MissionQueueService(events)
    ready_event = events.async_events.mission_ready

    events.external_mission_queues["peer-1"] = SimpleMissionQueue(
        isar_id="peer-1",
        missions=[
            SimpleMissionQueueEntry(
                mission_id="m-first", weight=1.0, required_capabilities=[]
            ),
            SimpleMissionQueueEntry(
                mission_id="m-tail", weight=2.0, required_capabilities=[]
            ),
        ],
        total_weight=3.0,
        asset_short_name=settings.PLANT_SHORT_NAME,
        inspection_area_id=settings.INSPECTION_AREA_ID,
    )

    service.start()
    try:
        events.external_mission_queue_updated.trigger_event(EmptyMessage())

        claim_messages: list[MQTTQueueMessage] = []

        def collect_claims() -> bool:
            while (msg := events.mqtt_queue.get()) is not None:
                if msg.topic == "isar/peer-1/claim_mission":
                    claim_messages.append(msg)
            return len(claim_messages) >= 2

        wait_until(collect_claims, timeout=5.0)

        first_req = MissionClaimRequest.model_validate_json(claim_messages[0].payload)
        retry_req = MissionClaimRequest.model_validate_json(claim_messages[1].payload)
        assert first_req.mission_id == "m-tail"
        assert retry_req.handover_id == first_req.handover_id
        assert claim_messages[0].properties is not None
        assert (
            claim_messages[0].properties.ResponseTopic
            == settings.TOPIC_ISAR_CLAIM_MISSION_RESPONSE
        )
        assert claim_messages[0].properties.CorrelationData == (
            first_req.handover_id.encode("utf-8")
        )

        claimed = _mission("m-tail")
        events.mission_claim_response.trigger_event(
            MissionClaimResponse(
                handover_id=first_req.handover_id,
                accepted=True,
                mission=claimed,
            )
        )

        wait_until(
            lambda: (m := ready_event.check()) is not None and m.id == "m-tail",
            timeout=5.0,
        )
    finally:
        service.stop()
        service.join(timeout=5.0)


def test_incoming_mission_claim_is_idempotent_and_rejects_missing(
    mocker: MockerFixture,
) -> None:
    mocker.patch.object(settings, "FSM_SLEEP_TIME", 0.005)
    mocker.patch.object(settings, "CLAIM_MISSION_CACHE_TTL", 30.0)

    events = Events()
    service = MissionQueueService(events)
    schedule_event = events.api_requests.schedule_mission

    service.start()
    try:
        for mission_id in ("m-ready", "m-queued"):
            schedule_event.trigger_request(_mission(mission_id))
            resp = schedule_event.response.consume_event(timeout=5)
            assert resp is not None and resp.success is True

        response_topic = "isar/peer-2/claim_mission_response"
        claim = IncomingMissionClaim(
            request=MissionClaimRequest(mission_id="m-queued", handover_id="h-1"),
            response_topic=response_topic,
            correlation_data=b"h-1",
        )
        events.incoming_mission_claim.trigger_event(claim)
        # Send duplicate retry with same handover_id
        events.incoming_mission_claim.trigger_event(claim)
        # Send claim for a mission not in queue with a new handover_id
        events.incoming_mission_claim.trigger_event(
            IncomingMissionClaim(
                request=MissionClaimRequest(mission_id="m-queued", handover_id="h-2"),
                response_topic=response_topic,
                correlation_data=b"h-2",
            )
        )

        responses: list[tuple[bytes | None, MissionClaimResponse]] = []

        def collect_responses() -> bool:
            while (msg := events.mqtt_queue.get()) is not None:
                if msg.topic == response_topic:
                    corr = (
                        getattr(msg.properties, "CorrelationData", None)
                        if msg.properties is not None
                        else None
                    )
                    responses.append(
                        (corr, MissionClaimResponse.model_validate_json(msg.payload))
                    )
            return len(responses) >= 3

        wait_until(collect_responses, timeout=5.0)

        assert responses[0][0] == b"h-1"
        assert responses[0][1].accepted is True
        assert responses[0][1].mission is not None
        assert responses[0][1].mission.id == "m-queued"

        # Idempotent retry returns the same mission
        assert responses[1][1].accepted is True
        assert responses[1][1].mission is not None
        assert responses[1][1].mission.id == "m-queued"

        # Different handover_id for already-claimed mission is rejected
        assert responses[2][0] == b"h-2"
        assert responses[2][1].accepted is False
        assert responses[2][1].mission is None
    finally:
        service.stop()
        service.join(timeout=5.0)
