import isar.state_machine.states.monitor as Monitor
import isar.state_machine.states.returning_home as ReturningHome
from isar.models.events import EmptyMessage
from isar.models.mqtt_queue import MissionResultStatus
from isar.state_machine.output_events import OutputEvent
from isar.state_machine.state import (
    Branch,
    EventHandler,
    HandlerEffect,
    StateDef,
    TransitionDef,
    TransitionEffect,
    forward_state_parameter,
    forward_transition_parameter,
)
from isar.state_machine.states_enum import States
from robot_interface.models.exceptions.robot_exceptions import ErrorMessage, ErrorReason
from robot_interface.models.mission.mission import Mission
from robot_interface.models.mission.status import MissionStatus

state: StateDef[Mission] = StateDef(
    name=States.StoppingReturnHome,
    handlers=lambda: (
        EventHandler(
            event=lambda e: e.action_requests.stop_mission.failure,
            branches=(
                Branch(
                    ReturningHome.transition_with_existing_mission,
                    side_effects=(
                        HandlerEffect(
                            OutputEvent.mqtt(lambda q: q.publish_mission_result),
                            lambda mission, _: MissionResultStatus(
                                mission.id,
                                MissionStatus.Failed,
                                ErrorMessage(
                                    ErrorReason.RobotActionException,
                                    "Failed to stop ongooing return home mission",
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.action_requests.stop_mission.success,
            branches=(
                Branch(Monitor.transition_and_start_mission, forward_state_parameter),
            ),
        ),
    ),
)


transition_and_stop_return_home: TransitionDef[Mission, Mission] = TransitionDef(
    state,
    forward_transition_parameter,
    side_effects=(
        TransitionEffect(
            OutputEvent.robot_request(lambda a: a.stop_mission),
            lambda _: EmptyMessage(),
        ),
    ),
)
