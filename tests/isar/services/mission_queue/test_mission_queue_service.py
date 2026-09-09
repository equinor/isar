import json

from pytest_mock import MockerFixture

from isar.config.settings import settings
from isar.models.events import Events
from isar.services.mission_queue.mission_queue_service import MissionQueueService
from robot_interface.models.mission.mission import Mission
from tests.wait import wait_until


def _mission(mission_id: str) -> Mission:
    return Mission(id=mission_id, name=mission_id)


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
        assert response.mission_scheduled is True
        wait_until(
            lambda: (m := ready_event.check()) is not None and m.id == "m-1",
            timeout=5.0,
        )

        schedule_event.trigger_request(_mission("m-2"))
        response = schedule_event.response.consume_event(timeout=5)
        assert response is not None
        assert response.mission_scheduled is True

        schedule_event.trigger_request(_mission("m-3"))
        rejected_response = schedule_event.response.consume_event(timeout=5)
        assert rejected_response is not None
        assert rejected_response.mission_scheduled is False
        assert rejected_response.mission_not_scheduled_reason == "Mission queue is full"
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
            assert response.mission_scheduled is True

        schedule_event.trigger_request(_mission("m-3"))
        rejected_response = schedule_event.response.consume_event(timeout=5)
        assert rejected_response is not None
        assert rejected_response.mission_scheduled is False
        assert rejected_response.mission_not_scheduled_reason == "Mission queue is full"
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
