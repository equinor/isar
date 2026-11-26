import logging
from http import HTTPStatus

from fastapi import HTTPException
from opentelemetry import trace

from isar.apis.models.models import RobotInfoResponse
from isar.config.settings import robot_settings, settings
from isar.services.utilities.robot_utilities import RobotUtilities
from isar.services.utilities.scheduling_utilities import SchedulingUtilities
from robot_interface.models.mission.polygon import Polygon
from robot_interface.models.robots.media import MediaConfig

tracer = trace.get_tracer(__name__)


class RobotController:
    def __init__(
        self,
        robot_utilities: RobotUtilities,
        scheduling_utilities: SchedulingUtilities,
    ):
        self.robot_utilities: RobotUtilities = robot_utilities
        self.scheduling_utilities: SchedulingUtilities = scheduling_utilities
        self.logger = logging.getLogger("api")

    @tracer.start_as_current_span("generate_media_config")
    def generate_media_config(self) -> MediaConfig:
        media_config: MediaConfig | None = self.robot_utilities.generate_media_config()
        if media_config is None:
            raise HTTPException(
                status_code=204,
                detail="Robot has no media config",
            )
        return media_config

    @tracer.start_as_current_span("get_info")
    def get_info(self) -> RobotInfoResponse:
        return RobotInfoResponse(
            robot_package=settings.ROBOT_PACKAGE,
            isar_id=settings.ISAR_ID,
            robot_name=settings.ROBOT_NAME,
            robot_capabilities=robot_settings.CAPABILITIES,
            robot_map_name=settings.DEFAULT_MAP,
            plant_short_name=settings.PLANT_SHORT_NAME,
        )

    @tracer.start_as_current_span("update_exclusion_polygons")
    def update_exclusion_polygons(self, polygons: list[Polygon]) -> None:
        if "exclusion_polygons" not in robot_settings.CAPABILITIES:
            error_message = (
                "Bad Request - Robot is not able to update exclusion polygons."
            )
            self.logger.error(error_message)
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail=error_message,
            )
        self.scheduling_utilities.update_exclusion_polygons(polygons)
