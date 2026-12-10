import logging
from threading import Event as ThreadEvent
from threading import Thread

import pytest
from pytest_mock import MockerFixture

from isar.config.settings import settings
from isar.models.events import Events
from isar.robot.robot_inspection_service import (
    RobotInspectionService,
    fetch_and_upload_inspection,
)
from isar.storage.uploader import Uploader
from robot_interface.models.exceptions.robot_exceptions import (
    ErrorReason,
    RobotException,
    RobotRetrieveInspectionException,
)
from robot_interface.models.inspection.inspection import Image, Inspection
from robot_interface.models.mission.mission import Mission
from tests.test_mocks.inspection import stub_image_metadata
from tests.test_mocks.robot_interface import StubRobot
from tests.test_mocks.task import StubTask
from tests.wait import wait_until


def _make_image(inspection_id: str) -> Image:
    return Image(
        metadata=stub_image_metadata(),
        id=inspection_id,
        data=b"binary-image-data",
    )


def test_fetch_and_upload_propagates_task_metadata() -> None:
    task = StubTask.take_image()
    task.tag_id = "TAG-42"
    task.analysis_types = ["thermal", "visual"]
    mission = Mission(id="mission-1", name="Mission", tasks=[task])
    inspections: list[Inspection] = [_make_image(task.id), _make_image(task.id)]
    uploaded: list[tuple[Inspection, Mission]] = []

    fetch_and_upload_inspection(
        get_inspection_function=lambda _: inspections,
        logger=logging.getLogger("uploader"),
        upload_function=lambda inspection, m: uploaded.append((inspection, m)),
        task=task,
        mission=mission,
    )

    assert len(uploaded) == 2
    for inspection, uploaded_mission in uploaded:
        assert uploaded_mission is mission
        assert inspection.metadata.tag_id == "TAG-42"
        assert inspection.metadata.analysis_types == ["thermal", "visual"]


def test_fetch_and_upload_warns_on_id_mismatch_but_still_uploads(
    mocker: MockerFixture,
) -> None:
    task = StubTask.take_image()
    mission = Mission(id="mission-1", name="Mission", tasks=[task])
    mismatched = _make_image("different-id")
    logger = logging.getLogger("uploader")
    warn_spy = mocker.spy(logger, "warning")
    uploaded: list[tuple[Inspection, Mission]] = []

    fetch_and_upload_inspection(
        get_inspection_function=lambda _: [mismatched],
        logger=logger,
        upload_function=lambda inspection, m: uploaded.append((inspection, m)),
        task=task,
        mission=mission,
    )

    assert warn_spy.call_count == 1
    assert uploaded == [(mismatched, mission)]


@pytest.mark.parametrize(
    "exception",
    [
        RobotRetrieveInspectionException("failed to retrieve"),
        RobotException(ErrorReason.RobotUnknownErrorException, "generic robot error"),
    ],
)
def test_fetch_and_upload_skips_upload_on_robot_exception(
    exception: RobotException,
    mocker: MockerFixture,
) -> None:
    task = StubTask.take_image()
    mission = Mission(id="mission-1", name="Mission", tasks=[task])
    upload_mock = mocker.MagicMock()

    def failing_get(_: object) -> list[Inspection]:
        raise exception

    fetch_and_upload_inspection(
        get_inspection_function=failing_get,
        logger=logging.getLogger("uploader"),
        upload_function=upload_mock,
        task=task,
        mission=mission,
    )

    upload_mock.assert_not_called()


def test_fetch_and_upload_skips_upload_when_no_inspections_returned(
    mocker: MockerFixture,
) -> None:
    task = StubTask.take_image()
    mission = Mission(id="mission-1", name="Mission", tasks=[task])
    upload_mock = mocker.MagicMock()

    fetch_and_upload_inspection(
        get_inspection_function=lambda _: [],
        logger=logging.getLogger("uploader"),
        upload_function=upload_mock,
        task=task,
        mission=mission,
    )

    upload_mock.assert_not_called()


def test_register_and_monitor_inspection_callback_starts_thread(
    events: Events, uploader: Uploader, mocker: MockerFixture
) -> None:
    robot = StubRobot()
    started = ThreadEvent()
    callback_thread = Thread(target=started.set)
    mocker.patch.object(
        robot, "register_inspection_callback", return_value=callback_thread
    )
    service = RobotInspectionService(events=events, robot=robot, uploader=uploader)

    service.register_and_monitor_inspection_callback(lambda _, __: None)

    assert service.inspection_callback_thread is callback_thread
    assert started.wait(timeout=2.0)
    callback_thread.join(timeout=2.0)


def test_register_and_monitor_inspection_callback_handles_none(
    events: Events, uploader: Uploader
) -> None:
    service = RobotInspectionService(
        events=events, robot=StubRobot(), uploader=uploader
    )

    service.register_and_monitor_inspection_callback(lambda _, __: None)

    assert service.inspection_callback_thread is None


def test_restart_inspection_thread_joins_and_restarts_stopped_thread(
    events: Events, uploader: Uploader, mocker: MockerFixture
) -> None:
    robot = StubRobot()
    service = RobotInspectionService(events=events, robot=robot, uploader=uploader)
    callback = lambda _, __: None
    stopped_thread = mocker.MagicMock(spec=Thread)
    stopped_thread.is_alive.return_value = False
    new_thread = mocker.MagicMock(spec=Thread)
    mocker.patch.object(robot, "register_inspection_callback", return_value=new_thread)
    service.inspection_callback_function = callback
    service.inspection_callback_thread = stopped_thread

    service._restart_inspection_thread_if_stopped()

    stopped_thread.join.assert_called_once()
    new_thread.start.assert_called_once()
    assert service.inspection_callback_thread is new_thread


def test_restart_inspection_thread_catches_runtime_error_and_ignores_alive_thread(
    events: Events, uploader: Uploader, mocker: MockerFixture
) -> None:
    robot = StubRobot()
    service = RobotInspectionService(events=events, robot=robot, uploader=uploader)
    error_spy = mocker.spy(service.logger, "error")

    stopped_thread = Thread(target=lambda: None)
    stopped_thread.start()
    stopped_thread.join()
    mocker.patch.object(
        robot, "register_inspection_callback", return_value=stopped_thread
    )
    service.inspection_callback_function = lambda _, __: None
    service.inspection_callback_thread = stopped_thread

    service._restart_inspection_thread_if_stopped()
    assert error_spy.call_count == 1

    alive_thread = mocker.MagicMock(spec=Thread)
    alive_thread.is_alive.return_value = True
    service.inspection_callback_thread = alive_thread

    service._restart_inspection_thread_if_stopped()
    alive_thread.join.assert_not_called()
    alive_thread.start.assert_not_called()


def test_run_consumes_upload_inspection_event_and_restarts_callback_when_async(
    events: Events,
    uploader: Uploader,
    mocker: MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mocker.patch.object(settings, "UPLOAD_INSPECTIONS_ASYNC", True)
    uploaded_event = ThreadEvent()
    uploaded: list[tuple[Inspection, Mission]] = []

    def record_upload(inspection: Inspection, mission: Mission) -> None:
        uploaded.append((inspection, mission))
        uploaded_event.set()

    monkeypatch.setattr(uploader, "upload_inspection", record_upload)

    robot = StubRobot()
    service = RobotInspectionService(events=events, robot=robot, uploader=uploader)
    restarted_event = ThreadEvent()
    dead_thread = mocker.MagicMock(spec=Thread)
    dead_thread.is_alive.return_value = False
    replacement_thread = mocker.MagicMock(spec=Thread)
    replacement_thread.is_alive.return_value = True
    replacement_thread.start.side_effect = restarted_event.set
    mocker.patch.object(
        robot, "register_inspection_callback", return_value=replacement_thread
    )
    service.inspection_callback_function = lambda _, __: None
    service.inspection_callback_thread = dead_thread

    service_thread = Thread(target=service.run)
    service_thread.start()
    try:
        task = StubTask.take_image()
        mission = Mission(id="mission-1", name="Mission", tasks=[task])
        inspection = _make_image(task.id)
        events.upload_inspection_event.trigger_event((inspection, mission))

        assert uploaded_event.wait(timeout=2.0)
        assert restarted_event.wait(timeout=2.0)
        wait_until(lambda: len(service.upload_inspection_threads) == 0, timeout=2.0)
    finally:
        service.stop()
        service_thread.join(timeout=2.0)

    assert uploaded == [(inspection, mission)]
    dead_thread.join.assert_called_once()
    replacement_thread.start.assert_called_once()
