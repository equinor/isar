import re
from http import HTTPStatus
from typing import ClassVar
from unittest import mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
from pytest_mock import MockerFixture

from isar.apis.models.models import ControlMissionResponse
from isar.apis.models.start_mission_definition import StopMissionDefinition
from isar.config.settings import robot_settings
from isar.models.events import EmptyMessage, EventConflictError, EventTimeoutError
from isar.services.utilities.scheduling_utilities import SchedulingUtilities
from isar.state_machine.state import State
from isar.state_machine.state_machine import StateMachine
from isar.state_machine.states_enum import States
from robot_interface.models.mission.mission import Mission
from tests.test_mocks.mission_definition import DummyMissionDefinition

dummy_mission = DummyMissionDefinition.default_mission
dummy_mission_stopped = DummyMissionDefinition.stopped_mission

mock_return_unknown_status = mock.Mock(return_value=States.UnknownStatus)
mock_return_robot_home_then_monitor = mock.Mock(
    side_effect=[States.Home, States.Monitor]
)
mock_return_monitor = mock.Mock(return_value=States.Monitor)
mock_return_paused = mock.Mock(return_value=States.Paused)
mock_return_home = mock.Mock(return_value=States.Home)
mock_void = mock.Mock()

dummy_task = dummy_mission.tasks[0]
dummy_start_mission_response = DummyMissionDefinition.dummy_start_mission_response
dummy_control_mission_response = ControlMissionResponse(success=True)
dummy_stopped_control_mission_response = ControlMissionResponse(success=True)
mock_return_control_mission_response = mock.Mock(
    return_value=dummy_control_mission_response
)
mock_return_stopped_control_mission_response = mock.Mock(
    return_value=dummy_stopped_control_mission_response
)
mock_queue_timeout_error = mock.Mock(side_effect=EventTimeoutError)

dummy_stopped_with_mission_id_control_mission_response = ControlMissionResponse(
    success=True
)
mock_return_control_mission_stop_wrong_id_response = mock.Mock(
    return_value=ControlMissionResponse(success=False, failure_reason="")
)


class TestStartMission:
    schedule_start_mission_path = "/schedule/schedule-mission"
    dummy_start_mission_definition = (
        DummyMissionDefinition.dummy_start_mission_definition
    )
    dummy_start_mission_content: ClassVar[dict] = {
        "mission_definition": dummy_start_mission_definition
    }
    dummy_start_mission_definition_image_and_thermal: ClassVar[dict] = {
        "mission_definition": DummyMissionDefinition.dummy_start_mission_definition_image_and_thermal
    }

    @mock.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    @mock.patch.object(SchedulingUtilities, "schedule_mission", mock_void)
    def test_schedule_mission(self, client: TestClient) -> None:
        response = client.post(
            url=self.schedule_start_mission_path,
            json=jsonable_encoder(self.dummy_start_mission_content),
        )
        assert response.status_code == HTTPStatus.OK

    def test_incomplete_request(self, client: TestClient) -> None:
        response = client.post(url=self.schedule_start_mission_path, json={})
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    @mock.patch.object(
        SchedulingUtilities,
        "_verify_valid_state",
        mock.Mock(side_effect=HTTPException(status_code=HTTPStatus.CONFLICT)),
    )
    def test_state_machine_in_conflicting_state(self, client: TestClient) -> None:
        response = client.post(
            url=self.schedule_start_mission_path,
            json=jsonable_encoder(self.dummy_start_mission_content),
        )
        assert response.status_code == HTTPStatus.CONFLICT

    @mock.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    @mock.patch.object(SchedulingUtilities, "_send_command", mock_queue_timeout_error)
    def test_schedule_mission_timeout(self, client: TestClient) -> None:
        response = client.post(
            url=self.schedule_start_mission_path,
            json=jsonable_encoder(self.dummy_start_mission_content),
        )
        assert response.status_code == HTTPStatus.CONFLICT
        assert response.json() == {
            "detail": "State machine has entered a state which cannot schedule a mission"
        }

    @mock.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    @mock.patch("isar.config.settings.robot_settings.CAPABILITIES", [])
    @mock.patch.object(SchedulingUtilities, "schedule_mission", mock_void)
    def test_robot_not_capable(self, client: TestClient) -> None:
        response = client.post(
            url=self.schedule_start_mission_path,
            json=jsonable_encoder(
                self.dummy_start_mission_definition_image_and_thermal
            ),
        )
        assert response.status_code == HTTPStatus.BAD_REQUEST
        response_detail = response.json()["detail"]
        assert re.match(
            "Bad Request - Robot is not capable of performing mission.", response_detail
        )
        assert re.search("take_thermal_image", response_detail)
        assert re.search("take_image", response_detail)

    def test_start_stored_mission(
        self, client: TestClient, mocker: MockerFixture
    ) -> None:
        mocker.patch.object(robot_settings, "CAPABILITIES", ["stored_mission"])
        start = mocker.patch.object(SchedulingUtilities, "schedule_mission")

        response = client.post(
            self.schedule_start_mission_path,
            json={
                "mission_definition": {
                    "id": "run-id",
                    "name": "Weekly diagnostic",
                    "robot_mission_id": "DiagnosticRoutine",
                }
            },
        )

        assert response.status_code == HTTPStatus.OK
        assert response.json() == {
            "id": "run-id",
            "tasks": [],
        }
        start.assert_called_once_with(
            mission=Mission(
                id="run-id",
                name="Weekly diagnostic",
                robot_mission_id="DiagnosticRoutine",
                tasks=[],
            )
        )

    @pytest.mark.parametrize(
        ("definition", "capabilities", "expected_status"),
        [
            ({"robot_mission_id": "DiagnosticRoutine"}, [], HTTPStatus.BAD_REQUEST),
            (
                {"robot_mission_id": " \t"},
                ["stored_mission"],
                HTTPStatus.UNPROCESSABLE_ENTITY,
            ),
            (
                {"robot_mission_id": ""},
                ["stored_mission"],
                HTTPStatus.UNPROCESSABLE_ENTITY,
            ),
            ({"tasks": []}, ["stored_mission"], HTTPStatus.BAD_REQUEST),
        ],
    )
    def test_invalid_stored_mission_does_not_start(
        self,
        client: TestClient,
        mocker: MockerFixture,
        definition: dict,
        capabilities: list[str],
        expected_status: HTTPStatus,
    ) -> None:
        mocker.patch.object(robot_settings, "CAPABILITIES", capabilities)
        start = mocker.patch.object(SchedulingUtilities, "schedule_mission")
        response = client.post(
            self.schedule_start_mission_path,
            json=jsonable_encoder(
                {
                    "mission_definition": {
                        "id": "run-id",
                        "name": "Diagnostic",
                        **definition,
                    }
                }
            ),
        )
        assert response.status_code == expected_status
        start.assert_not_called()

    def test_stored_reference_rejects_inspection_tasks(
        self, client: TestClient, mocker: MockerFixture
    ) -> None:
        start = mocker.patch.object(SchedulingUtilities, "schedule_mission")
        response = client.post(
            self.schedule_start_mission_path,
            json=jsonable_encoder(
                {
                    "mission_definition": {
                        "id": "run-id",
                        "robot_mission_id": "DiagnosticRoutine",
                        "tasks": self.dummy_start_mission_definition.tasks,
                    }
                }
            ),
        )
        assert response.status_code == HTTPStatus.BAD_REQUEST
        start.assert_not_called()


class TestUnscheduleMission:
    schedule_unschedule_mission_path = "/schedule/unschedule-mission"
    mission_id = dummy_mission.id

    def test_unschedule_mission(
        self, client: TestClient, scheduling_utilities: SchedulingUtilities
    ) -> None:
        with mock.patch.object(
            SchedulingUtilities,
            "_send_command",
            return_value=ControlMissionResponse(success=True),
        ) as send_command:
            response = client.post(
                url=self.schedule_unschedule_mission_path,
                params={"mission_id": self.mission_id},
            )

        assert response.status_code == HTTPStatus.OK
        send_command.assert_called_once_with(
            self.mission_id, scheduling_utilities.api_events.delete_queued_mission
        )

    def test_missing_mission_id(self, client: TestClient) -> None:
        with mock.patch.object(SchedulingUtilities, "_send_command") as send_command:
            response = client.post(url=self.schedule_unschedule_mission_path)

        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        send_command.assert_not_called()

    @mock.patch.object(
        SchedulingUtilities,
        "_send_command",
        mock.Mock(
            return_value=ControlMissionResponse(
                success=False, failure_reason="Mission not found in queue"
            )
        ),
    )
    def test_mission_not_in_queue(self, client: TestClient) -> None:
        response = client.post(
            url=self.schedule_unschedule_mission_path,
            params={"mission_id": self.mission_id},
        )
        assert response.status_code == HTTPStatus.NOT_FOUND
        assert response.json() == {
            "detail": "Failed to delete queued mission - Mission not found in queue"
        }

    @mock.patch.object(
        SchedulingUtilities, "_send_command", mock.Mock(side_effect=EventConflictError)
    )
    def test_previous_request_pending(self, client: TestClient) -> None:
        response = client.post(
            url=self.schedule_unschedule_mission_path,
            params={"mission_id": self.mission_id},
        )
        assert response.status_code == HTTPStatus.CONFLICT
        assert response.json() == {
            "detail": "Previous delete queued mission request is still being processed"
        }

    @mock.patch.object(SchedulingUtilities, "_send_command", mock_queue_timeout_error)
    def test_unschedule_mission_timeout(self, client: TestClient) -> None:
        response = client.post(
            url=self.schedule_unschedule_mission_path,
            params={"mission_id": self.mission_id},
        )
        assert response.status_code == HTTPStatus.CONFLICT
        assert response.json() == {
            "detail": "State machine took too long to respond to delete queued mission request"
        }


class TestPauseMission:
    schedule_pause_mission_path = "/schedule/pause-mission"

    @mock.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    @mock.patch.object(
        SchedulingUtilities, "_send_command", mock_return_control_mission_response
    )
    def test_pause_mission(self, client: TestClient) -> None:
        response = client.post(url=self.schedule_pause_mission_path)
        assert response.status_code == HTTPStatus.OK
        assert response.json() == jsonable_encoder(dummy_control_mission_response)

    @mock.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    @mock.patch.object(SchedulingUtilities, "_send_command", mock_queue_timeout_error)
    def test_pause_mission_timeout(self, client: TestClient) -> None:
        response = client.post(url=self.schedule_pause_mission_path)
        assert response.status_code == HTTPStatus.CONFLICT
        assert response.json() == {
            "detail": "State machine has entered a state which cannot pause a mission"
        }


class TestResumeMission:
    schedule_resume_mission_path = "/schedule/resume-mission"

    @mock.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    @mock.patch.object(
        SchedulingUtilities, "_send_command", mock_return_control_mission_response
    )
    def test_resume_mission(self, client: TestClient) -> None:
        response = client.post(url=self.schedule_resume_mission_path)
        assert response.status_code == HTTPStatus.OK
        assert response.json() == jsonable_encoder(dummy_control_mission_response)

    @mock.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    @mock.patch.object(SchedulingUtilities, "_send_command", mock_queue_timeout_error)
    def test_resume_mission_timeout(self, client: TestClient) -> None:
        response = client.post(url=self.schedule_resume_mission_path)
        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        assert response.json() == {
            "detail": "Internal Server Error - Failed to resume mission"
        }


class TestStopMission:
    schedule_stop_mission_path = "/schedule/stop-mission"

    @mock.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    @mock.patch.object(
        SchedulingUtilities,
        "_send_command",
        mock_return_stopped_control_mission_response,
    )
    def test_stop_mission(
        self,
        client: TestClient,
    ) -> None:
        response = client.post(
            url=self.schedule_stop_mission_path,
            json=jsonable_encoder({"mission_id": StopMissionDefinition(mission_id="")}),
        )
        assert response.status_code == HTTPStatus.OK
        assert response.json() == jsonable_encoder(
            dummy_stopped_control_mission_response
        )

    @mock.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    @mock.patch.object(SchedulingUtilities, "_send_command", mock_queue_timeout_error)
    def test_stop_mission_timeout(self, client: TestClient) -> None:
        response = client.post(
            url=self.schedule_stop_mission_path,
            json=jsonable_encoder({"mission_id": StopMissionDefinition(mission_id="")}),
        )
        assert response.status_code == HTTPStatus.CONFLICT

    @mock.patch.object(
        SchedulingUtilities, "_verify_valid_state", lambda self, event: None
    )
    @mock.patch.object(
        SchedulingUtilities,
        "_send_command",
        mock_return_control_mission_stop_wrong_id_response,
    )
    def test_stop_mission_with_mission_id(self, client: TestClient) -> None:
        response = client.post(
            url=self.schedule_stop_mission_path,
            json=jsonable_encoder(
                {"mission_id": StopMissionDefinition(mission_id=str(uuid4()))}
            ),
        )
        assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE


class TestInfoRobotSettings:
    def test_info_robot_settings(self, client: TestClient) -> None:
        response = client.get(url="/info/robot-settings")
        assert response.status_code == HTTPStatus.OK


class TestNonMissionEndpoints:
    @pytest.mark.parametrize(
        ("path", "command_response"),
        [
            ("/schedule/return-home", EmptyMessage()),
            ("/schedule/release-intervention-needed", EmptyMessage()),
            ("/schedule/lockdown", ControlMissionResponse(success=True)),
            ("/schedule/release-lockdown", EmptyMessage()),
            (
                "/schedule/maintenance-mode",
                ControlMissionResponse(success=True),
            ),
            ("/schedule/release-maintenance-mode", EmptyMessage()),
        ],
    )
    def test_endpoint_succeeds(
        self,
        client: TestClient,
        mocker: MockerFixture,
        path: str,
        command_response: object,
    ) -> None:
        mocker.patch.object(
            SchedulingUtilities, "_send_command", return_value=command_response
        )

        response = client.post(url=path)

        assert response.status_code == HTTPStatus.OK

    @pytest.mark.parametrize(
        "path",
        [
            "/schedule/return-home",
            "/schedule/release-intervention-needed",
            "/schedule/lockdown",
            "/schedule/release-lockdown",
            "/schedule/maintenance-mode",
            "/schedule/release-maintenance-mode",
        ],
    )
    def test_endpoint_conflict_when_previous_request_pending(
        self,
        client: TestClient,
        mocker: MockerFixture,
        path: str,
    ) -> None:
        mocker.patch.object(
            SchedulingUtilities, "_send_command", side_effect=EventConflictError
        )

        response = client.post(url=path)

        assert response.status_code == HTTPStatus.CONFLICT

    @pytest.mark.parametrize(
        ("path", "expected_detail"),
        [
            (
                "/schedule/return-home",
                "State machine has entered a state which cannot start a return home mission",
            ),
            (
                "/schedule/release-intervention-needed",
                "Cannot release intervention needed as it is not in intervention needed state",
            ),
            (
                "/schedule/lockdown",
                "Cannot send robot to lockdown as it is already in lockdown",
            ),
            (
                "/schedule/release-lockdown",
                "Cannot release robot from lockdown as it is not in lockdown",
            ),
            (
                "/schedule/maintenance-mode",
                "Cannot send robot to maintenance as it is already in maintenance",
            ),
            (
                "/schedule/release-maintenance-mode",
                "Cannot release robot from maintenance as it is not in maintenance",
            ),
        ],
    )
    def test_endpoint_timeout_returns_conflict(
        self,
        client: TestClient,
        mocker: MockerFixture,
        path: str,
        expected_detail: str,
    ) -> None:
        mocker.patch.object(
            SchedulingUtilities, "_send_command", side_effect=EventTimeoutError
        )

        response = client.post(url=path)

        assert response.status_code == HTTPStatus.CONFLICT
        assert response.json() == {"detail": expected_detail}

    @pytest.mark.parametrize(
        "path",
        [
            "/schedule/return-home",
            "/schedule/release-intervention-needed",
            "/schedule/release-lockdown",
            "/schedule/release-maintenance-mode",
        ],
    )
    def test_invalid_state_rejects_non_prioritized_endpoints(
        self,
        client: TestClient,
        state_machine: StateMachine,
        all_states_dict: dict[States, State],
        path: str,
    ) -> None:
        state_machine.current_state = all_states_dict[States.Offline]

        response = client.post(url=path)

        assert response.status_code == HTTPStatus.CONFLICT

    def test_maintenance_mode_failure_reason_returns_conflict(
        self,
        client: TestClient,
        mocker: MockerFixture,
    ) -> None:
        mocker.patch.object(
            SchedulingUtilities,
            "_send_command",
            return_value=ControlMissionResponse(
                success=False,
                failure_reason="Cannot enter maintenance mode",
            ),
        )

        response = client.post(url="/schedule/maintenance-mode")

        assert response.status_code == HTTPStatus.CONFLICT
        assert response.json() == {
            "detail": "Conflict attempting to set maintenance mode"
        }
