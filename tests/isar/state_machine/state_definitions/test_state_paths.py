"""Ordering rules over every path through the state machine, read from the state definitions."""

from collections.abc import Callable

import pytest
from pytest_mock import MockerFixture

from isar.config.settings import settings
from isar.models.events import APIEvent, Event, Events, RobotActionEvent
from isar.services.service_connections.persistent_memory import RobotStartupMode
from isar.state_machine.state import State
from isar.state_machine.state_machine import (
    Edge,
    StateMachine,
    collect_edges,
    collect_handlers,
)
from isar.state_machine.states import STATE_MODULES
from isar.state_machine.states_enum import States
from tests.isar.state_machine.state_definitions.state_machine_driver import (
    StateMachineDriver,
)
from tests.isar.state_machine.state_definitions.test_state_behaviour import all_cases


def find_invalid_transition_path(
    edges: list[Edge],
    start: States,
    forbidden: Callable[[Edge], bool],
    satisfied_by: Callable[[Edge], bool],
) -> list[Edge] | None:
    """A path from start to a forbidden edge that never passes an edge satisfying the requirement."""
    frontier: list[tuple[States, list[Edge]]] = [(start, [])]
    seen = {start}
    while frontier:
        state, path = frontier.pop()
        for edge in edges:
            if edge.source != state:
                continue
            if forbidden(edge):
                return [*path, edge]
            if satisfied_by(edge):
                continue
            if edge.target not in seen:
                seen.add(edge.target)
                frontier.append((edge.target, [*path, edge]))
    return None


def describe(path: list[Edge]) -> str:
    return " -> ".join(
        f"{e.source.name} [{e.trigger.name if e.trigger is not None else 'default'}]"
        for e in path
    )


def test_forbidden_trigger_takes_precedence_over_effect(events: Events) -> None:
    request = events.api_requests.set_maintenance_mode.request
    response = events.api_requests.set_maintenance_mode.trigger_response
    edge = next(
        edge
        for edge in collect_edges(events)
        if edge.trigger is request and response in edge.effects
    )

    path = find_invalid_transition_path(
        [edge],
        start=edge.source,
        forbidden=lambda e: e.trigger is request,
        satisfied_by=lambda e: response in e.effects,
    )
    assert path == [edge]


def test_behaviour_cases_cover_every_branch(
    events: Events, state_machine_driver: StateMachineDriver
) -> None:
    observed = set()
    for case in all_cases(events):
        state_machine_driver.enter(case.start, case.param)
        target = (
            state_machine_driver.step()
            if case.event is None
            else state_machine_driver.send(case.event, case.expect.message)
        )
        state_machine_driver.outputs()
        trigger_name = case.event.name if case.event is not None else "default"
        observed.add((case.start.name, trigger_name, target))
    declared = {
        (e.source, e.trigger.name if e.trigger is not None else "default", e.target)
        for e in collect_edges(events)
    } | {
        (h.state, h.event.name, h.state)
        for h in collect_handlers(events)
        if not h.branches
    }
    assert declared <= observed, sorted(declared - observed)


def test_mission_result_is_reported_before_a_new_mission_starts(
    events: Events,
) -> None:
    result_publishers = (
        events.mqtt_queue.publish_mission_result,
        events.mqtt_queue.publish_mission_aborted,
    )
    path = find_invalid_transition_path(
        collect_edges(events),
        start=States.Monitor,
        forbidden=lambda e: e.trigger is events.async_events.mission_ready,
        satisfied_by=lambda e: any(effect in result_publishers for effect in e.effects),
    )
    if path is not None:
        pytest.fail(describe(path))


def test_maintenance_api_response_is_sent_after_the_request(
    events: Events,
) -> None:
    edges = collect_edges(events)
    request = events.api_requests.set_maintenance_mode.request
    response = events.api_requests.set_maintenance_mode.trigger_response

    for request_edge in edges:
        if request_edge.trigger is not request or response in request_edge.effects:
            continue

        path = find_invalid_transition_path(
            edges,
            start=request_edge.target,
            forbidden=lambda e: e.trigger is request,
            satisfied_by=lambda e: response in e.effects,
        )
        if path is not None:
            pytest.fail(describe([request_edge, *path]))


def test_send_to_lockdown_api_response_is_sent_after_the_request(
    events: Events,
) -> None:
    edges = collect_edges(events)
    request = events.api_requests.send_to_lockdown.request
    response = events.api_requests.send_to_lockdown.trigger_response

    for request_edge in edges:
        if request_edge.trigger is not request or response in request_edge.effects:
            continue

        path = find_invalid_transition_path(
            edges,
            start=request_edge.target,
            forbidden=lambda e: e.trigger is request,
            satisfied_by=lambda e: response in e.effects,
        )
        if path is not None:
            pytest.fail(describe([request_edge, *path]))


def test_every_robot_action_request_target_handles_outcomes(
    events: Events,
) -> None:
    edges = collect_edges(events)
    handlers = collect_handlers(events)
    actions = {
        name: action
        for name, action in vars(events.action_requests).items()
        if isinstance(action, RobotActionEvent)
    }

    missing: list[str] = []
    for name, action in actions.items():
        targets = {
            edge.target for edge in edges if action.trigger_request in edge.effects
        }
        assert targets, f"No state transition requests action_requests.{name}"
        for target in sorted(targets, key=lambda state: state.name):
            handled_triggers = {h.event for h in handlers if h.state == target}
            if action.failure not in handled_triggers:
                missing.append(f"{target.name} does not handle {action.failure.name}")
            if action.success not in handled_triggers:
                missing.append(f"{target.name} does not handle {action.success.name}")

    assert not missing, "\n".join(missing)


def test_every_api_request_is_eventually_answered(events: Events) -> None:
    edges = collect_edges(events)
    api_events = {
        name: api_event
        for name, api_event in vars(events.api_requests).items()
        if isinstance(api_event, APIEvent)
    }

    def find_unanswered_path(
        start: States,
        request: Event,
        response: Callable,
    ) -> list[Edge] | None:
        stack: list[tuple[States, list[Edge], set[States]]] = [(start, [], {start})]
        while stack:
            state, path, on_path = stack.pop()
            outgoing = [e for e in edges if e.source == state]
            if not outgoing:
                return path
            for edge in outgoing:
                if edge.trigger is request:
                    return [*path, edge]
                if response in edge.effects:
                    continue
                if edge.target in on_path:
                    return [*path, edge]
                stack.append((edge.target, [*path, edge], on_path | {edge.target}))
        return None

    for api_event in api_events.values():
        request = api_event.request
        response = api_event.trigger_response
        for request_edge in edges:
            if request_edge.trigger is not request or response in request_edge.effects:
                continue
            path = find_unanswered_path(request_edge.target, request, response)
            if path is not None:
                pytest.fail(describe([request_edge, *path]))


def test_no_orphaned_handlers_or_unused_events(events: Events) -> None:
    edges = collect_edges(events)
    handlers = collect_handlers(events)
    handled_events = {h.event for h in handlers}

    expected_events: list[Event] = []
    for api_event in vars(events.api_requests).values():
        if (
            isinstance(api_event, APIEvent)
            and api_event is not events.api_requests.schedule_mission
            and api_event is not events.api_requests.delete_queued_mission
            and api_event is not events.api_requests.update_exclusion_polygons
        ):
            expected_events.append(api_event.request)
    for action in vars(events.action_requests).values():
        if isinstance(action, RobotActionEvent):
            expected_events.extend((action.success, action.failure))
    for async_event in vars(events.async_events).values():
        if isinstance(async_event, Event):
            expected_events.append(async_event)

    unused = [event.name for event in expected_events if event not in handled_events]
    assert not unused, f"Unused events: {unused}"

    orphaned: list[str] = []
    for action in vars(events.action_requests).values():
        if not isinstance(action, RobotActionEvent):
            continue
        reachable: set[States] = set()
        frontier = [
            edge.target for edge in edges if action.trigger_request in edge.effects
        ]
        while frontier:
            state = frontier.pop()
            if state in reachable:
                continue
            reachable.add(state)
            for edge in edges:
                if edge.source == state and edge.trigger not in (
                    action.success,
                    action.failure,
                ):
                    frontier.append(edge.target)
        for h in handlers:
            if h.event in (action.success, action.failure) and h.state not in reachable:
                orphaned.append(f"{h.state.name} handles {h.event.name}")

    assert not orphaned, "\n".join(orphaned)


def test_every_entry_into_intervention_needed_notifies_mqtt(
    events: Events,
) -> None:
    edges = collect_edges(events)
    publish = events.mqtt_queue.publish_intervention_needed
    silent = [
        describe([edge])
        for edge in edges
        if edge.target == States.InterventionNeeded and publish not in edge.effects
    ]
    assert not silent, "\n".join(silent)


def test_no_unreachable_or_trap_states(events: Events) -> None:
    defined = {module.state.name for module in STATE_MODULES}
    assert defined == set(States), sorted(set(States) - defined)

    edges = collect_edges(events)
    outgoing: dict[States, set[States]] = {state: set() for state in States}
    incoming: dict[States, set[States]] = {state: set() for state in States}
    for edge in edges:
        outgoing[edge.source].add(edge.target)
        incoming[edge.target].add(edge.source)

    no_outgoing = [state.name for state, targets in outgoing.items() if not targets]
    assert not no_outgoing, f"States with no outgoing transitions: {no_outgoing}"

    reachable: set[States] = set()
    frontier = [States.UnknownStatus, States.Maintenance, States.GoingToLockdown]
    while frontier:
        state = frontier.pop()
        if state in reachable:
            continue
        reachable.add(state)
        frontier.extend(outgoing[state] - reachable)
    unreachable = sorted((set(States) - reachable), key=lambda s: s.name)
    assert not unreachable, f"Unreachable states: {[s.name for s in unreachable]}"

    can_recover: set[States] = set()
    frontier = [States.AwaitNextMission, States.Home]
    while frontier:
        state = frontier.pop()
        if state in can_recover:
            continue
        can_recover.add(state)
        frontier.extend(incoming[state] - can_recover)
    trapped = sorted((set(States) - can_recover), key=lambda s: s.name)
    assert (
        not trapped
    ), f"States with no path to Home/AwaitNextMission: {[s.name for s in trapped]}"


def test_lockdown_and_maintenance_boundaries(events: Events) -> None:
    edges = collect_edges(events)
    release_maintenance = events.api_requests.release_from_maintenance_mode.request
    release_lockdown = events.api_requests.release_from_lockdown.request
    mission_ready = events.async_events.mission_ready

    bad_maintenance_exits = [
        describe([e])
        for e in edges
        if e.source == States.Maintenance and e.trigger is not release_maintenance
    ]
    assert not bad_maintenance_exits, "\n".join(bad_maintenance_exits)

    bad_lockdown_exits = [
        describe([e])
        for e in edges
        if e.source in (States.Lockdown, States.LockdownWithMission)
        and e.trigger is not release_lockdown
    ]
    assert not bad_lockdown_exits, "\n".join(bad_lockdown_exits)

    for lockdown_state in (
        States.StoppingGoToLockdown,
        States.GoingToLockdown,
        States.GoingToLockdownWithMission,
    ):
        path = find_invalid_transition_path(
            edges,
            start=lockdown_state,
            forbidden=lambda e: e.trigger is mission_ready,
            satisfied_by=lambda e: e.trigger is release_lockdown
            or e.target == States.InterventionNeeded,
        )
        if path is not None:
            pytest.fail(describe(path))

    path = find_invalid_transition_path(
        edges,
        start=States.StoppingDueToMaintenance,
        forbidden=lambda e: e.trigger is mission_ready,
        satisfied_by=lambda e: e.trigger is release_maintenance
        or e.target == States.InterventionNeeded,
    )
    if path is not None:
        pytest.fail(describe(path))


def test_mission_result_is_not_published_twice_for_the_same_mission(
    events: Events,
) -> None:
    edges = collect_edges(events)
    result_publishers = (
        events.mqtt_queue.publish_mission_result,
        events.mqtt_queue.publish_mission_aborted,
    )
    for publish_edge in edges:
        if not any(effect in result_publishers for effect in publish_edge.effects):
            continue
        path = find_invalid_transition_path(
            edges,
            start=publish_edge.target,
            forbidden=lambda e: any(
                effect in result_publishers for effect in e.effects
            ),
            satisfied_by=lambda e: e.trigger is events.async_events.mission_ready,
        )
        if path is not None:
            pytest.fail(describe([publish_edge, *path]))


@pytest.mark.parametrize(
    ("request_name", "release_name"),
    [
        pytest.param(
            "set_maintenance_mode",
            "release_from_maintenance_mode",
            id="maintenance",
        ),
        pytest.param(
            "send_to_lockdown",
            "release_from_lockdown",
            id="lockdown",
        ),
    ],
)
def test_restart_does_not_abandon_maintenance_or_lockdown(
    events: Events,
    all_states_dict: dict[States, State],
    mocker: MockerFixture,
    request_name: str,
    release_name: str,
) -> None:
    mocker.patch.object(settings, "USE_DB", True)
    persisted_mode: list[RobotStartupMode] = [RobotStartupMode.Normal]

    def record_mode(_robot_id: str, value: RobotStartupMode) -> None:
        persisted_mode[0] = value

    mocker.patch(
        "isar.state_machine.state_machine.change_persistent_robot_state",
        side_effect=record_mode,
    )
    mocker.patch(
        "isar.state_machine.state_machine.read_or_create_persistent_mode",
        side_effect=lambda: persisted_mode[0],
    )

    # Creates a mock "restart" edge for each state by running StateMachine.update_state
    # and then making a fresh StateMachine from the persisted RobotStartupMode.

    machine = StateMachine(events=events, mqtt_queue=events.mqtt_queue)
    restart_trigger: Event[None] = Event("restart")
    restart_edges: list[Edge] = []
    for state_name in States:
        machine.update_state(all_states_dict[state_name])
        while events.mqtt_queue.get() is not None:
            pass
        restarted = StateMachine(events=events, mqtt_queue=events.mqtt_queue)
        restart_edges.append(
            Edge(
                source=state_name,
                target=restarted.current_state.name,  # The state after a restart
                trigger=restart_trigger,
                guard=None,
                entry=f"{restarted.current_state.name.name}.restart",
                effects=(),
            )
        )

    base_edges = collect_edges(events)
    edges_with_restarts = [*base_edges, *restart_edges]
    api_request = getattr(events.api_requests, request_name).request
    api_release = getattr(events.api_requests, release_name).request
    start_mission_request = events.api_requests.schedule_mission.request

    for request_edge in base_edges:
        if request_edge.trigger is not api_request:
            continue
        path = find_invalid_transition_path(
            edges_with_restarts,
            start=request_edge.target,
            forbidden=lambda e: e.trigger is start_mission_request,
            satisfied_by=lambda e: e.trigger is api_release
            or e.target == States.InterventionNeeded,
        )
        if path is not None:
            pytest.fail(describe([request_edge, *path]))


def test_no_api_request_is_answered_twice(events: Events) -> None:
    edges = collect_edges(events)

    def check(api_event: APIEvent) -> None:
        request = api_event.request
        response = api_event.trigger_response
        for response_edge in edges:
            if response not in response_edge.effects:
                continue
            path = find_invalid_transition_path(
                edges,
                start=response_edge.target,
                forbidden=lambda e: response in e.effects and e.trigger is not request,
                satisfied_by=lambda e: e.trigger is request,
            )
            if path is not None:
                pytest.fail(describe([response_edge, *path]))

    for api_event in vars(events.api_requests).values():
        if isinstance(api_event, APIEvent):
            check(api_event)
