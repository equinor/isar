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
from robot_interface.models.mission.status import RobotStatus
from tests.isar.state_machine.state_definitions.state_machine_driver import (
    StateMachineDriver,
)

_target: StateDef[str] = StateDef(name=States.Paused, handlers=lambda: ())


def _source(calls: list[str]) -> StateDef[int]:
    to_target: TransitionDef[int, str] = TransitionDef(
        _target,
        lambda value: f"param-{value}",
        side_effects=(
            TransitionEffect(
                OutputEvent(lambda _: calls.append), lambda value: f"transition {value}"
            ),
        ),
    )
    return StateDef(
        name=States.Monitor,
        handlers=lambda: (
            EventHandler(
                event=lambda e: e.async_events.robot_status_update,
                branches=(
                    Branch(
                        to_target,
                        lambda param, _: param + 1,
                        transition_when=lambda _, status: status == RobotStatus.Busy,
                        side_effects=(
                            HandlerEffect(
                                OutputEvent(lambda _: calls.append),
                                lambda param, status: f"handler {param} {status.name}",
                            ),
                            HandlerEffect(
                                OutputEvent(lambda _: calls.append),
                                lambda param, _: f"handler {param} skipped",
                                when=lambda param, _: False,
                            ),
                            HandlerEffect(
                                OutputEvent(lambda _: calls.append),
                                lambda param, status: f"handler {param} second",
                            ),
                        ),
                    ),
                    Branch(
                        to_target,
                        lambda param, _: param + 100,
                        transition_when=lambda _, status: status == RobotStatus.Busy,
                    ),
                ),
            ),
        ),
    )


def test_starts_in_unknown_status(state_machine_driver: StateMachineDriver) -> None:
    assert state_machine_driver.state.name is States.UnknownStatus


def test_first_matching_branch_is_taken_and_side_effects_run_in_order(
    state_machine_driver: StateMachineDriver,
) -> None:
    calls: list[str] = []
    state_machine_driver.enter(_source(calls), 1)

    new_state = state_machine_driver.send(
        state_machine_driver.events.async_events.robot_status_update,
        RobotStatus.Busy,
    )

    assert new_state is States.Paused
    assert state_machine_driver.state.param == "param-2"
    assert calls == ["handler 1 Busy", "handler 1 second", "transition 2"]


def test_event_matching_no_branch_is_consumed_and_ignored(
    state_machine_driver: StateMachineDriver,
) -> None:
    calls: list[str] = []
    state_machine_driver.enter(_source(calls), 1)

    new_state = state_machine_driver.send(
        state_machine_driver.events.async_events.robot_status_update,
        RobotStatus.Available,
    )

    assert new_state is States.Monitor
    assert calls == []
    assert not state_machine_driver.events.async_events.robot_status_update.has_event()


def test_events_not_handled_by_the_state_are_left_in_their_queue(
    state_machine_driver: StateMachineDriver,
) -> None:
    state_machine_driver.enter(_source([]), 1)
    battery_low = (
        state_machine_driver.events.async_events.battery_below_mission_threshold
    )

    new_state = state_machine_driver.send(battery_low, EmptyMessage())

    assert new_state is States.Monitor
    assert not state_machine_driver.state.handles_event(battery_low)
    assert battery_low.has_event()


def test_exit_signal_stops_the_state_without_transitioning(
    state_machine_driver: StateMachineDriver,
) -> None:
    state_machine_driver.machine.signal_exit.trigger_event(EmptyMessage())

    assert state_machine_driver.state.run() is None


def test_clear_event_discards_what_is_waiting_when_the_transition_is_entered(
    state_machine_driver: StateMachineDriver,
) -> None:
    status = state_machine_driver.events.async_events.robot_status_update
    status.trigger_event(RobotStatus.Busy)
    entry: TransitionDef[None, str] = TransitionDef(
        _target,
        side_effects=(
            TransitionEffect(OutputEvent.clear_robot_status(), lambda _: None),
        ),
    )

    entry.run_effects(state_machine_driver.events, None)

    assert not status.has_event()


def test_default_transition_runs_when_no_event_is_triggered(
    state_machine_driver: StateMachineDriver,
) -> None:
    fallback_target: StateDef[None] = StateDef(name=States.Home, handlers=lambda: ())
    source: StateDef[None] = StateDef(
        name=States.AwaitNextMission,
        handlers=lambda: (
            EventHandler(
                event=lambda e: e.async_events.robot_status_update,
                branches=(Branch(TransitionDef(_target, lambda _: "from-event")),),
            ),
        ),
        default_transition=lambda: TransitionDef(fallback_target),
    )

    state_machine_driver.enter(source)
    assert state_machine_driver.step() is States.Home

    state_machine_driver.enter(source)
    assert (
        state_machine_driver.send(
            state_machine_driver.events.async_events.robot_status_update,
            RobotStatus.Busy,
        )
        is States.Paused
    )
