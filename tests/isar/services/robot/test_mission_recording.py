"""Essential mission recording lifecycle and Blob publication contracts."""

import asyncio
import json
from pathlib import Path
from typing import Any, BinaryIO
from unittest.mock import Mock, call

import pytest
from pytest_mock import MockerFixture

from isar.robot.robot_pause_mission import robot_pause_mission
from isar.robot.robot_resume_mission import robot_resume_mission
from isar.robot.robot_service import RobotService
from isar.storage.recording_publisher import BlobRecordingPublisher
from robot_interface.models.exceptions.robot_exceptions import ErrorMessage, ErrorReason
from robot_interface.models.mission.mission import Mission
from robot_interface.models.mission.task import TakeImage
from robot_interface.recording_models import (
    CameraRecording,
    PoseSample,
    RecordingPose,
    RecordingSession,
    SegmentTiming,
)
from robot_interface.recording_publisher import RecordingArtifact
from tests.test_mocks.inspection import stub_pose


def recording_mission() -> Mission:
    return Mission(
        id="recording-mission",
        name="Recording",
        tasks=[
            TakeImage(id="image", robot_pose=stub_pose(), target=stub_pose().position)
        ],
    )


@pytest.mark.parametrize("confirmed", [False, True], ids=["rejected", "confirmed"])
def test_recording_starts_only_after_robot_confirmation(
    mocked_robot_service: RobotService, mocker: MockerFixture, confirmed: bool
) -> None:
    service = mocked_robot_service
    recorder = service.mission_recorder = Mock()
    mocker.patch(
        "isar.robot.robot_service.robot_start_mission",
        return_value=(
            None
            if confirmed
            else ErrorMessage(ErrorReason.RobotUnknownErrorException, "failed")
        ),
    )
    mocker.patch(
        "isar.robot.robot_service.robot_monitor_mission",
        return_value=(None, False),
    )
    mission = recording_mission()
    action = service.action_requests.execute_mission

    async def run_once() -> None:
        action.trigger_request(mission)
        loop_task = asyncio.create_task(service._run_main_event_loop())
        while not (action.success.has_event() or action.failure.has_event()):
            await asyncio.sleep(0.01)
        service.signal_exit.set()
        await loop_task

    asyncio.run(run_once())

    assert recorder.start.call_args_list == (
        [call(mission.id, mission.name)] if confirmed else []
    )


@pytest.mark.parametrize("recorder_available", [False, True])
def test_mission_starts_when_recording_is_unavailable(
    mocked_robot_service: RobotService, mocker: MockerFixture, recorder_available: bool
) -> None:
    service = mocked_robot_service
    recorder = Mock()
    recorder.start.side_effect = RuntimeError("disk unavailable")
    service.mission_recorder = recorder if recorder_available else None
    mocker.patch("isar.robot.robot_service.robot_start_mission", return_value=None)
    mocker.patch(
        "isar.robot.robot_service.robot_monitor_mission",
        return_value=(None, False),
    )
    mission = recording_mission()
    action = service.action_requests.execute_mission

    async def run_once() -> None:
        action.trigger_request(mission)
        loop_task = asyncio.create_task(service._run_main_event_loop())
        while not (action.success.has_event() or action.failure.has_event()):
            await asyncio.sleep(0.01)
        service.signal_exit.set()
        await loop_task

    asyncio.run(run_once())

    assert action.success.has_event()


def test_pause_resume_keeps_one_logical_recording(
    mocked_robot_service: RobotService, mocker: MockerFixture
) -> None:
    service = mocked_robot_service
    recorder = service.mission_recorder = Mock()
    mocker.patch.object(service.robot, "pause", return_value=None)
    mocker.patch.object(service.robot, "resume", return_value=None)
    service._start_recording("mission", "Recording")

    service._handle_robot_action(
        robot_pause_mission, service.action_requests.pause_mission
    )
    service._handle_robot_action(
        robot_resume_mission, service.action_requests.resume_mission
    )

    recorder.start.assert_called_once_with("mission", "Recording")
    recorder.stop.assert_not_called()


def test_terminal_monitor_stops_correct_mission(
    mocked_robot_service: RobotService, mocker: MockerFixture
) -> None:
    service = mocked_robot_service
    recorder = service.mission_recorder = Mock()
    mission = recording_mission()
    service._start_recording("newer-mission", "Recording")
    mocker.patch(
        "isar.robot.robot_service.robot_monitor_mission",
        return_value=(None, False),
    )

    asyncio.run(service._monitor_mission_handler(mission))

    recorder.stop.assert_called_once_with(mission.id, False)
    assert service.recording_mission_id == "newer-mission"


@pytest.fixture
def publisher() -> BlobRecordingPublisher:
    publisher = BlobRecordingPublisher("robot", Mock())
    publisher._container = Mock()
    return publisher


def test_recording_storage_does_not_connect_on_construction(
    mocker: MockerFixture,
) -> None:
    create_client = mocker.patch(
        "isar.storage.recording_publisher.BlobServiceClient.from_connection_string"
    )

    BlobRecordingPublisher("robot", Mock())

    create_client.assert_not_called()


def test_recording_storage_caches_inspection_storage_connection(
    mocker: MockerFixture,
) -> None:
    mocker.patch(
        "isar.storage.recording_publisher.settings.BLOB_STORAGE_CONNECTION_STRING_DATA",
        "inspection-storage",
    )
    mocker.patch("isar.storage.recording_publisher.settings.BLOB_CONTAINER", "kaa")
    create_client = mocker.patch(
        "isar.storage.recording_publisher.BlobServiceClient.from_connection_string"
    )
    publisher = BlobRecordingPublisher("robot", Mock())

    container = publisher._container
    cached_container = publisher._container

    create_client.assert_called_once_with("inspection-storage")
    create_client.return_value.get_container_client.assert_called_once_with("kaa")
    assert container is cached_container


@pytest.fixture
def artifact(tmp_path: Path) -> RecordingArtifact:
    source = tmp_path / "vendor-export.webm"
    source.write_bytes(b"completed footage")
    return RecordingArtifact("front", "camera-key", source, "video/webm")


def test_video_upload_failure_preserves_source(
    publisher: BlobRecordingPublisher, artifact: RecordingArtifact
) -> None:
    container = publisher._container
    container.upload_blob.side_effect = OSError("unavailable")

    with pytest.raises(OSError, match="unavailable"):
        asyncio.run(publisher.publish_video("mission", artifact))

    assert artifact.path.read_bytes() == b"completed footage"


@pytest.mark.parametrize("status", ["Recording", "Processing"])
def test_unfinished_session_is_not_announced_to_sara(
    publisher: BlobRecordingPublisher, status: Any
) -> None:
    session = RecordingSession[CameraRecording](
        run_id="mission",
        status=status,
        cameras={
            "front": CameraRecording(
                camera_id="front",
                key="front",
                status="Ready",
                artifact_reference="mission/front.mp4",
            )
        },
    )

    asyncio.run(publisher.publish_session(session))

    queue: Any = publisher.mqtt_queue
    queue.publish.assert_not_called()


def test_finished_session_announces_ready_cameras_to_sara(
    publisher: BlobRecordingPublisher, mocker: MockerFixture
) -> None:
    mocker.patch(
        "isar.storage.recording_publisher.settings.BLOB_STORAGE_ACCOUNT_DATA", "raw"
    )
    mocker.patch("isar.storage.recording_publisher.settings.BLOB_CONTAINER", "kaa")
    session = RecordingSession[CameraRecording](
        run_id="mission",
        mission_name="Perimeter",
        status="Expired",
        started_at="2026-11-11T10:00:00+00:00",
        ended_at="2026-11-11T11:00:00+00:00",
        cameras={
            "front": CameraRecording(
                camera_id="front",
                key="front",
                status="Ready",
                artifact_reference="mission/front.mp4",
            ),
            "rear": CameraRecording(camera_id="rear", key="rear", status="Expired"),
        },
    )

    asyncio.run(publisher.publish_session(session))

    queue: Any = publisher.mqtt_queue
    queue.publish.assert_called_once()
    payload = json.loads(queue.publish.call_args.kwargs["payload"])
    assert payload["inspection_id"] == "mission-front"
    assert payload["mission_id"] == "mission"
    assert payload["mission_name"] == "Perimeter"
    assert payload["inspection_type"] == "Video"
    assert payload["file_type"] == "mp4"
    assert payload["timestamp"] == "2026-11-11T10:00:00Z"
    assert payload["duration"] == 3600
    assert payload["blob_storage_data_path"] == {
        "storage_account": "raw",
        "blob_container": "kaa",
        "blob_name": "mission/front.mp4",
    }


def test_video_upload_retry_uses_stable_path_and_content(
    publisher: BlobRecordingPublisher, artifact: RecordingArtifact
) -> None:
    container = publisher._container
    container.upload_blob.side_effect = OSError("unavailable")
    with pytest.raises(OSError, match="unavailable"):
        asyncio.run(publisher.publish_video("mission", artifact))
    uploads: list[tuple[str, bytes, bool, str]] = []

    def capture_upload(name: str, data: BinaryIO, **options: Any) -> None:
        uploads.append(
            (
                name,
                data.read(),
                options["overwrite"],
                options["content_settings"].content_type,
            )
        )

    container.upload_blob.side_effect = capture_upload

    first = asyncio.run(publisher.publish_video("mission", artifact))
    second = asyncio.run(publisher.publish_video("mission", artifact))

    assert first == second == "mission/camera-key.webm"
    assert (
        uploads
        == [("mission/camera-key.webm", b"completed footage", True, "video/webm")] * 2
    )
    assert artifact.path.read_bytes() == b"completed footage"


class DriverCamera(CameraRecording):
    source_codec: str


@pytest.fixture
def recording_session() -> RecordingSession[DriverCamera]:
    return RecordingSession[DriverCamera](
        run_id="mission",
        status="Ready",
        cameras={
            "front": DriverCamera(
                camera_id="front",
                key="front",
                status="Ready",
                source_codec="H264",
                artifact_reference="mission/front.mp4",
            )
        },
    )


def test_manifest_translates_driver_references(
    publisher: BlobRecordingPublisher, recording_session: RecordingSession[DriverCamera]
) -> None:
    asyncio.run(publisher.publish_session(recording_session))

    container: Any = publisher._container
    name, content = container.upload_blob.call_args.args
    assert name == "mission/session.json"
    assert json.loads(content) == {
        "runId": "mission",
        "status": "Ready",
        "isarId": "robot",
        "gaps": [],
        "cameras": {
            "front": {
                "cameraId": "front",
                "key": "front",
                "status": "Ready",
                "sourceCodec": "H264",
                "blobName": "mission/front.mp4",
            }
        },
    }


def test_manifest_publication_preserves_driver_state(
    publisher: BlobRecordingPublisher, recording_session: RecordingSession[DriverCamera]
) -> None:
    original = recording_session.model_dump()

    asyncio.run(publisher.publish_session(recording_session))

    assert recording_session.model_dump() == original


def test_manifest_serializes_pose_samples_and_segment_timings(
    publisher: BlobRecordingPublisher, recording_session: RecordingSession[DriverCamera]
) -> None:
    recording_session.pose_samples = [
        PoseSample(
            received_at="2026-11-27T10:00:03+00:00",
            source_timestamp="2026-11-27T10:00:02+00:00",
            pose=RecordingPose.from_alitra(stub_pose()),
            map_name="test_map",
            confidence=0.85,
        )
    ]
    recording_session.cameras["front"].segment_timings = [
        SegmentTiming(
            segment_index=1,
            video_start_seconds=0.0,
            duration_seconds=12.5,
            capture_start_at="2026-11-27T10:00:01+00:00",
        )
    ]

    asyncio.run(publisher.publish_session(recording_session))

    container: Any = publisher._container
    _, content = container.upload_blob.call_args.args
    published = json.loads(content)
    assert published["poseSamples"] == [
        {
            "receivedAt": "2026-11-27T10:00:03+00:00",
            "sourceTimestamp": "2026-11-27T10:00:02+00:00",
            "pose": {
                "position": {"x": 0.0, "y": 0.0, "z": 0.0},
                "orientation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
                "frame": "asset",
            },
            "mapName": "test_map",
            "confidence": 0.85,
        }
    ]
    assert published["cameras"]["front"]["segmentTimings"] == [
        {
            "segmentIndex": 1,
            "videoStartSeconds": 0.0,
            "durationSeconds": 12.5,
            "captureStartAt": "2026-11-27T10:00:01+00:00",
        }
    ]
