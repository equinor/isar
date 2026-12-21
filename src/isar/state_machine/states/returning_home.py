import isar.state_machine.states.going_home_to_update_robot as GoingHomeToUpdateRobot
import isar.state_machine.states.going_to_lockdown as GoingToLockdown
import isar.state_machine.states.going_to_recharging as GoingToRecharging
import isar.state_machine.states.home as Home
import isar.state_machine.states.intervention_needed as InterventionNeeded
import isar.state_machine.states.pausing_return_home as PausingReturnHome
import isar.state_machine.states.stopping_return_home as StoppingReturnHome
import isar.state_machine.states.stopping_return_home_due_to_maintenance as StoppingReturnHomeDueToMaintenance
from isar.config.settings import settings
from isar.models.events import EmptyMessage
from isar.state_machine.output_events import OutputEvent
from isar.state_machine.state import (
    Branch,
    EventHandler,
    StateDef,
    TransitionDef,
    TransitionEffect,
    forward_event,
    forward_transition_parameter,
)
from isar.state_machine.states_enum import States

state: StateDef[int] = StateDef(
    name=States.ReturningHome,
    handlers=lambda: (
        EventHandler(
            event=lambda e: e.async_events.polygon_update_ready,
            branches=(
                Branch(
                    GoingHomeToUpdateRobot.transition_with_existing_return_home,
                    forward_event,
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.api_requests.pause_mission.request,
            branches=(
                Branch(
                    PausingReturnHome.transition_and_pause_return_home_and_respond_to_api
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.action_requests.return_home.failure,
            branches=(
                Branch(
                    InterventionNeeded.transition,
                    lambda _, __: f"Return home failed after {settings.RETURN_HOME_RETRY_LIMIT} attempts",
                    transition_when=lambda retries, _: retries < 1,
                ),
                Branch(
                    transition_and_retry_return_home, lambda retries, _: retries - 1
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.async_events.mission_ready,
            branches=(
                Branch(
                    StoppingReturnHome.transition_and_stop_return_home,
                    forward_event,
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.action_requests.return_home.success,
            branches=(Branch(Home.transition),),
        ),
        EventHandler(
            event=lambda e: e.async_events.battery_below_mission_threshold,
            branches=(Branch(GoingToRecharging.transition_with_existing_return_home),),
        ),
        EventHandler(
            event=lambda e: e.api_requests.send_to_lockdown.request,
            branches=(
                Branch(
                    GoingToLockdown.transition_with_existing_mission_and_respond_to_api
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


transition_and_retry_return_home: TransitionDef[int, int] = TransitionDef(
    state,
    forward_transition_parameter,
    side_effects=(
        TransitionEffect(
            OutputEvent.robot_request(lambda a: a.return_home),
            lambda _: EmptyMessage(),
        ),
    ),
)
_request_return_home: TransitionEffect[None] = TransitionEffect(
    OutputEvent.robot_request(lambda a: a.return_home),
    lambda _: EmptyMessage(),
)
transition_and_return_home: TransitionDef[None, int] = TransitionDef(
    state,
    lambda _: settings.RETURN_HOME_RETRY_LIMIT - 1,
    side_effects=(_request_return_home,),
)
transition_and_return_home_and_respond_to_api: TransitionDef[None, int] = TransitionDef(
    state,
    lambda _: settings.RETURN_HOME_RETRY_LIMIT - 1,
    side_effects=(
        _request_return_home,
        TransitionEffect(
            OutputEvent.api_response(lambda a: a.return_home),
            lambda _: EmptyMessage(),
        ),
    ),
)
transition_with_existing_mission: TransitionDef[None, int] = TransitionDef(
    state, lambda _: settings.RETURN_HOME_RETRY_LIMIT - 1
)
