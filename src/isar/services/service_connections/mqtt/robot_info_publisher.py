import time
from datetime import UTC, datetime

from isar.config.settings import robot_settings, settings
from isar.models.mqtt_queue import MQTTQueue
from robot_interface.telemetry.payloads import RobotInfoPayload


class RobotInfoPublisher:
    def __init__(self, mqtt_queue: MQTTQueue):
        self.mqtt_queue: MQTTQueue = mqtt_queue

    def run(self) -> None:
        while True:
            payload: RobotInfoPayload = RobotInfoPayload(
                isar_id=settings.ISAR_ID,
                robot_name=settings.ROBOT_NAME,
                robot_model=robot_settings.ROBOT_MODEL,  # type: ignore
                robot_serial_number=settings.SERIAL_NUMBER,
                robot_asset=settings.PLANT_SHORT_NAME,
                inspection_area_id=settings.INSPECTION_AREA_ID,
                documentation=settings.DOCUMENTATION,
                host=settings.API_HOST_VIEWED_EXTERNALLY,
                port=settings.API_PORT,
                capabilities=robot_settings.CAPABILITIES,
                timestamp=datetime.now(UTC),
            )

            self.mqtt_queue.publish(
                topic=settings.TOPIC_ISAR_ROBOT_INFO,
                payload=payload.model_dump_json(),
            )

            time.sleep(settings.ROBOT_INFO_PUBLISH_INTERVAL)
