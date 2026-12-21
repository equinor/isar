import isar.state_machine.states.going_home_to_update_robot as GoingHomeToUpdateRobot
import isar.state_machine.states.monitor as Monitor
import isar.state_machine.states.returning_home as ReturningHome
from isar.state_machine.state import (
    Branch,
    EventHandler,
    StateDef,
    TransitionDef,
    forward_event,
)
from isar.state_machine.states_enum import States

state: StateDef[None] = StateDef(
    name=States.AwaitNextMission,
    handlers=lambda: (
        EventHandler(
            event=lambda e: e.async_events.polygon_update_ready,
            branches=(
                Branch(
                    GoingHomeToUpdateRobot.transition_and_start_return_home,
                    forward_event,
                ),
            ),
        ),
        EventHandler(
            event=lambda e: e.async_events.mission_ready,
            branches=(
                Branch(
                    Monitor.transition_and_start_mission,
                    forward_event,
                ),
            ),
        ),
    ),
    default_transition=lambda: ReturningHome.transition_and_return_home,
)

transition: TransitionDef[None, None] = TransitionDef(state)
