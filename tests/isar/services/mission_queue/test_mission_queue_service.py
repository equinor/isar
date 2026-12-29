import json

from pytest_mock import MockerFixture

from isar.config.settings import settings
from isar.models.events import EmptyMessage, Events
from isar.services.mission_queue.mission_queue_service import MissionQueueService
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
