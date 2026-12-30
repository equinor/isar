from __future__ import annotations

import json
from dataclasses import dataclass, field
from threading import Lock, Thread
from typing import Any

import pytest
from paho.mqtt import client as mqtt
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode
from pydantic import ValidationError
from pytest_mock import MockerFixture

from isar.config.settings import Settings, robot_settings
from isar.models.events import Events
from isar.services.mission_queue.mission_claiming import _has_required_capabilities
from isar.services.mission_queue.mission_queue_service import MissionQueueService
from isar.services.service_connections.mqtt import mqtt_client as mqtt_client_module
from isar.services.service_connections.mqtt.mqtt_client import MqttClient
from isar.state_machine.states_enum import States
from robot_interface.models.mission.mission import Mission
from tests.wait import wait_until


def _mission(mission_id: str) -> Mission:
    return Mission(id=mission_id, name=mission_id)


class FakePahoClient:
    def __init__(self, broker: InMemoryMqttBroker) -> None:
        self._broker = broker
        self._connected = False
        self.subscriptions: set[str] = set()
        self.on_connect: Any = None
        self.on_disconnect: Any = None
        self.on_message: Any = None

    def enable_logger(self, logger: Any = None) -> None:
        pass

    def username_pw_set(self, username: str, password: str | None = None) -> None:
        pass

    def tls_set(self, ca_certs: str | None = None) -> None:
        pass

    def connect(self, host: str, port: int = 1883) -> None:
        self._connected = True
        self._broker.register(self)
        if self.on_connect is not None:
            self.on_connect(
                self,
                None,
                {},
                ReasonCode(PacketTypes.CONNACK, identifier=0),
                None,
            )

    def loop_start(self) -> None:
        pass

    def loop_stop(self) -> None:
        self._connected = False
        self._broker.unregister(self)

    def is_connected(self) -> bool:
        return self._connected

    def subscribe(self, topic: str, qos: int = 0) -> tuple[int, int]:
        self._broker.subscribe(self, topic)
        return (0, 1)

    def publish(
        self,
        topic: str,
        payload: str | bytes | None = None,
        qos: int = 0,
        retain: bool = False,
        properties: Properties | None = None,
    ) -> None:
        self._broker.publish(
            topic=topic,
            payload=payload or "",
            qos=qos,
            retain=retain,
            properties=properties,
        )


@dataclass
class InMemoryMqttBroker:
    drop_once_topics: set[str] = field(default_factory=set)
    published_messages: list[mqtt.MQTTMessage] = field(default_factory=list)
    _clients: list[FakePahoClient] = field(default_factory=list)
    _retained: dict[str, mqtt.MQTTMessage] = field(default_factory=dict)
    _lock: Lock = field(default_factory=Lock)

    def create_client(self, *args: Any, **kwargs: Any) -> FakePahoClient:
        return FakePahoClient(self)

    def register(self, client: FakePahoClient) -> None:
        with self._lock:
            if client not in self._clients:
                self._clients.append(client)

    def unregister(self, client: FakePahoClient) -> None:
        with self._lock:
            if client in self._clients:
                self._clients.remove(client)

    def subscribe(self, client: FakePahoClient, topic: str) -> None:
        with self._lock:
            client.subscriptions.add(topic)
            retained_to_deliver = [
                msg
                for retained_topic, msg in self._retained.items()
                if mqtt.topic_matches_sub(topic, retained_topic)
            ]
        for msg in retained_to_deliver:
            if client.on_message is not None:
                client.on_message(client, None, msg)

    def publish(
        self,
        topic: str,
        payload: str | bytes,
        qos: int = 0,
        retain: bool = False,
        properties: Properties | None = None,
    ) -> None:
        msg = mqtt.MQTTMessage(topic=topic.encode("utf-8"))
        msg.payload = payload.encode("utf-8") if isinstance(payload, str) else payload
        msg.qos = qos
        msg.retain = retain
        msg.properties = properties

        with self._lock:
            self.published_messages.append(msg)
            if topic in self.drop_once_topics:
                self.drop_once_topics.remove(topic)
                return
            if retain:
                self._retained[topic] = msg
            targets = [
                c
                for c in self._clients
                if c.is_connected()
                and any(mqtt.topic_matches_sub(sub, topic) for sub in c.subscriptions)
            ]

        for client in targets:
            if client.on_message is not None:
                client.on_message(client, None, msg)


class IsarQueueInstance:
    def __init__(
        self,
        isar_id: str,
        area_id: str = "area-1",
        plant_short_name: str = "KAA",
        initial_state: States = States.Home,
    ) -> None:
        self.config = Settings(
            ISAR_ID=isar_id,
            ROBOT_NAME=f"robot-{isar_id}",
            PLANT_SHORT_NAME=plant_short_name,
            INSPECTION_AREA_ID=area_id,
            MQTT_SSL_ENABLED=False,
            FSM_SLEEP_TIME=0.005,
            MISSION_QUEUE_REFRESH_INTERVAL=0.02,
            CLAIM_MISSION_MAX_JITTER=0.0,
            CLAIM_MISSION_TIMEOUT=0.05,
            CLAIM_MISSION_MAX_RETRIES=3,
            CLAIM_MISSION_CACHE_TTL=30.0,
        )
        self.events = Events()
        self.events.current_state.update(initial_state)
        self.queue_service = MissionQueueService(
            self.events,
            config=self.config,
        )
        self.mqtt_client = MqttClient(
            mqtt_queue=self.events.mqtt_queue,
            external_mission_queue_updated=self.events.external_mission_queue_updated,
            external_mission_queues=self.events.external_mission_queues,
            incoming_mission_claim=self.events.incoming_mission_claim,
            mission_claim_response=self.events.mission_claim_response,
            config=self.config,
        )
        self.mqtt_thread = Thread(
            target=self.mqtt_client.run,
            name=f"MQTT-{isar_id}",
            daemon=True,
        )

    def start(self) -> None:
        self.mqtt_thread.start()
        wait_until(self.mqtt_client.client.is_connected, timeout=5.0)
        self.queue_service.start()

    def stop(self) -> None:
        self.queue_service.stop()
        self.mqtt_client.stop()
        if self.queue_service.is_alive():
            self.queue_service.join(timeout=5.0)
        if self.mqtt_thread.is_alive():
            self.mqtt_thread.join(timeout=5.0)

    def schedule(self, mission_id: str) -> None:
        schedule_event = self.events.api_requests.schedule_mission
        schedule_event.trigger_request(_mission(mission_id))
        response = schedule_event.response.consume_event(timeout=5)
        assert response is not None
        assert response.success is True


def _latest_published_queue_ids(
    broker: InMemoryMqttBroker, topic: str
) -> list[str] | None:
    for msg in reversed(broker.published_messages):
        if msg.topic == topic:
            result: list[str] = json.loads(msg.payload)["mission_queue_ids"]
            return result
    return None


def test_idle_instance_claims_tail_mission_from_busy_peer(
    mocker: MockerFixture,
) -> None:
    broker = InMemoryMqttBroker()
    mocker.patch.object(mqtt_client_module, "Client", side_effect=broker.create_client)

    instance_a = IsarQueueInstance("isar-a")
    instance_b = IsarQueueInstance("isar-b")

    instance_a.start()
    try:
        for mission_id in ("m-1", "m-2", "m-3"):
            instance_a.schedule(mission_id)

        wait_until(
            lambda: (
                _latest_published_queue_ids(
                    broker, instance_a.config.TOPIC_ISAR_MISSION_QUEUE
                )
                == ["m-1", "m-2", "m-3"]
            ),
            timeout=5.0,
        )

        instance_b.start()

        # Instance B receives retained [m-2, m-3], claims tail mission (m-3),
        # and promotes it to mission_ready_event
        wait_until(
            lambda: (
                (m := instance_b.events.async_events.mission_ready.check()) is not None
                and m.id == "m-3"
            ),
            timeout=5.0,
        )

        # Instance A no longer has m-3 in its published queue
        wait_until(
            lambda: (
                _latest_published_queue_ids(
                    broker, instance_a.config.TOPIC_ISAR_MISSION_QUEUE
                )
                == ["m-1", "m-2"]
            ),
            timeout=5.0,
        )
        assert (
            ready_a := instance_a.events.async_events.mission_ready.check()
        ) is not None
        assert ready_a.id == "m-1"
    finally:
        instance_a.stop()
        instance_b.stop()


def test_competing_idle_instances_do_not_duplicate_mission(
    mocker: MockerFixture,
) -> None:
    broker = InMemoryMqttBroker()
    mocker.patch.object(mqtt_client_module, "Client", side_effect=broker.create_client)

    instance_a = IsarQueueInstance("isar-a")
    instance_b = IsarQueueInstance("isar-b")
    instance_c = IsarQueueInstance("isar-c")

    instance_a.start()
    instance_b.start()
    instance_c.start()
    try:
        for mission_id in ("m-1", "m-2"):
            instance_a.schedule(mission_id)

        def one_peer_claimed_m2() -> bool:
            b_ready = instance_b.events.async_events.mission_ready.check()
            c_ready = instance_c.events.async_events.mission_ready.check()
            b_has = b_ready is not None and b_ready.id == "m-2"
            c_has = c_ready is not None and c_ready.id == "m-2"
            return b_has or c_has

        wait_until(one_peer_claimed_m2, timeout=5.0)
        wait_until(
            lambda: (
                _latest_published_queue_ids(
                    broker, instance_a.config.TOPIC_ISAR_MISSION_QUEUE
                )
                == ["m-1"]
            ),
            timeout=5.0,
        )

        # Ensure m-2 was claimed by strictly one peer (no duplication)
        b_ready = instance_b.events.async_events.mission_ready.check()
        c_ready = instance_c.events.async_events.mission_ready.check()
        claimed_ids = [m.id for m in (b_ready, c_ready) if m is not None]
        assert claimed_ids == ["m-2"]
    finally:
        instance_a.stop()
        instance_b.stop()
        instance_c.stop()


def test_dropped_claim_response_recovers_via_idempotent_retry(
    mocker: MockerFixture,
) -> None:
    broker = InMemoryMqttBroker()
    mocker.patch.object(mqtt_client_module, "Client", side_effect=broker.create_client)

    instance_a = IsarQueueInstance("isar-a")
    instance_b = IsarQueueInstance("isar-b")
    broker.drop_once_topics.add(instance_b.config.TOPIC_ISAR_CLAIM_MISSION_RESPONSE)

    instance_a.start()
    instance_b.start()
    try:
        for mission_id in ("m-1", "m-2"):
            instance_a.schedule(mission_id)

        # Despite the first response being dropped, B retries with the same handover_id
        # and A serves m-2 from recent_handovers
        wait_until(
            lambda: (
                (m := instance_b.events.async_events.mission_ready.check()) is not None
                and m.id == "m-2"
            ),
            timeout=5.0,
        )
        assert not broker.drop_once_topics
    finally:
        instance_a.stop()
        instance_b.stop()


def test_claim_respects_robot_state_and_capabilities(mocker: MockerFixture) -> None:
    mocker.patch.object(robot_settings, "CAPABILITIES", ["take_image"])
    events = Events()
    service = MissionQueueService(events)

    assert service._in_valid_state_to_claim_mission() is False

    events.current_state.update(States.Monitor)
    assert service._in_valid_state_to_claim_mission() is False

    events.current_state.update(States.Home)
    assert service._in_valid_state_to_claim_mission() is True

    events.current_state.update(States.ReturningHome)
    assert service._in_valid_state_to_claim_mission() is True

    assert _has_required_capabilities([], robot_settings.CAPABILITIES) is True
    assert (
        _has_required_capabilities(["take_image"], robot_settings.CAPABILITIES) is True
    )
    assert (
        _has_required_capabilities(["take_thermal_image"], robot_settings.CAPABILITIES)
        is False
    )


@pytest.mark.parametrize(
    ("plant_b", "area_b"),
    [
        ("KAA", "area-2"),
        ("OTHER", "area-1"),
        ("KAA", ""),
    ],
)
def test_instances_in_different_plant_or_area_do_not_claim(
    mocker: MockerFixture,
    plant_b: str,
    area_b: str,
) -> None:
    broker = InMemoryMqttBroker()
    mocker.patch.object(mqtt_client_module, "Client", side_effect=broker.create_client)

    area_a = "" if area_b == "" else "area-1"
    instance_a = IsarQueueInstance("isar-a", area_id=area_a, plant_short_name="KAA")
    instance_b = IsarQueueInstance("isar-b", area_id=area_b, plant_short_name=plant_b)

    instance_a.start()
    instance_b.start()
    try:
        for mission_id in ("m-1", "m-2"):
            instance_a.schedule(mission_id)

        wait_until(
            lambda: (
                _latest_published_queue_ids(
                    broker, instance_a.config.TOPIC_ISAR_MISSION_QUEUE
                )
                == ["m-1", "m-2"]
            ),
            timeout=5.0,
        )

        assert instance_b.events.external_mission_queues == {}
        assert instance_b.events.async_events.mission_ready.check() is None
    finally:
        instance_a.stop()
        instance_b.stop()


@pytest.mark.parametrize("bad_value", ["a/b", "a+b", "a#b"])
def test_invalid_mqtt_topic_characters_rejected_in_settings(bad_value: str) -> None:
    with pytest.raises(ValidationError):
        Settings(PLANT_SHORT_NAME=bad_value)
    with pytest.raises(ValidationError):
        Settings(INSPECTION_AREA_ID=bad_value)


def test_robot_claims_cached_peer_mission_when_becoming_home(
    mocker: MockerFixture,
) -> None:
    broker = InMemoryMqttBroker()
    mocker.patch.object(mqtt_client_module, "Client", side_effect=broker.create_client)

    instance_a = IsarQueueInstance("isar-a", initial_state=States.Home)
    instance_b = IsarQueueInstance("isar-b", initial_state=States.Monitor)

    instance_a.start()
    instance_b.start()
    try:
        for mission_id in ("m-1", "m-2"):
            instance_a.schedule(mission_id)

        # Wait until B has cached A's queue update while still busy in Monitor
        wait_until(
            lambda: "isar-a" in instance_b.events.external_mission_queues,
            timeout=5.0,
        )
        assert instance_b.events.async_events.mission_ready.check() is None

        # Clear the notification flag to simulate a stale/consumed update before B
        # transitions to Home with no new MQTT message from A
        instance_b.events.external_mission_queue_updated.clear_event()
        instance_b.events.current_state.update(States.Home)

        wait_until(
            lambda: (
                (m := instance_b.events.async_events.mission_ready.check()) is not None
                and m.id == "m-2"
            ),
            timeout=5.0,
        )
    finally:
        instance_a.stop()
        instance_b.stop()
