import logging
import signal
import sys
from logging import Logger
from threading import Event, Thread
from typing import Any

import isar
from isar.apis.api import API
from isar.config.log import setup_loggers
from isar.config.open_telemetry import instrument_fastapi, setup_open_telemetry
from isar.config.settings import robot_settings, settings
from isar.models.events import Events
from isar.modules import ApplicationContainer, get_injector
from isar.robot.robot_inspection_service import RobotInspectionService
from isar.robot.robot_service import RobotService
from isar.services.mission_queue.mission_queue_service import MissionQueueService
from isar.services.service_connections.mqtt.mqtt_client import MqttClient
from isar.services.service_connections.mqtt.robot_info_publisher import (
    RobotInfoPublisher,
)
from isar.shutdown import stop_telemetry_publishers
from isar.state_machine.state_machine import StateMachine
from robot_interface.models.inspection.inspection import Inspection
from robot_interface.models.mission.mission import Mission
from robot_interface.robot_interface import RobotInterface
from robot_interface.telemetry.mqtt_client import (
    MqttTelemetryPublisher,
    TelemetryParameters,
)


def print_setting(
    setting: str = "", value: Any = "", fillchar: str = " ", width: int = 48
) -> None:
    separator = ": " if value != "" else ""
    text = setting.ljust(22, fillchar) + separator + str(value)
    print("*", text.ljust(width - 4, fillchar), "*")


def print_startup_info() -> None:
    logger: Logger = logging.getLogger("main")
    logger.info("""
         __   ________   ___        ________
        / /  / ______/  /   |      / ____  /
       / /  / /_____   / /| |     / /___/ /
      / /  /_____  /  / __  |    / __  __/
     / /  ______/ /  / /  | |   / /  | |
    /_/  /_______/  /_/   |_|  /_/   |_|

""")

    def print_setting(setting: str = "", value: Any = "", fillchar: str = " ") -> None:
        separator = ": " if value != "" else ""
        logger.info(setting + separator + str(value))

    logger.info(
        f"Integration and Supervisory control of Autonomous Robots - Version: {isar.__version__}\n"
    )

    print_setting("ISAR settings")
    print_setting("ISAR ID", settings.ISAR_ID)
    print_setting("Robot package", settings.ROBOT_PACKAGE)
    print_setting("Robot name", settings.ROBOT_NAME)
    print_setting("Running on port", settings.API_PORT)
    print_setting("Using local storage", settings.STORAGE_LOCAL_ENABLED)
    print_setting("Using blob storage", settings.STORAGE_BLOB_ENABLED)
    print_setting("Blob storage account data", settings.BLOB_STORAGE_ACCOUNT_DATA)
    print_setting("Using async inspection uploading", settings.UPLOAD_INSPECTIONS_ASYNC)
    print_setting("Installation code", settings.PLANT_SHORT_NAME)
    print_setting("Robot capabilities", robot_settings.CAPABILITIES)


def _start_threads(
    injector: ApplicationContainer,
    mission_queue_service: MissionQueueService,
    threads: list[Thread],
    service_threads: list[Thread],
    telemetry_threads: list[MqttTelemetryPublisher],
) -> None:
    state_machine: StateMachine = injector.state_machine()
    robot_interface: RobotInterface = injector.robot_interface()
    events: Events = injector.events()
    robot_service: RobotService = injector.robot_service()
    inspection_service: RobotInspectionService = injector.inspection_service()

    api: API = injector.api()
    api_thread: Thread = Thread(target=api.server.run, name="ISAR API", daemon=True)
    api_thread.start()
    threads.append(api_thread)

    api.wait_for_api_server_ready()

    state_machine_thread: Thread = Thread(
        target=state_machine.run, name="ISAR State Machine", daemon=True
    )
    state_machine_thread.start()
    threads.append(state_machine_thread)
    service_threads.append(state_machine_thread)

    inspection_service_thread: Thread = Thread(
        target=inspection_service.run, name="Inspection service", daemon=True
    )
    inspection_service_thread.start()
    threads.append(inspection_service_thread)
    service_threads.append(inspection_service_thread)

    mission_queue_service.start()
    threads.append(mission_queue_service)
    service_threads.append(mission_queue_service)

    robot_service_thread: Thread = Thread(
        target=robot_service.run, name="Robot service", daemon=True
    )
    robot_service_thread.start()
    threads.append(robot_service_thread)
    service_threads.append(robot_service_thread)

    if settings.UPLOAD_INSPECTIONS_ASYNC:

        def inspections_callback(inspection: Inspection, mission: Mission) -> None:
            state_machine.events.upload_inspection_event.trigger_event(
                (inspection, mission)
            )

        inspection_service.register_and_monitor_inspection_callback(
            inspections_callback
        )

    mqtt_client: MqttClient = MqttClient(
        mqtt_queue=events.mqtt_queue,
        external_mission_queue_updated=events.external_mission_queue_updated,
        external_mission_queues=events.external_mission_queues,
        incoming_mission_claim=events.incoming_mission_claim,
        mission_claim_response=events.mission_claim_response,
    )

    mqtt_thread: Thread = Thread(
        target=mqtt_client.run, name="ISAR MQTT Client", daemon=True
    )
    mqtt_thread.start()
    threads.append(mqtt_thread)

    robot_info_publisher: RobotInfoPublisher = RobotInfoPublisher(
        mqtt_queue=events.mqtt_queue
    )
    robot_info_thread: Thread = Thread(
        target=robot_info_publisher.run,
        name="ISAR Robot Info Publisher",
        daemon=True,
    )
    robot_info_thread.start()
    threads.append(robot_info_thread)

    telemetry_params: list[TelemetryParameters] = (
        robot_interface.get_telemetry_publishers()
    )
    for telemetry_parameter in telemetry_params:
        telemetry_thread = MqttTelemetryPublisher(
            events.mqtt_queue, telemetry_parameter
        )
        telemetry_threads.append(telemetry_thread)
        telemetry_thread.start()
        threads.append(telemetry_thread)

    utility_threads: list[Thread] = robot_interface.get_utility_threads()
    for utility_thread in utility_threads:
        utility_thread.start()
        threads.append(utility_thread)


def start() -> None:
    injector: ApplicationContainer = get_injector()

    setup_loggers()
    setup_open_telemetry()
    instrument_fastapi(injector.api().app)
    logger: Logger = logging.getLogger("main")

    print_startup_info()

    api: API = injector.api()
    state_machine: StateMachine = injector.state_machine()
    robot_service: RobotService = injector.robot_service()
    inspection_service: RobotInspectionService = injector.inspection_service()
    mission_queue_service: MissionQueueService = MissionQueueService(injector.events())
    threads: list[Thread] = []
    service_threads: list[Thread] = []
    telemetry_threads: list[MqttTelemetryPublisher] = []
    shutdown_requested = Event()

    def request_shutdown(*_: Any) -> None:
        shutdown_requested.set()

    exit_code = 0
    try:
        _start_threads(
            injector, mission_queue_service, threads, service_threads, telemetry_threads
        )
        signal.signal(signal.SIGTERM, request_shutdown)
        signal.signal(signal.SIGINT, request_shutdown)

        while not shutdown_requested.is_set():
            for thread in threads:
                if not thread.is_alive():
                    logger.critical(
                        "Thread '%s' failed - ISAR shutting down", thread.name
                    )
                    exit_code = 1
                    shutdown_requested.set()
                    break

            shutdown_requested.wait(settings.FSM_SLEEP_TIME)
    finally:
        api.server.should_exit = True
        state_machine.terminate()
        mission_queue_service.stop()
        robot_service.stop()
        inspection_service.stop()
        for thread in service_threads:
            thread.join(timeout=10.0)  # Give time to upload any remaining inspections
        if not stop_telemetry_publishers(telemetry_threads):
            exit_code = 1
        if robot_service.mission_recorder is not None:
            robot_service.mission_recorder.close()

    sys.exit(exit_code)
