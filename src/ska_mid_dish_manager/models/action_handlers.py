"""Module containing the action handlers."""

import logging
import time
from abc import ABC
from typing import Any, Callable, Optional, Tuple

from ska_control_model import ResultCode
from ska_tango_base.executor import TaskAborted

from ska_mid_dish_manager.models.constants import (
    DEFAULT_ACTION_TIMEOUT_S,
    OPERATOR_TAG,
)
from ska_mid_dish_manager.models.dish_enums import FannedOutCommandStatus
from ska_mid_dish_manager.models.fanned_out_command import (
    FannedOutCommand,
    FannedOutTangoCommand,
    FannedOutTangoLongRunningCommand,
    FannedOutWaitForState,
)
from ska_mid_dish_manager.utils.action_helpers import (
    check_component_state_matches_awaited,
    convert_enums_to_names,
    report_awaited_attributes,
)


class Action(ABC):
    """Base class for actions.

    The ``Action`` class represents a high-level operation that involves executing one or more
    commands on subservient devices. Each concrete subclass is responsible for defining its own
    :class:`FannedOutTangoCommand` instances and assigning an :class:`ActionHandler` instance
    to coordinate and monitor their execution.

    Actions can be chained using optional ``action_on_success`` and ``action_on_failure``
    callbacks, allowing for conditional execution sequences.
    """

    def __init__(
        self,
        logger: logging.Logger,
        dish_manager_cm,
        timeout_s: float = DEFAULT_ACTION_TIMEOUT_S,
        action_on_success: Optional["Action"] = None,
        action_on_failure: Optional["Action"] = None,
        waiting_callback: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
    ):
        """:param logger: Logger instance.
        :type logger: logging.Logger
        :param dish_manager_cm: The DishManagerComponentManager instance.
        :type dish_manager_cm: DishManagerComponentManager
        :param timeout_s: Timeout (in seconds) for this action to complete. Defaults to
            DEFAULT_ACTION_TIMEOUT_S.
        :type timeout_s: float
        :param action_on_success: Optional Action to execute automatically if this action succeeds.
        :type action_on_success: Optional[Action]
        :param action_on_failure: Optional Action to execute automatically if this action fails.
        :type action_on_failure: Optional[Action]
        :param waiting_callback: Optional callback executed periodically while waiting on commands.
        :type waiting_callback: Optional[Callable]
        :param progress_callback: Optional callback to report progress updates.
        :type progress_callback: Optional[Callable]
        """
        self.logger = logger
        self.dish_manager_cm = dish_manager_cm
        self.timeout_s = timeout_s
        self.action_on_success = action_on_success
        self.action_on_failure = action_on_failure
        self.waiting_callback = waiting_callback
        self.progress_callback = progress_callback or (lambda **kwargs: None)
        self._handler: Optional["ActionHandler"] = None

    @property
    def handler(self) -> "ActionHandler":
        """:return: The ActionHandler instance assigned to this action.
        :rtype: ActionHandler
        :raises NotImplementedError: If no handler has been assigned by the subclass.
        """
        if self._handler is None:
            raise NotImplementedError(f"Action {self.__class__} does not have a handler")
        return self._handler

    def execute(
        self, task_abort_event: Any, completed_response_msg: str = ""
    ) -> Tuple[ResultCode, str]:
        """Execute the defined action using the assigned handler.

        :param task_abort_event: Event or flag used to signal that the task should be aborted.
        :type task_abort_event: Any
        :param completed_response_msg: Optional message to use upon successful completion.
        :type completed_response_msg: str
        :raises NotImplementedError: If the action has no assigned handler.
        """
        return self.handler.execute(task_abort_event, completed_response_msg)


class ActionHandler:
    """Manages a group of fanned-out commands. It succeeds only if all fanned-out commands complete
    successfully. It fails if any fanned out command fails or times out, or if the main action
    times out.
    """

    def __init__(
        self,
        logger: logging.Logger,
        action_name: str,
        fanned_out_commands: list[FannedOutCommand | FannedOutWaitForState]
        | list[FannedOutTangoCommand | FannedOutWaitForState]
        | list[FannedOutTangoLongRunningCommand | FannedOutWaitForState],
        component_state: dict,
        awaited_component_state: dict[str, Any] = {},
        action_on_success: Optional[Action] = None,
        action_on_failure: Optional[Action] = None,
        waiting_callback: Optional[Callable] = None,
        progress_callback: Optional[Callable] = None,
        timeout_s: float = DEFAULT_ACTION_TIMEOUT_S,
    ):
        """:param logger: Logger instance
        :type logger: Logger
        :param action_name: A name for this command action
        :type action_name: str
        :param fanned_out_commands: A list of FannedOutCommand classes to be executed.
        :type fanned_out_commands: list[FannedOutCommand]
        :param component_state: The component state containing the attributes to wait for updates
            on.
        :type component_state: Optional[dict[str, Any]]
        :param awaited_component_state: The component state containing the attributes and values to
            wait for.
        :type awaited_component_state: Optional[dict[str, Any]]
        :param action_on_success: Optional Action to execute on success.
        :type action_on_success: Callable
        :param action_on_success: Optional Action to execute on failure.
        :type action_on_failure: Callable[str]
        :param waiting_callback: Optional callback to execute on each iteration while waiting on
            commands.
        :type waiting_callback: Callable[str]
        :param progress_callback: Optional callback to report progress updates.
        :type progress_callback: Callable
        :param timeout_s: Timeout (in seconds) for the action to complete.
        :type timeout_s: float
        """
        self.logger = logger
        self.action_name = action_name
        self.fanned_out_commands = fanned_out_commands
        self.component_state = component_state
        self.awaited_component_state = awaited_component_state
        self.action_on_success: Optional[Action] = action_on_success
        self.action_on_failure: Optional[Action] = action_on_failure
        self.waiting_callback = waiting_callback
        self.progress_callback = progress_callback or (lambda **kwargs: None)

        self.timeout_s = 0
        if timeout_s > 0:
            self.timeout_s = timeout_s or self._compute_timeout()

    def _compute_timeout(self) -> float:
        """Compute the timeout for the action based on the fanned out command timeouts.

        Adds 5s to the longest timeout of the fanned out commands. If there is no fanned out
        commands or they have timeouts of 0, then default to 0.

        :return: The timeout value in seconds.
        :rtype: float
        """
        max_timeout = max((c.timeout_s for c in self.fanned_out_commands), default=0)
        return max_timeout + 5 if max_timeout > 0 else 0

    def _handle_abort(self) -> None:
        """Report the action as aborted."""
        self.logger.warning(f"Action '{self.action_name}' aborted.", extra=OPERATOR_TAG)
        self.progress_callback(progress_info=f"{self.action_name} aborted")

    def _commands_to_run(self) -> list[str]:
        """List the fanned out commands which will actually be dispatched.

        Commands for ignored devices and commands whose awaited state is already satisfied are
        left out.

        :return: The "device.command" names of the commands that will be dispatched.
        :rtype: list[str]
        """
        return [
            f"{cmd.device}.{cmd.command_name}"
            for cmd in self.fanned_out_commands
            if not cmd.is_device_ignored
            and not (cmd.skip_if_already_satisfied and cmd.already_satisfied)
        ]

    def _command_statuses(self) -> dict:
        """Map every fanned out command to its current status, for reporting.

        :return: The status name of each command, keyed on "device.command".
        :rtype: dict
        """
        return {
            f"{cmd.device}.{cmd.command_name}": cmd.status.name for cmd in self.fanned_out_commands
        }

    @staticmethod
    def _failed_command_result(cmd: Any, message: str) -> Tuple[ResultCode, str]:
        """Return the result to report for an action that failed because of a command.

        A command that reported a failed result (e.g. a long running command that finished
        FAILED or REJECTED) passes its own result code and message on, so the client sees
        why it failed. Otherwise the action fails with the given message.

        :param cmd: the fanned out command that failed
        :param message: the action's failure message
        :return: the result code and message for the action
        """
        if cmd.status == FannedOutCommandStatus.ABORTED:
            return ResultCode.ABORTED, message
        result_code = cmd.executed_cmd_result_code
        if result_code in (ResultCode.FAILED, ResultCode.REJECTED, ResultCode.NOT_ALLOWED):
            return result_code, str(cmd.executed_cmd_response)
        if cmd.status == FannedOutCommandStatus.REJECTED:
            return ResultCode.REJECTED, message
        return ResultCode.FAILED, message

    def _trigger_failure(
        self,
        task_abort_event,
        message: str,
    ) -> None:
        """Handle failure of the action and optionally trigger the on-failure action.

        :param task_abort_event: Event or flag used to signal task abortion.
        :type task_abort_event: Any
        :param message: Failure message.
        :type message: str
        """
        self.logger.error(message)
        self.progress_callback(progress_info=message)

        if self.action_on_failure:
            next_action_msg = f"{self.action_name} failed. Triggering on failure action."
            self.logger.debug(next_action_msg)
            self.progress_callback(progress_info=next_action_msg)
            self.action_on_failure.execute(task_abort_event)

    def _trigger_success(
        self, task_abort_event, completed_response_msg: str = ""
    ) -> Tuple[ResultCode, str]:
        """Handle successful completion of the action and optionally trigger the on-success action.

        :param task_abort_event: Event or flag used to signal task abortion.
        :type task_abort_event: Any
        :param completed_response_msg: Optional message describing completion; defaults to
            "{action_name} completed".
        :type completed_response_msg: str
        """
        final_message = completed_response_msg or f"{self.action_name} completed."
        self.logger.info(final_message, extra=OPERATOR_TAG)

        if self.action_on_success:
            msg = f"{self.action_name} complete. Triggering on success action."
            self.progress_callback(progress_info=msg)
            # Pass on the chained action's result, so a failure later in the sequence
            # (e.g. SetOperateMode after ConfigureBand) fails the whole command.
            return self.action_on_success.execute(task_abort_event)

        self.progress_callback(progress_info=final_message)
        return ResultCode.OK, final_message

    def execute(
        self, task_abort_event: Any, completed_response_msg: str = ""
    ) -> Tuple[ResultCode, str]:
        """Execute all fanned-out commands associated with this action and track progress.

        :param task_abort_event: Event or flag used to signal task abortion.
        :type task_abort_event: Any
        :param completed_response_msg: Optional message to use when the action completes
            successfully.
        :type completed_response_msg: str
        """
        if task_abort_event.is_set():
            self._handle_abort()
            raise TaskAborted()

        fanned_out_commands = self._commands_to_run()
        fanned_out_commands_str = ", ".join(fanned_out_commands) if fanned_out_commands else "None"
        self.logger.info(
            f"Starting Action {self.action_name}. Fanning out {fanned_out_commands_str} commands.",
            extra=OPERATOR_TAG,
        )
        self.progress_callback(progress_info=f"{self.action_name} started")

        # Fan-out: Dispatch all fanned-out commands
        for cmd in self.fanned_out_commands:
            cmd.execute()
            if cmd.failed:
                message = f"{self.action_name} failed {cmd.executed_cmd_response}"
                self._trigger_failure(task_abort_event, message)
                return self._failed_command_result(cmd, message)

            if cmd.status == FannedOutCommandStatus.IGNORED:
                cmd.report_progress(self.progress_callback)
                continue
        self.progress_callback(progress_info=f"Fanned out commands: {fanned_out_commands_str}")

        # If we're not waiting for anything, finish up
        if self.timeout_s <= 0:
            return self._trigger_success(task_abort_event, completed_response_msg)

        # Report what we are waiting for
        if self.awaited_component_state:
            awaited_attributes = list(self.awaited_component_state.keys())
            awaited_values = list(self.awaited_component_state.values())
            report_awaited_attributes(self.progress_callback, awaited_attributes, awaited_values)

        deadline = time.time() + self.timeout_s
        while deadline > time.time():
            # Handle abort
            if task_abort_event.is_set():
                self._handle_abort()
                raise TaskAborted()

            # Update status of all running commands
            for cmd in self.fanned_out_commands:
                cmd.report_progress(self.progress_callback)

            # Handle any failed fanned out command
            if any(cmd.failed for cmd in self.fanned_out_commands):
                failed_command = next(cmd for cmd in self.fanned_out_commands if cmd.failed)
                message = (
                    f"Action '{self.action_name}' failed. "
                    f"Fanned out commands: {self._command_statuses()}"
                )
                self._trigger_failure(task_abort_event, message)
                return self._failed_command_result(failed_command, message)

            # Check if all commands have succeeded
            if all(cmd.successful for cmd in self.fanned_out_commands):
                if check_component_state_matches_awaited(
                    self.component_state, self.awaited_component_state
                ):
                    return self._trigger_success(task_abort_event, completed_response_msg)

            if self.waiting_callback:
                self.waiting_callback()

            task_abort_event.wait(timeout=0.1)

        # update the component state from an attribute read before giving up
        # this is a fallback in case the change event subscriptions missed updates
        for cmd in self.fanned_out_commands:
            if not cmd.finished:
                cmd.refresh_state_from_device()
        if all([cmd.successful for cmd in self.fanned_out_commands]):
            if check_component_state_matches_awaited(
                self.component_state, self.awaited_component_state
            ):
                return self._trigger_success(task_abort_event, completed_response_msg)

        # Handle timeout
        message = (
            f"Action '{self.action_name}' timed out. "
            f"Fanned out commands: {self._command_statuses()}"
        )
        self._trigger_failure(task_abort_event, message)
        return ResultCode.FAILED, message


class SequentialActionHandler(ActionHandler):
    """Action handler that executes the FannedOutCommands in sequence."""

    def execute(
        self, task_abort_event: Any, completed_response_msg: str = ""
    ) -> Tuple[ResultCode, str]:
        """Execute all fanned-out commands associated with this action in order.

        :param task_abort_event: Event or flag used to signal task abortion.
        :type task_abort_event: Any
        :param completed_response_msg: Optional message to use when the action completes
            successfully.
        :type completed_response_msg: str
        """
        if task_abort_event.is_set():
            self._handle_abort()
            raise TaskAborted()

        sequential_commands = self._commands_to_run()
        sequential_commands_str = ", ".join(sequential_commands) if sequential_commands else "None"
        self.logger.info(
            (
                f"Starting Action {self.action_name}. Running"
                f" in order {sequential_commands_str} commands."
            ),
            extra=OPERATOR_TAG,
        )
        self.progress_callback(progress_info=f"{self.action_name} started")

        for cmd in self.fanned_out_commands:
            cmd.execute()

            if cmd.status == FannedOutCommandStatus.IGNORED:
                self.progress_callback(progress_info=f"{cmd.device}.{cmd.command_name} ignored")
                continue

            if cmd.failed:
                message = f"{self.action_name} failed {cmd.executed_cmd_response}"
                self._trigger_failure(task_abort_event, message)
                return self._failed_command_result(cmd, message)

            self.progress_callback(
                progress_info=f"Running {cmd.command_name} on device {cmd.device}"
            )

            if cmd.timeout_s <= 0:
                self.progress_callback(
                    progress_info=f"{cmd.command_name} on {cmd.device} timeout is 0"
                )
                continue

            if cmd.awaited_component_state:
                awaited_attributes = list(cmd.awaited_component_state.keys())
                awaited_values = list(cmd.awaited_component_state.values())
                report_awaited_attributes(
                    self.progress_callback, awaited_attributes, awaited_values, device=cmd.device
                )

            deadline = time.time() + cmd.timeout_s
            while deadline > time.time():
                # Handle abort
                if task_abort_event.is_set():
                    self._handle_abort()
                    raise TaskAborted()

                cmd.report_progress(self.progress_callback)

                if cmd.failed or cmd.successful:
                    break
                task_abort_event.wait(timeout=0.1)

            # The deadline can pass between checks before the command has evaluated its own
            # timeout, so give it a final update to settle on its status, e.g. a wait that
            # continues on timeout.
            if not cmd.finished:
                cmd.report_progress(self.progress_callback)

            if cmd.failed:
                self._trigger_command_failure(
                    task_callback,
                    task_abort_event,
                    cmd,
                    (
                        f"Action '{self.action_name}' failed. "
                        f"{cmd.command_name} on device {cmd.device} failed."
                    ),
                )
                self._trigger_failure(task_abort_event, message)
                return self._failed_command_result(cmd, message)

            if cmd.successful:
                self.progress_callback(
                    progress_info=f"{self.action_name}: {cmd.command_name} on "
                    f"device {cmd.device} completed"
                )
                continue

            return (
                ResultCode.FAILED,
                f"{self.action_name}: {cmd.command_name} on device {cmd.device} timed out",
            )

        # The steps only wait on their own device, so also wait for the action's overall state
        # (e.g. the dish level configuredband, which needs the DS indexer to arrive too) before
        # reporting success or starting a chained action that depends on it.
        if not self._wait_for_awaited_component_state(task_abort_event):
            awaited = dict(
                zip(
                    self.awaited_component_state.keys(),
                    convert_enums_to_names(list(self.awaited_component_state.values())),
                )
            )
            message = f"Action '{self.action_name}' timed out waiting for {awaited}"
            self._trigger_failure(task_abort_event, message)
            return ResultCode.FAILED, message

        return self._trigger_success(task_abort_event, completed_response_msg)

    def _wait_for_awaited_component_state(self, task_abort_event: Any) -> bool:
        """Wait for the component state to match the action's awaited component state.

        :param task_abort_event: Event or flag used to signal task abortion.
        :type task_abort_event: Any
        :raises TaskAborted: If the task is aborted while waiting.
        :return: True if the awaited state was reached (or there is nothing to wait for).
        :rtype: bool
        """
        if not self.awaited_component_state or self.timeout_s <= 0:
            return True

        deadline = time.time() + self.timeout_s
        while not check_component_state_matches_awaited(
            self.component_state, self.awaited_component_state
        ):
            if task_abort_event.is_set():
                self._handle_abort()
                raise TaskAborted()
            if time.time() > deadline:
                return False
            if self.waiting_callback:
                self.waiting_callback()
            task_abort_event.wait(timeout=0.1)
        return True
