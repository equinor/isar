import atexit
import logging
import os
import time
from tempfile import NamedTemporaryFile
from threading import Event as ThreadEvent
from typing import Any

import backoff
from backoff.types import Details
from paho.mqtt import client as mqtt
from paho.mqtt.client import Client
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode
from pydantic import ValidationError

from isar.config.settings import Settings, settings
from isar.models.events import EmptyMessage, Event
from isar.models.mqtt_queue import (
    IncomingMissionClaim,
    MissionClaimRequest,
    MissionClaimResponse,
    MQTTQueue,
    MQTTQueueMessage,
    SimpleMissionQueue,
)


def _on_success(data: Details) -> None:
    logging.getLogger("mqtt_client").info("Connected to MQTT Broker")
    logging.getLogger("mqtt_client").debug(
        f"Elapsed time: {data['elapsed']}, Tries: {data['tries']}"
    )


def _on_backoff(data: Details) -> None:
    if "wait" in data:
        logging.getLogger("mqtt_client").warning(
            f"Failed to connect, retrying in {data['wait']} seconds"
        )


def _on_giveup(data: Details) -> None:
    logging.getLogger("mqtt_client").error(
        "Failed to connect to MQTT Broker within set backoff strategy."
    )


def _remove_file(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


# paho wants a path, not the certificate itself, so an inline certificate has to
# be spilled to disk. Cached by content so that constructing several clients does
# not leave a file behind for each of them, and removed when ISAR exits.
# The deployments run with a read-only root filesystem and an emptyDir at /tmp,
# which is where this lands.
_inline_certificate_paths: dict[str, str] = {}


def _write_inline_certificate(certificate: str) -> str:
    if certificate in _inline_certificate_paths:
        return _inline_certificate_paths[certificate]

    with NamedTemporaryFile(mode="w", suffix=".pem", delete=False) as certificate_file:
        certificate_file.write(certificate)

    _inline_certificate_paths[certificate] = certificate_file.name
    atexit.register(_remove_file, certificate_file.name)

    return certificate_file.name


class MqttClient:
    def __init__(
        self,
        mqtt_queue: MQTTQueue,
        external_mission_queue_updated: Event[EmptyMessage],
        external_mission_queues: dict[str, SimpleMissionQueue],
        incoming_mission_claim: Event[IncomingMissionClaim],
        mission_claim_response: Event[MissionClaimResponse],
        config: Settings = settings,
    ) -> None:
        self.logger = logging.getLogger("mqtt_client")
        self.logger.setLevel("INFO")
        self._settings: Settings = config
        self.signal_exit: ThreadEvent = ThreadEvent()
        self.mqtt_queue: MQTTQueue = mqtt_queue
        self.external_mission_queue_updated: Event[EmptyMessage] = (
            external_mission_queue_updated
        )
        self.external_mission_queues: dict[str, SimpleMissionQueue] = (
            external_mission_queues
        )
        self.incoming_mission_claim: Event[IncomingMissionClaim] = (
            incoming_mission_claim
        )
        self.mission_claim_response: Event[MissionClaimResponse] = (
            mission_claim_response
        )

        username: str = self._settings.MQTT_USERNAME
        password: str = ""
        try:
            password = os.environ["ISAR_MQTT_PASSWORD"]
        except KeyError:
            self.logger.warning(
                "Failed to retrieve ISAR_MQTT_PASSWORD from environment. Attempting "
                "with empty string as password."
            )

        self.host: str = self._settings.MQTT_HOST

        # Fix for mqtt running on localhost in docker
        if "IS_DOCKER" in os.environ and self.host == "localhost":
            self.host = "host.docker.internal"

        self.port: int = self._settings.MQTT_PORT

        self.client: Client = Client(
            protocol=mqtt.MQTTv5, callback_api_version=CallbackAPIVersion.VERSION2
        )

        self.client.enable_logger(logger=self.logger)

        dirname = os.path.dirname(__file__)

        if self._settings.MQTT_SSL_ENABLED:
            self.client.tls_set(ca_certs=self._resolve_ca_certificate(dirname))

        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message

        self.client.username_pw_set(username=username, password=password)

        # This removes the ISAR_ID from the settings path
        _, _, queue_updated_path = self._settings.TOPIC_ISAR_QUEUE_UPDATED.split(
            "/", maxsplit=2
        )
        self.queue_updated_topic: str | None = (
            f"isar/+/{queue_updated_path}"
            if self._settings.INSPECTION_AREA_ID
            else None
        )

    def stop(self) -> None:
        self.signal_exit.set()

    def _resolve_ca_certificate(self, dirname: str) -> str:
        """Determine which CA certificate to verify the broker certificate against.

        Parameters
        ----------
        dirname : str
            Directory of this module, used to locate the bundled certificate.

        Returns
        -------
        str
            Path to the CA certificate to use.
        """
        if self._settings.MQTT_CA_CERT:
            return _write_inline_certificate(self._settings.MQTT_CA_CERT)

        if self._settings.MQTT_CA_CERT_PATH:
            return self._settings.MQTT_CA_CERT_PATH

        return os.path.join(dirname, "../../../config/certs/ca-cert.pem")

    def run(self) -> None:
        self.connect(host=self.host, port=self.port)
        self.client.loop_start()

        while not self.signal_exit.is_set():
            time.sleep(0)  # avoid CPU spin
            if not self.client.is_connected():
                continue
            item: MQTTQueueMessage = self.mqtt_queue.get(timeout=1)
            if item is None:
                continue

            self.logger.debug("Publishing message to topic: %s", item.topic)
            self.client.publish(
                topic=item.topic,
                payload=item.payload,
                qos=item.qos,
                retain=item.retain,
                properties=item.properties,
            )

        self.client.loop_stop()

    def on_connect(
        self,
        client: Any,
        userdata: Any,
        flags: dict[str, Any],
        reason_code: ReasonCode,
        properties: Properties | None,
    ) -> None:
        self.logger.info(f"Connected: {reason_code}")
        if self.queue_updated_topic is not None:
            self.client.subscribe(self.queue_updated_topic)
        self.client.subscribe(self._settings.TOPIC_ISAR_CLAIM_MISSION, qos=1)
        self.client.subscribe(self._settings.TOPIC_ISAR_CLAIM_MISSION_RESPONSE, qos=1)

    def on_message(
        self,
        client: Client,
        userdata: Any,
        message: mqtt.MQTTMessage,
    ) -> None:
        if message.topic == self._settings.TOPIC_ISAR_CLAIM_MISSION:
            self._handle_claim_request(message)
            return

        if message.topic == self._settings.TOPIC_ISAR_CLAIM_MISSION_RESPONSE:
            self._handle_claim_response(message)
            return

        if (
            self.queue_updated_topic is None
            or message.topic == self._settings.TOPIC_ISAR_QUEUE_UPDATED
            or not mqtt.topic_matches_sub(self.queue_updated_topic, message.topic)
        ):
            return

        try:
            queue_update = SimpleMissionQueue.from_mqtt_message(message)
        except ValidationError as e:
            self.logger.warning(
                "Received invalid queue update message on topic %s: %s",
                message.topic,
                e,
            )
            return

        if queue_update.isar_id == self._settings.ISAR_ID:
            return

        self.external_mission_queues[queue_update.isar_id] = queue_update
        self.external_mission_queue_updated.update(EmptyMessage())

    def _handle_claim_request(self, message: mqtt.MQTTMessage) -> None:
        props = message.properties
        response_topic: str | None = (
            getattr(props, "ResponseTopic", None) if props is not None else None
        )
        if not response_topic:
            self.logger.warning(
                "Received mission claim request without MQTTv5 ResponseTopic"
            )
            return

        correlation_data: bytes | None = getattr(props, "CorrelationData", None)
        try:
            claim_request = MissionClaimRequest.model_validate_json(message.payload)
        except ValidationError as e:
            self.logger.warning("Received invalid mission claim request: %s", e)
            return

        self.incoming_mission_claim.trigger_event(
            IncomingMissionClaim(
                request=claim_request,
                response_topic=response_topic,
                correlation_data=correlation_data,
            )
        )

    def _handle_claim_response(self, message: mqtt.MQTTMessage) -> None:
        try:
            claim_response = MissionClaimResponse.model_validate_json(message.payload)
        except ValidationError as e:
            self.logger.warning("Received invalid mission claim response: %s", e)
            return

        self.mission_claim_response.trigger_event(claim_response)

    def on_disconnect(
        self,
        client: Client,
        ignored: Any,
        disconnectFlags: mqtt.DisconnectFlags,
        reasonCode: ReasonCode,
        properties: Properties | None,
    ) -> None:
        self.logger.warning(f"Unexpected disconnect: {reasonCode}.")

    @backoff.on_exception(
        backoff.expo,
        ConnectionRefusedError,
        max_time=300,
        on_success=_on_success,
        on_backoff=_on_backoff,
        on_giveup=_on_giveup,
    )
    def connect(self, host: str, port: int) -> None:
        self.logger.info("Attempting to connect to MQTT Broker")
        self.logger.info("Host: %s, Port: %s", host, port)
        self.client.connect(host=host, port=port)
