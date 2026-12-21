import isar.state_machine.states.going_home_to_update_robot as GoingHomeToUpdateRobot
import isar.state_machine.states.going_to_lockdown as GoingToLockdown
import isar.state_machine.states.resuming_return_home as ResumingReturnHome
import isar.state_machine.states.returning_home as ReturningHome
import isar.state_machine.states.stopping_paused_return_home as StoppingPausedReturnHome
import isar.state_machine.states.stopping_return_home_due_to_maintenance as StoppingReturnHomeDueToMaintenance
from isar.models.events import EmptyMessage
from isar.state_machine.output_events import OutputEvent
from isar.state_machine.state import (
    Branch,
    EventHandler,
    HandlerEffect,
    StateDef,
    TransitionDef,
    forward_event,
)
from isar.state_machine.states_enum import States

state: StateDef[None] = StateDef(
    name=States.ReturnHomePaused,
    handlers=lambda: (
        EventHandler(
            event=lambda e: e.async_events.polygon_update_ready,
            branches=(
                Branch(
                    GoingHomeToUpdateRobot.transition_with_existing_return_home,
                    forward_event,
                    side_effects=(
                        HandlerEffect(
                            OutputEvent.robot_request(lambda a: a.resume_mission),
                            lambda _, __: EmptyMessage(),
                        ),
                    ),
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.api_requests.resume_mission.request,
            branches=(
                Branch(
                    ResumingReturnHome.transition_and_resume_return_home_and_respond_to_api
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.async_events.battery_below_mission_threshold,
            branches=(Branch(ReturningHome.transition_with_existing_mission),),
        ),
        EventHandler(
            event=lambda e: e.async_events.mission_ready,
            branches=(
                Branch(
                    StoppingPausedReturnHome.transition_and_stop_return_home,
                    forward_event,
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
                            OutputEvent.robot_request(lambda a: a.resume_mission),
                            lambda _, __: EmptyMessage(),
                        ),
                    ),
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.api_requests.set_maintenance_mode.request,
            branches=(
                Branch(
                    StoppingReturnHomeDueToMaintenance.transition_and_stop_return_home
                ),
            ),
        ),
    ),
)

transition: TransitionDef[None, None] = TransitionDef(state)
