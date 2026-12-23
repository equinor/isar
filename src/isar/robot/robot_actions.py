import logging
from collections.abc import Callable
from threading import Event

from isar.config.settings import settings
from robot_interface.models.exceptions.robot_exceptions import (
    ErrorMessage,
    ErrorReason,
    RobotAlreadyHomeException,
    RobotException,
    RobotInfeasibleMissionException,
    RobotNoMissionRunningException,
)
from robot_interface.models.mission.mission import Mission
from robot_interface.models.mission.polygon import Polygon
from robot_interface.robot_interface import RobotInterface


def _run_robot_action(
    signal_exit: Event,
    logger: logging.Logger,
    action_name: str,
    action: Callable[[], None],
    ignore_exceptions: tuple[type[RobotException], ...] = (),
    no_retry_exceptions: tuple[type[RobotException], ...] = (),
    max_attempts: int | None = None,
) -> ErrorMessage | None:
    attempts_limit = (
        max_attempts
        if max_attempts is not None
        else settings.ROBOT_REQUEST_ATTEMPTS_LIMIT
    )
    retries = 0
    error: ErrorMessage | None = None
    while retries < attempts_limit:
        if signal_exit.wait(0.01):
            return ErrorMessage(
                ErrorReason.RobotActionException,
                f"{action_name.capitalize()} thread cancelled",
            )
        try:
            action()
            return None
        except ignore_exceptions:
            return None
        except no_retry_exceptions as e:
            logger.error(
                f"Failed to {action_name}: {e.error_reason}. {e.error_description}"
            )
            return ErrorMessage(
                error_reason=e.error_reason, error_description=e.error_description
            )
        except RobotException as e:
            retries += 1
            error = ErrorMessage(
                error_reason=e.error_reason, error_description=e.error_description
            )
            if retries < attempts_limit:
                logger.warning(
                    f"\nFailed to {action_name} because: {e.error_description}"
                    f"\nAttempting to {action_name} again"
                )
                signal_exit.wait(settings.FSM_SLEEP_TIME)

    assert error is not None
    error_description = (
        f"\nFailed to {action_name} after {retries} attempts because: "
        f"{error.error_description}"
    )
    logger.warning(error_description)
    return ErrorMessage(
        error_reason=error.error_reason,
        error_description=error_description,
    )


def robot_stop_mission(
    signal_exit: Event, robot: RobotInterface, logger: logging.Logger
) -> ErrorMessage | None:
    return _run_robot_action(
        signal_exit,
        logger,
        "stop robot",
        robot.stop,
        ignore_exceptions=(RobotNoMissionRunningException,),
    )


def robot_pause_mission(
    signal_exit: Event, robot: RobotInterface, logger: logging.Logger
) -> ErrorMessage | None:
    return _run_robot_action(
        signal_exit,
        logger,
        "pause robot",
        robot.pause,
        no_retry_exceptions=(RobotNoMissionRunningException,),
    )


def robot_resume_mission(
    signal_exit: Event, robot: RobotInterface, logger: logging.Logger
) -> ErrorMessage | None:
    return _run_robot_action(
        signal_exit,
        logger,
        "resume robot",
        robot.resume,
        no_retry_exceptions=(RobotNoMissionRunningException,),
    )


def robot_update_exclusion_polygons(
    signal_exit: Event,
    robot: RobotInterface,
    logger: logging.Logger,
    polygons: list[Polygon],
) -> ErrorMessage | None:
    return _run_robot_action(
        signal_exit,
        logger,
        "update exclusion polygons",
        lambda: robot.update_exclusion_polygons(polygons),
    )


def robot_start_mission(
    signal_exit: Event,
    robot: RobotInterface,
    logger: logging.Logger,
    mission: Mission,
) -> ErrorMessage | None:
    return _run_robot_action(
        signal_exit,
        logger,
        "start mission",
        lambda: robot.initiate_mission(mission),
        no_retry_exceptions=(RobotInfeasibleMissionException,),
        max_attempts=1,
    )


def robot_return_home(
    signal_exit: Event,
    robot: RobotInterface,
    logger: logging.Logger,
    mission_id: str,
) -> ErrorMessage | None:
    return _run_robot_action(
        signal_exit,
        logger,
        "return home",
        lambda: robot.initiate_return_home(mission_id),
        ignore_exceptions=(RobotAlreadyHomeException,),
        no_retry_exceptions=(RobotInfeasibleMissionException,),
        max_attempts=1,
    )
