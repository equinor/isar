import isar.state_machine.states.going_to_lockdown as GoingToLockdown
import isar.state_machine.states.intervention_needed as InterventionNeeded
import isar.state_machine.states.robot_update as RobotUpdate
from isar.models.events import EmptyMessage
from isar.state_machine.output_events import OutputEvent
from isar.state_machine.state import (
    Branch,
    EventHandler,
    HandlerEffect,
    StateDef,
    TransitionDef,
    TransitionEffect,
    forward_transition_parameter,
)
from isar.state_machine.states_enum import States
from robot_interface.models.mission.polygon import Polygon

state: StateDef[list[Polygon]] = StateDef(
    name=States.GoingHomeToUpdateRobot,
    handlers=lambda: (
        EventHandler(
            event=lambda e: e.action_requests.resume_mission.success,
            branches=(),
        ),
        EventHandler(
            event=lambda e: e.action_requests.resume_mission.failure,
            branches=(
                Branch(
                    InterventionNeeded.transition,
                    lambda _, __: "Failed to resume return to home when updating robot",
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.action_requests.return_home.failure,
            branches=(
                Branch(
                    InterventionNeeded.transition,
                    lambda _, __: "Return home to update robot failed",
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.action_requests.return_home.success,
            branches=(
                Branch(
                    RobotUpdate.transition_and_update_exclusion_polygons, lambda p, _: p
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.api_requests.send_to_lockdown.request,
            branches=(
                Branch(
                    GoingToLockdown.transition_with_existing_mission_and_respond_to_api,
                    side_effects=(
                        HandlerEffect(
                            OutputEvent.async_event(lambda a: a.polygon_update_ready),
                            lambda p, _: p,
                        ),
                    ),
                ),
            ),
        ),
    ),
)

transition_with_existing_return_home: TransitionDef[list[Polygon], list[Polygon]] = (
    TransitionDef(
        state,
        forward_transition_parameter,
    )
)


transition_and_start_return_home: TransitionDef[list[Polygon], list[Polygon]] = (
    TransitionDef(
        state,
        forward_transition_parameter,
        side_effects=(
            TransitionEffect(
                OutputEvent.robot_request(lambda a: a.return_home),
                lambda _: EmptyMessage(),
            ),
        ),
    )
)
