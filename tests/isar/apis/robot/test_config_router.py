import re
from http import HTTPStatus
from unittest import mock

from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient

from isar.models.events import EventTimeoutError
from isar.services.utilities.scheduling_utilities import SchedulingUtilities
from robot_interface.models.mission.polygon import Polygon, Position2D

dummy_polygon: Polygon = Polygon(
    zmin=0.0,
    zmax=1.0,
    positions=[
        Position2D(x=0.0, y=0.0),
        Position2D(x=1.0, y=0.0),
        Position2D(x=1.0, y=1.0),
        Position2D(x=0.0, y=1.0),
    ],
)

mock_queue_timeout_error = mock.Mock(side_effect=EventTimeoutError)
mock_void = mock.Mock()

update_polygon_path = "/config/update-exclusion-polygons"


class TestUpdateExclusionPolygons:

    @mock.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    @mock.patch.object(SchedulingUtilities, "_send_command", mock_void)
    @mock.patch(
        "isar.config.settings.robot_settings.CAPABILITIES", ["exclusion_polygons"]
    )
    def test_update_exclusion_polygons(self, client: TestClient) -> None:
        response = client.post(
            url=update_polygon_path, json=jsonable_encoder([dummy_polygon])
        )
        assert response.status_code == HTTPStatus.OK

    @mock.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    @mock.patch.object(SchedulingUtilities, "_send_command", mock_queue_timeout_error)
    @mock.patch(
        "isar.config.settings.robot_settings.CAPABILITIES", ["exclusion_polygons"]
    )
    def test_update_exclusion_polygons_timeout(self, client: TestClient) -> None:
        response = client.post(
            url=update_polygon_path, json=jsonable_encoder([dummy_polygon])
        )
        assert response.status_code == HTTPStatus.CONFLICT
        assert response.json() == {
            "detail": "Cannot update exclusion polygons as the robot is not in a valid state"
        }

    @mock.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    @mock.patch("isar.config.settings.robot_settings.CAPABILITIES", [])
    @mock.patch.object(SchedulingUtilities, "_send_command", mock_void)
    def test_robot_not_capable_of_updating_exclusion_polygons(
        self, client: TestClient
    ) -> None:
        response = client.post(
            url=update_polygon_path,
            json=jsonable_encoder([dummy_polygon]),
        )
        assert response.status_code == HTTPStatus.BAD_REQUEST
        response_detail = response.json()["detail"]
        assert re.match(
            "Bad Request - Robot is not able to update exclusion polygons.",
            response_detail,
        )
