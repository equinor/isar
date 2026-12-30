from dataclasses import dataclass
from datetime import datetime

from alitra import Pose, Position
from pydantic import BaseModel

from isar.models.status import IsarStatus
from isar.storage.storage_interface import BlobStoragePath
from robot_interface.models.exceptions.robot_exceptions import ErrorReason
from robot_interface.models.mission.status import MissionStatus, TaskStatus
from robot_interface.models.mission.task import TaskTypes
from robot_interface.models.robots.battery_state import BatteryState


class CloudHealthPayload(BaseModel):
    isar_id: str
    robot_name: str
    timestamp: datetime


class TelemetryPosePayload(BaseModel):
    pose: Pose


class TelemetryBatteryPayload(BaseModel):
    battery_level: float
    battery_state: BatteryState | None = None


class TelemetryObstacleStatusPayload(BaseModel):
    obstacle_status: bool


class TelemetryPressurePayload(BaseModel):
    pressure_level: float


@dataclass
class DocumentInfo:
    name: str
    url: str


class IsarStatusPayload(BaseModel):
    isar_id: str
    robot_name: str
    status: IsarStatus
    timestamp: datetime


class RobotInfoPayload(BaseModel):
    isar_id: str
    robot_name: str
    robot_model: str
    robot_serial_number: str
    robot_asset: str
    inspection_area_id: str
    documentation: list[DocumentInfo]
    host: str
    port: int
    capabilities: list[str]
    timestamp: datetime


class MissionQueuePayload(BaseModel):
    isar_id: str
    robot_name: str
    mission_queue_ids: list[str]


class MissionPayload(BaseModel):
    isar_id: str
    robot_name: str
    mission_id: str | None = None
    status: MissionStatus | None = None
    error_reason: ErrorReason | None = None
    error_description: str | None = None
    timestamp: datetime


class MissionAbortedPayload(BaseModel):
    isar_id: str
    robot_name: str
    mission_id: str | None = None
    timestamp: datetime
    reason: str | None = None


class TaskPayload(BaseModel):
    isar_id: str
    robot_name: str
    mission_id: str | None = None
    task_id: str | None = None
    status: TaskStatus | None = None
    task_type: TaskTypes | None = None
    error_reason: ErrorReason | None = None
    error_description: str | None = None
    timestamp: datetime


class AcousticMetadataPayload(BaseModel):
    snr_value: float
    leak_rate: float
    leak_rate_unit: str
    sound_pressure_level_at_sensor_db: float | None = None
    sound_pressure_level_at_source_db: float
    distance_to_source: float
    result: str
    frequency_from: float
    frequency_to: float


class InspectionResultPayload(BaseModel):
    isar_id: str
    robot_name: str
    inspection_id: str
    mission_id: str
    mission_name: str
    blob_storage_data_path: BlobStoragePath
    installation_code: str
    tag_id: str | None = None
    inspection_type: str | None = None
    inspection_description: str | None = None
    required_analysis: list[str] | None = None
    timestamp: datetime
    robot_pose: Pose | None = None
    target_position: Position | None = None
    file_type: str
    duration: float | None = None
    acoustic_metadata: AcousticMetadataPayload | None = None


class InspectionValuePayload(BaseModel):
    isar_id: str
    robot_name: str
    inspection_id: str
    blob_storage_data_path: BlobStoragePath
    installation_code: str
    tag_id: str | None = None
    inspection_type: str | None = None
    inspection_description: str | None = None
    value: float
    unit: str
    decimal_places: int | None = None
    x: float
    y: float
    z: float
    timestamp: datetime
    robot_pose: Pose
    target_position: Position | None = None


class StartUpMessagePayload(BaseModel):
    isar_id: str
    timestamp: datetime


class InterventionNeededPayload(BaseModel):
    isar_id: str
    robot_name: str
    reason: str
    timestamp: datetime
