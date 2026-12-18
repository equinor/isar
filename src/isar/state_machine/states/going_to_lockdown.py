import isar.state_machine.states.intervention_needed as InterventionNeeded
import isar.state_machine.states.lockdown as Lockdown
import isar.state_machine.states.returning_home as ReturningHome
from isar.apis.models.models import ControlMissionResponse
from isar.models.events import EmptyMessage
from isar.state_machine.output_events import OutputEvent
from isar.state_machine.state import (
    Branch,
    EventHandler,
    HandlerEffect,
    StateDef,
    TransitionDef,
    TransitionEffect,
)
from isar.state_machine.states_enum import States

state: StateDef[None] = StateDef(
    name=States.GoingToLockdown,
    handlers=lambda: (
        EventHandler(
            event=lambda e: e.api_requests.release_from_lockdown.request,
            branches=(
                Branch(
                    ReturningHome.transition_with_existing_mission,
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
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.action_requests.return_home.success,
            branches=(Branch(Lockdown.transition),),
        ),
        EventHandler(
            event=lambda e: e.action_requests.resume_mission.failure,
            branches=(
                Branch(
                    InterventionNeeded.transition,
                    lambda _, __: "Failed to resume return to home mission",
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.action_requests.resume_mission.success,
            branches=(),
        ),
    ),
)


_respond: TransitionEffect[None] = TransitionEffect(
    OutputEvent.api_response(lambda a: a.send_to_lockdown),
    lambda _: ControlMissionResponse(success=True),
)
_request_return_home: TransitionEffect[None] = TransitionEffect(
    OutputEvent.robot_request(lambda a: a.return_home),
    lambda _: EmptyMessage(),
)

transition_with_existing_mission_and_respond_to_api: TransitionDef[None, None] = (
    TransitionDef(state, side_effects=(_respond,))
)
transition_and_start_return_home: TransitionDef[None, None] = TransitionDef(
    state, side_effects=(_request_return_home,)
)
transition_and_start_return_home_and_respond_to_api: TransitionDef[None, None] = (
    TransitionDef(state, side_effects=(_respond, _request_return_home))
)
