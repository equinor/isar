from datetime import UTC, datetime, timedelta

from pytest_mock import MockerFixture

from isar.config.settings import settings
from isar.models.events import Events
from isar.services.mission_queue.mission_queue_service import (
    MissionQueueService,
    insert_mission,
)
from robot_interface.models.mission.mission import Mission


def _mission(mission_id: str, start_time: datetime | None = None) -> Mission:
    return Mission(id=mission_id, name=mission_id, start_time=start_time)


def test_insert_mission_prioritizes_none_and_sorts_by_start_time() -> None:
    t1 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    t3 = datetime(2026, 1, 1, 14, 0, tzinfo=UTC)

    queue: list[Mission] = []
    insert_mission(queue, _mission("m-12", t2))
    insert_mission(queue, _mission("m-14", t3))
    insert_mission(queue, _mission("m-10", t1))
    insert_mission(queue, _mission("m-none-1", None))
    insert_mission(queue, _mission("m-none-2", None))

    assert [m.id for m in queue] == [
        "m-none-1",
        "m-none-2",
        "m-10",
        "m-12",
        "m-14",
    ]


def test_insert_mission_preserves_existing_order_on_tie() -> None:
    t1 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    queue: list[Mission] = []
    insert_mission(queue, _mission("m-10-a", t1))
    insert_mission(queue, _mission("m-12-a", t2))
    insert_mission(queue, _mission("m-10-b", t1))
    insert_mission(queue, _mission("m-12-b", t2))
    insert_mission(queue, _mission("m-none-a", None))
    insert_mission(queue, _mission("m-none-b", None))

    assert [m.id for m in queue] == [
        "m-none-a",
        "m-none-b",
        "m-10-a",
        "m-10-b",
        "m-12-a",
        "m-12-b",
    ]


def test_scheduling_past_max_queue_size_is_rejected(mocker: MockerFixture) -> None:
    mocker.patch.object(settings, "MISSION_QUEUE_MAX_SIZE", 2)
    mocker.patch.object(settings, "MISSION_QUEUE_REFRESH_INTERVAL", 0.005)

    events = Events()
    service = MissionQueueService(events)
    future_time = datetime.now(UTC) + timedelta(hours=1)
    schedule_event = events.api_requests.schedule_mission

    service.start()
    try:
        for mission_id in ("m-1", "m-2"):
            schedule_event.trigger_request(_mission(mission_id, future_time))
            response = schedule_event.response.consume_event(timeout=5)
            assert response is not None
            assert response.mission_scheduled is True

        schedule_event.trigger_request(_mission("m-3", future_time))
        rejected_response = schedule_event.response.consume_event(timeout=5)
        assert rejected_response is not None
        assert rejected_response.mission_scheduled is False
        assert rejected_response.mission_not_scheduled_reason == "Mission queue is full"
    finally:
        service.stop()
        service.join(timeout=5.0)
