import logging
import time
from datetime import UTC, datetime
from http import HTTPStatus
from logging import Logger
from typing import Any

import click
import uvicorn
from fastapi import FastAPI, Security
from fastapi.middleware.cors import CORSMiddleware
from fastapi.routing import APIRouter
from pydantic import AnyHttpUrl

from isar.apis.models.models import ControlMissionResponse, ScheduleMissionApiResponse
from isar.apis.robot_control.robot_controller import RobotController
from isar.apis.schedule.scheduling_controller import SchedulingController
from isar.apis.security.authentication import Authenticator
from isar.config.settings import settings
from isar.models.mqtt_queue import MQTTQueue
from robot_interface.telemetry.payloads import StartUpMessagePayload


class API:
    def __init__(
        self,
        authenticator: Authenticator,
        scheduling_controller: SchedulingController,
        robot_controller: RobotController,
        mqtt_queue: MQTTQueue,
        port: int = settings.API_PORT,
    ) -> None:
        self.authenticator: Authenticator = authenticator
        self.scheduling_controller: SchedulingController = scheduling_controller
        self.robot_controller: RobotController = robot_controller
        self.host: str = "0.0.0.0"  # Locking uvicorn to use 0.0.0.0
        self.port: int = port
        self.mqtt_queue: MQTTQueue = mqtt_queue

        self.logger: Logger = logging.getLogger("api")

        self.app: FastAPI = self._create_app()
        self.server = self._setup_server()

    def get_app(self) -> FastAPI:
        return self.app

    def _setup_server(self) -> uvicorn.Server:
        config = uvicorn.Config(
            self.app,
            port=self.port,
            host=self.host,
            reload=False,
            log_config=None,
        )
        return uvicorn.Server(config)

    def wait_for_api_server_ready(self) -> None:
        while not self.server.started:
            time.sleep(0.01)
        self.logger.info("Uvicorn server has been started")
        self._publish_startup_message()

    def _create_app(self) -> FastAPI:
        tags_metadata = [
            {
                "name": "Scheduler",
                "description": "Mission functionality",
            }
        ]
        app = FastAPI(
            openapi_tags=tags_metadata,
            on_startup=[
                self.authenticator.load_config,
                self._log_startup_message,
            ],
            swagger_ui_oauth2_redirect_url="/oauth2-redirect",
            swagger_ui_init_oauth={
                "usePkceWithAuthorizationCodeGrant": True,
                "clientId": settings.AZURE_CLIENT_ID,
            },
        )

        if self.authenticator.should_authenticate():
            backend_cors_origins: list[str | AnyHttpUrl] = [
                f"http://{self.host}:{self.port}"
            ]

            app.add_middleware(
                CORSMiddleware,
                allow_origins=[str(origin) for origin in backend_cors_origins],
                allow_credentials=True,
                allow_methods=["*"],
                allow_headers=["*"],
            )

        app.include_router(router=self._create_scheduler_router())

        app.include_router(router=self._create_info_router())

        app.include_router(router=self._create_media_control_router())

        app.include_router(router=self._create_config_router())

        return app

    def _create_scheduler_router(self) -> APIRouter:
        router: APIRouter = APIRouter(tags=["Scheduler"])

        authentication_dependency: Any = Security(self.authenticator.get_scheme())

        router.add_api_route(
            path="/schedule/schedule-mission",
            endpoint=self.scheduling_controller.schedule_mission,
            methods=["POST"],
            dependencies=[authentication_dependency],
            summary="Schedule the mission provided in JSON format",
            responses={
                HTTPStatus.OK.value: {
                    "description": "Mission succesfully scheduled",
                    "model": ScheduleMissionApiResponse,
                },
                HTTPStatus.UNPROCESSABLE_ENTITY.value: {
                    "description": "Invalid body - The JSON is incorrect",
                },
                HTTPStatus.CONFLICT.value: {
                    "description": "Conflict - Invalid command in the current state",
                },
                HTTPStatus.BAD_REQUEST.value: {
                    "description": "Bad request - Robot does not have the capabilities to perform the mission",
                },
                HTTPStatus.INTERNAL_SERVER_ERROR.value: {
                    "description": "Internal Server Error - Current state of state machine unknown",
                },
            },
        )
        router.add_api_route(
            path="/schedule/unschedule-mission",
            endpoint=self.scheduling_controller.delete_scheduled_mission,
            methods=["POST"],
            dependencies=[authentication_dependency],
            summary="Unschedule the queued mission with the given mission ID",
            responses={
                HTTPStatus.OK.value: {
                    "description": "Mission successfully unscheduled",
                },
                HTTPStatus.UNPROCESSABLE_ENTITY.value: {
                    "description": "Invalid query parameter - mission_id is missing or invalid",
                },
                HTTPStatus.CONFLICT.value: {
                    "description": "Conflict - Mission not found in queue or previous request still processing",
                },
                HTTPStatus.INTERNAL_SERVER_ERROR.value: {
                    "description": "Internal Server Error",
                },
            },
        )
        router.add_api_route(
            path="/schedule/return-home",
            endpoint=self.scheduling_controller.return_home,
            methods=["POST"],
            dependencies=[authentication_dependency],
            summary="Start return home mission",
            responses={
                HTTPStatus.OK.value: {
                    "description": "Return home mission succesfully started",
                    "model": ScheduleMissionApiResponse,
                },
                HTTPStatus.UNPROCESSABLE_ENTITY.value: {
                    "description": "Invalid body - The JSON is incorrect",
                },
                HTTPStatus.CONFLICT.value: {
                    "description": "Conflict - Invalid command in the current state",
                },
                HTTPStatus.INTERNAL_SERVER_ERROR.value: {
                    "description": "Internal Server Error - Current state of state machine unknown",
                },
            },
        )
        router.add_api_route(
            path="/schedule/stop-mission",
            endpoint=self.scheduling_controller.stop_mission,
            methods=["POST"],
            dependencies=[authentication_dependency],
            summary="Stop the current mission",
            responses={
                HTTPStatus.OK.value: {
                    "description": "Mission succesfully stopped",
                    "model": ControlMissionResponse,
                },
                HTTPStatus.UNPROCESSABLE_ENTITY.value: {
                    "description": "Invalid body - The JSON is incorrect",
                },
                HTTPStatus.CONFLICT.value: {
                    "description": "Conflict - Invalid command in the current state",
                },
                HTTPStatus.BAD_REQUEST.value: {
                    "description": "Bad request - Robot does not have the capabilities to perform the mission",
                },
                HTTPStatus.INTERNAL_SERVER_ERROR.value: {
                    "description": "Internal Server Error - Current state of state machine unknown",
                },
            },
        )
        router.add_api_route(
            path="/schedule/pause-mission",
            endpoint=self.scheduling_controller.pause_mission,
            methods=["POST"],
            dependencies=[authentication_dependency],
            summary="Pause the current mission",
            responses={
                HTTPStatus.OK.value: {
                    "description": "Mission succesfully paused",
                    "model": ControlMissionResponse,
                },
                HTTPStatus.CONFLICT.value: {
                    "description": "Conflict - Invalid command in the current state",
                },
                HTTPStatus.INTERNAL_SERVER_ERROR.value: {
                    "description": "Internal Server Error - Current state of state machine unknown",
                },
            },
        )
        router.add_api_route(
            path="/schedule/resume-mission",
            endpoint=self.scheduling_controller.resume_mission,
            methods=["POST"],
            dependencies=[authentication_dependency],
            summary="Resume the currently paused mission - if any",
            responses={
                HTTPStatus.OK.value: {
                    "description": "Mission succesfully resumed",
                    "model": ControlMissionResponse,
                },
                HTTPStatus.CONFLICT.value: {
                    "description": "Conflict - Invalid command in the current state",
                },
                HTTPStatus.INTERNAL_SERVER_ERROR.value: {
                    "description": "Internal Server Error - Current state of state machine unknown",
                },
            },
        )
        router.add_api_route(
            path="/schedule/lockdown",
            endpoint=self.scheduling_controller.lockdown,
            methods=["POST"],
            dependencies=[authentication_dependency],
            summary="Send the robot to dock and ensure that it stays there",
            responses={
                HTTPStatus.OK.value: {"description": "Robot going to dock"},
                HTTPStatus.CONFLICT.value: {
                    "description": "Conflict - Invalid command in the current state"
                },
                HTTPStatus.INTERNAL_SERVER_ERROR.value: {
                    "description": "Internal Server Error - Current state of state machine unknown"
                },
            },
        )
        router.add_api_route(
            path="/schedule/release-lockdown",
            endpoint=self.scheduling_controller.release_lockdown,
            methods=["POST"],
            dependencies=[authentication_dependency],
            summary="Allow the robot to start missions again",
            responses={
                HTTPStatus.OK.value: {
                    "description": "Robot is able to receive missions again"
                },
                HTTPStatus.CONFLICT.value: {
                    "description": "Conflict - Invalid command in the current state"
                },
                HTTPStatus.INTERNAL_SERVER_ERROR.value: {
                    "description": "Internal Server Error - Current state of state machine unknown"
                },
            },
        )
        router.add_api_route(
            path="/schedule/maintenance-mode",
            endpoint=self.scheduling_controller.set_maintenance_mode,
            methods=["POST"],
            dependencies=[authentication_dependency],
            summary="Place the robot in maintenance mode, where it will not run missions before begin released from maintenance mode",
            responses={
                HTTPStatus.OK.value: {
                    "description": "Robot is in maintenance mode and cannot receive missions"
                },
                HTTPStatus.CONFLICT.value: {"description": "Conflict"},
                HTTPStatus.INTERNAL_SERVER_ERROR.value: {
                    "description": "Internal Server Error"
                },
            },
        )
        router.add_api_route(
            path="/schedule/release-maintenance-mode",
            endpoint=self.scheduling_controller.release_maintenance_mode,
            methods=["POST"],
            dependencies=[authentication_dependency],
            summary="Allow the robot to start missions again",
            responses={
                HTTPStatus.OK.value: {
                    "description": "Robot is able to receive missions again"
                },
                HTTPStatus.CONFLICT.value: {"description": "Conflict"},
                HTTPStatus.INTERNAL_SERVER_ERROR.value: {
                    "description": "Internal Server Error"
                },
            },
        )
        router.add_api_route(
            path="/schedule/release-intervention-needed",
            endpoint=self.scheduling_controller.release_intervention_needed,
            methods=["POST"],
            dependencies=[authentication_dependency],
            summary="Release the intervention needed state",
            responses={
                HTTPStatus.OK.value: {
                    "description": "Robot released from intervention needed state"
                },
                HTTPStatus.CONFLICT.value: {
                    "description": "Conflict - Invalid command in the current state"
                },
                HTTPStatus.INTERNAL_SERVER_ERROR.value: {
                    "description": "Internal Server Error - Current state of state machine unknown"
                },
            },
        )

        return router

    def _create_info_router(self) -> APIRouter:
        router: APIRouter = APIRouter(tags=["Info"])

        authentication_dependency: Any = Security(self.authenticator.get_scheme())

        router.add_api_route(
            path="/info/robot-settings",
            endpoint=self.robot_controller.get_info,
            methods=["GET"],
            dependencies=[authentication_dependency],
            summary="Information about the robot-settings",
        )

        return router

    def _create_media_control_router(self) -> APIRouter:
        router: APIRouter = APIRouter(tags=["Media"])

        authentication_dependency: Any = Security(self.authenticator.get_scheme())

        router.add_api_route(
            path="/media/media-stream-config",
            endpoint=self.robot_controller.generate_media_config,
            methods=["GET"],
            dependencies=[authentication_dependency],
            summary="Generates a media stream connection config",
            responses={
                HTTPStatus.OK.value: {
                    "description": "Media stream was successfully generated",
                },
                HTTPStatus.NO_CONTENT.value: {
                    "description": "Robot has no media config",
                },
            },
        )

        return router

    def _create_config_router(self) -> APIRouter:
        router: APIRouter = APIRouter(tags=["Config"])

        authentication_dependency: Any = Security(self.authenticator.get_scheme())

        router.add_api_route(
            path="/config/update-exclusion-polygons",
            endpoint=self.robot_controller.update_exclusion_polygons,
            methods=["POST"],
            dependencies=[authentication_dependency],
            summary="Updates the exclusion polygons in the robot config",
            responses={
                HTTPStatus.OK.value: {
                    "description": "Exclusion polygons were successfully updated",
                },
            },
        )

        return router

    def _log_startup_message(self) -> None:
        address_format = "%s://%s:%d/docs"
        message = f"Uvicorn running on {address_format} (Press CTRL+C to quit)"
        protocol = "http"
        color_message = (
            "Uvicorn running on "
            + click.style(address_format, bold=True)
            + " (Press CTRL+C to quit)"
        )
        self.logger.info(
            message,
            protocol,
            self.host,
            self.port,
            extra={"color_message": color_message},
        )

    def _publish_startup_message(self) -> None:
        payload: StartUpMessagePayload = StartUpMessagePayload(
            isar_id=settings.ISAR_ID,
            timestamp=datetime.now(UTC),
        )

        self.logger.info("Publishing startup message to MQTT broker")

        self.mqtt_queue.publish(
            topic=settings.TOPIC_ISAR_STARTUP,
            payload=payload.model_dump_json(),
            qos=1,
            retain=True,
        )
