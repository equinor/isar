from pydantic import BaseModel

from robot_interface.models.mission.task import TaskTypes


class TaskResponse(BaseModel):
    id: str
    tag_id: str | None = None
    type: TaskTypes


class ScheduleMissionApiResponse(BaseModel):
    id: str
    tasks: list[TaskResponse]


class ControlMissionResponse(BaseModel):
    success: bool
    failure_reason: str | None = None


class RobotInfoResponse(BaseModel):
    robot_package: str
    isar_id: str
    robot_name: str
    robot_capabilities: list[str]
    plant_short_name: str
