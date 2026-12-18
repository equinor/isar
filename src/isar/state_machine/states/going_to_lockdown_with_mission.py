import isar.state_machine.states.intervention_needed as InterventionNeeded
import isar.state_machine.states.lockdown_with_mission as LockdownWithMission
import isar.state_machine.states.stopping_return_home as StoppingReturnHome
from isar.apis.models.models import ControlMissionResponse
from isar.models.events import AbortedMission, EmptyMessage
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
from robot_interface.models.mission.status import MissionStatus

state: StateDef[AbortedMission] = StateDef(
    name=States.GoingToLockdownWithMission,
    handlers=lambda: (
        EventHandler(
            event=lambda e: e.api_requests.release_from_lockdown.request,
            branches=(
                Branch(
                    StoppingReturnHome.transition_and_stop_return_home,
                    lambda mission, __: mission,
                    side_effects=(
                        HandlerEffect(
                            OutputEvent.api_response(lambda a: a.release_from_lockdown),
                            lambda _, __: ControlMissionResponse(success=True),
                        ),
                    ),
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.action_requests.return_home.failure,
            branches=(
                Branch(
                    InterventionNeeded.transition,
                    lambda _, __: "Lockdown mission failed",
                    side_effects=(
                        HandlerEffect(
                            OutputEvent.mqtt(lambda q: q.publish_mission_result),
                            lambda mission, error: MissionResultStatus(
                                mission.id, MissionStatus.Failed, error
                            ),
                        ),
                    ),
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.action_requests.resume_mission.failure,
            branches=(
                Branch(
                    InterventionNeeded.transition,
                    lambda _, __: "Failed to resume return to home mission",
                    side_effects=(
                        HandlerEffect(
                            OutputEvent.mqtt(lambda q: q.publish_mission_result),
                            lambda mission, _: MissionResultStatus(
                                mission.id,
                                MissionStatus.Failed,
                                ErrorMessage(
                                    ErrorReason.RobotActionException,
                                    "Failed to resume lockdown mission",
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.action_requests.return_home.success,
            branches=(
                Branch(
                    LockdownWithMission.transition,
                    forward_state_parameter,
                ),
            ),
        ),
    ),
)


_respond: TransitionEffect[AbortedMission] = TransitionEffect(
    OutputEvent.api_response(lambda a: a.send_to_lockdown),
    lambda _: ControlMissionResponse(success=True),
)
_request_return_home: TransitionEffect[AbortedMission] = TransitionEffect(
    OutputEvent.robot_request(lambda a: a.return_home),
    lambda _: EmptyMessage(),
)

transition_with_existing_return_home_and_respond_to_api: TransitionDef[
    AbortedMission, AbortedMission
] = TransitionDef(state, forward_transition_parameter, side_effects=(_respond,))
transition_and_start_return_home: TransitionDef[AbortedMission, AbortedMission] = (
    TransitionDef(
        state, forward_transition_parameter, side_effects=(_request_return_home,)
    )
)
