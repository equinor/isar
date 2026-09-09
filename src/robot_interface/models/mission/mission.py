from datetime import datetime
from typing import Self

from pydantic import BaseModel, Field, model_validator

from robot_interface.models.mission.status import MissionStatus, TaskStatus
from robot_interface.models.mission.task import TASKS


class Mission(BaseModel):
    id: str = Field(frozen=True)
    tasks: list[TASKS] = Field(default_factory=list, frozen=True)
    name: str = Field(frozen=True)
    robot_mission_id: str | None = Field(default=None, frozen=True, pattern=r"\S")
    start_time: datetime | None = Field(default=None, frozen=True)

    @model_validator(mode="after")
    def validate_stored_mission(self) -> Self:
        if self.robot_mission_id is not None and self.tasks:
            raise ValueError("Stored missions cannot contain inspection tasks")
        return self

    def _get_unfinished_tasks(self) -> list[TASKS]:
        return [
            t
            for t in self.tasks
            if t.status
            not in [
                TaskStatus.Failed,
                TaskStatus.Successful,
            ]
        ]

    def is_failed(self) -> bool:
        return self.get_status_from_tasks() == MissionStatus.Failed

    def is_successful(self) -> bool:
        return self.get_status_from_tasks() == MissionStatus.Successful

    def get_status_from_tasks(self) -> MissionStatus:
        """Determine the outcome of a mission whose tasks have all finished."""
        if self._get_unfinished_tasks():
            return MissionStatus.InProgress
        task_statuses = [task.status for task in self.tasks]
        if not task_statuses or all(
            status == TaskStatus.Failed for status in task_statuses
        ):
            return MissionStatus.Failed
        return MissionStatus.Successful
