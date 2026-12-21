"""Generic component manager for a subservient tango device."""

import logging
from queue import Empty, Queue
from threading import Event, Thread
from typing import Any, Callable, Optional, Tuple

import numpy as np
import tango
from ska_control_model import CommunicationStatus, TaskStatus
from ska_control_model.future import ControlMode
from ska_tango_base import faults
from tango import DeviceAttribute

from ska_mid_dish_manager.component_managers.base_component_manager import BaseComponentManager
from ska_mid_dish_manager.component_managers.device_monitor import TangoDeviceMonitor
from ska_mid_dish_manager.component_managers.device_proxy_factory import DeviceProxyManager
from ska_mid_dish_manager.component_managers.signal_emitter import SignalEmitter
from ska_mid_dish_manager.models.constants import LOGGED_ARG_MAX_LENGTH, OPERATOR_TAG


class TangoDeviceComponentManager(SignalEmitter, BaseComponentManager):
    """A component manager for a Tango device.

    The DishManager component manager shares its signal bus with this component
    manager, under the prefix ``._component_manager.<key>.`` (e.g. ``ds``).
    """

    def __init__(
        self,
        tango_device_fqdn: str,
        logger: logging.Logger,
        monitored_attributes: Tuple[str, ...],
        *args: Any,
        communication_state_callback: Any = None,
        component_state_callback: Any = None,
        quality_state_callback: Any = None,
        tango_error_callback: Any = None,
        quality_monitored_attributes: Tuple[str, ...] = (),
        check_component_controlled: Optional[Callable] = None,
        **kwargs: Any,
    ):
        self._quality_state_callback = quality_state_callback
        self._events_queue: Queue = Queue()
        self._tango_error_callback = tango_error_callback
        self._tango_device_fqdn = tango_device_fqdn
        self._monitored_attributes = tuple(attr.lower() for attr in monitored_attributes)
        self._quality_monitored_attributes = tuple(
            attr.lower() for attr in quality_monitored_attributes
        )
        self._active_attr_event_subscriptions: set[str] = set()
        self.logger = logger
        # control mode DishManager applies to this sub-device (spf/spfrx/b5dcControlMode);
        # kept in sync by the DishManager component manager's set_<x>_control_mode methods
        self.configured_control_mode = ControlMode.MONITOR_AND_CONTROL
        self._check_component_controlled = check_component_controlled
        self._dp_factory_signal: Event = Event()
        self._event_consumer_thread: Optional[Thread] = None
        self._event_consumer_abort_event: Optional[Event] = None

        self._device_proxy_factory = DeviceProxyManager(self.logger, self._dp_factory_signal)
        self._tango_device_monitor = TangoDeviceMonitor(
            self._tango_device_fqdn,
            self._device_proxy_factory,
            self._monitored_attributes,
            self._events_queue,
            logger,
        )

        # make sure everything monitored is in the component state
        attr_names_lower = map(lambda x: x.lower(), monitored_attributes)
        attrs_to_be_added = set(attr_names_lower).difference(kwargs.keys())
        kwargs.update(dict.fromkeys(attrs_to_be_added))

        # Ensure `buildstate` is present for buildState refresh logic.
        # If provided by caller, keep it; if missing (or explicitly None), default to empty.
        if kwargs.get("buildstate") is None:
            kwargs["buildstate"] = ""

        super().__init__(
            logger,
            communication_state_callback=communication_state_callback,
            component_state_callback=component_state_callback,
            **kwargs,
        )

    # ---------
    # Callbacks
    # ---------

    def dispatch_event(self, event: tango.EventData) -> None:
        """Route a Tango event to the appropriate event handler.

        Events marked as errors are handled by ``_handle_error_event()``, except
        when the attribute quality is ``ATTR_INVALID``. Invalid-quality attribute
        events are treated as state updates rather than communication failures.

        :param event: Tango event received.
        """
        # an invalid attribute event should not
        # be treated as a communication failure.
        error = event.err
        if (
            error
            and event.attr_value is not None
            and event.attr_value.quality == tango.AttrQuality.ATTR_INVALID
        ):
            error = False

        if error:
            self._handle_error_event(event)
        else:
            self._update_state_from_event(event)

    # --------------
    # helper methods
    # --------------

    def _update_state_from_event(self, event_data: tango.EventData) -> None:
        """Update component state as the change events come in.

        :param event_data: Tango event
        :type event_data: tango.EventData
        """
        # I get lowercase and uppercase "State" from events
        # for some reason, stick to lowercase to avoid duplicates
        if not event_data.attr_value:
            return
        attr_name = event_data.attr_value.name.lower()
        quality = event_data.attr_value.quality
        try:
            if attr_name in self._quality_monitored_attributes:
                self._quality_state_callback(attr_name, quality)
        except Exception:  # pylint:disable=broad-except
            self.logger.exception(
                f"Error occurred on attribute [{attr_name}] quality state update"
            )

        if quality is not tango.AttrQuality.ATTR_INVALID:
            try:
                value = event_data.attr_value.value
                if isinstance(value, np.ndarray):
                    value = list(value)
                self._update_component_state(**{attr_name: value})
            # Catch any errors and log it otherwise it remains hidden
            except Exception:  # pylint:disable=broad-except
                self.logger.exception("Error occured updating component state")

        # when the error events stop, tango emits a valid event for all
        # the error events we got for the various attribute subscriptions.
        # update the communication state in case the error event callback flipped it
        self.sync_communication_to_valid_event(attr_name)

    def _handle_error_event(self, event_data: tango.EventData) -> None:
        """Handle error events from attr subscription.

        :param event_data: data representing tango event
        :type event_data: tango.EventData
        """
        # Error events come through with attr_name being the full TRL so extract just the attribute
        # name to match what is added in _update_state_from_event
        attr_name = event_data.attr_name.split("/")[-1].lower()
        errors = event_data.errors

        self.logger.debug(
            (
                "Error event was emitted by device %s with the following details "
                "attr_name: %s, "
                "errors: %s"
            ),
            self._tango_device_fqdn,
            attr_name,
            errors,
        )

        # Tango error events are emitted for a number of reasons. Errors like `API_MissedEvents`
        # is tango's acknowledgement that something was dropped along the wire but doesn't mean
        # the heart beat has failed. For now, only heart beat failures on the event channel will
        # be further actioned after logging.
        dev_error = errors[0]
        self._report_tango_error(attr_name, dev_error.reason)

        if dev_error.reason == "API_EventTimeout":
            device_proxy = self._device_proxy_factory.get_cached_proxy(self._tango_device_fqdn)
            try:
                self._active_attr_event_subscriptions.remove(attr_name)
            except KeyError:
                pass

            if device_proxy is None:
                device_available = False
            else:
                try:
                    device_proxy.ping()
                except tango.DevFailed:
                    device_available = False
                else:
                    device_available = True

            if not device_available:
                self.logger.debug(
                    "Device at %s is unavailable. Communication status is being "
                    "set to NOT_ESTABLISHED.",
                    self._tango_device_fqdn,
                    extra=OPERATOR_TAG,
                )
                self._update_communication_state(CommunicationStatus.NOT_ESTABLISHED)

    def _report_tango_error(self, attr_name: str, reason: str) -> None:
        """Report the details of an error event to the tango error callback.

        :param attr_name: name of the attribute the error event was emitted for
        :param reason: the reason reported on the tango error
        """
        if self._tango_error_callback is None:
            return

        try:
            self._tango_error_callback(self._tango_device_fqdn, attr_name, reason)
        except Exception:  # pylint:disable=broad-except
            self.logger.exception("Error occured reporting the last tango error")

    def _fetch_spf_spfrx_build_state_information(self) -> str:
        """Read the version attributes and build the string.

        Report attributes: "serialNumbers", "swVersions", "fwVersions".
        """
        version_strs = []
        for attribute in ["serialNumbers", "swVersions", "fwVersions"]:
            try:
                version = f"{attribute} - {self.read_attribute_value(attribute)}"
            except tango.DevFailed:
                version = f"{attribute} - Unable to be read"
            version_strs.append(version)
        return "; ".join(version_strs)

    def _fetch_build_state_information(self) -> None:
        """Get the buildState for every device."""
        build_state = ""
        if "spf" in self._tango_device_fqdn.lower():
            build_state = self._fetch_spf_spfrx_build_state_information()
        else:
            # DSManager, B5DCProxy etc.
            try:
                build_state = f"{self.read_attribute_value('buildState')}"
            except tango.DevFailed:
                build_state = "Unable to read buildState"
        self._update_component_state(buildstate=build_state)

    def sync_communication_to_valid_event(self, event_attr_name: str) -> None:
        """Sync communication state with valid events from monitored attributes."""
        monitored_attrs = set(self._monitored_attributes)
        previous_subscriptions = set(self._active_attr_event_subscriptions)
        current_subscriptions = self._active_attr_event_subscriptions
        current_subscriptions.add(event_attr_name)

        if event_attr_name in monitored_attrs and len(current_subscriptions) > len(
            previous_subscriptions
        ):
            self.logger.info(
                "Attribute name [%s] is now valid, communication with [%s] is established",
                event_attr_name,
                self._tango_device_fqdn,
            )
            if self._communication_state != CommunicationStatus.ESTABLISHED:
                self._update_communication_state(CommunicationStatus.ESTABLISHED)
                self._fetch_build_state_information()

    def clear_monitored_attributes(self) -> None:
        """Sets all the monitored attribute values to 0.

        This is a helper method that can be called before
        update_state_from_monitored_attributes
        to ensure that dishManager's CM will update its attributes.

        DishManager will only update its attributes when a tango device CM
        pushes a change event, by setting all the monitored attributes to 0
        before calling update_state_from_monitored_attributes we can ensure that there will
        be a change and that dishManager will update its attributes.
        """
        for monitored_attribute in self._monitored_attributes:
            # Update it in the component state if it is there
            _monitored_attribute = monitored_attribute.lower()

            if _monitored_attribute in self._component_state:
                self._component_state[_monitored_attribute] = 0

    def update_state_from_monitored_attributes(
        self, monitored_attributes: Tuple[str, ...] | None = None
    ) -> None:
        """Update the component state by reading the monitored attributes.

        When an attribute on the device does not match the component_state
        it won't update unless it changes value (changes are updated via
        events).

        This is a convenience method that can be called to sync up the
        monitored attributes on the device and the component state.
        """
        device_proxy = self._device_proxy_factory(self._tango_device_fqdn)

        # fallback to defaults if not provided
        monitored_attributes = monitored_attributes or self._monitored_attributes

        with tango.EnsureOmniThread():
            try:
                attribute_values = device_proxy.read_attributes(monitored_attributes)
            except tango.DevFailed:
                self.logger.error(
                    "Encountered an error retrieving the current values of %s from %s",
                    monitored_attributes,
                    self._tango_device_fqdn,
                )
                return

        monitored_attribute_values = {}
        for attr_value in attribute_values:
            attr_name: str = attr_value.name.lower()
            value: Any = attr_value.value  # ty: ignore[unresolved-attribute]
            if isinstance(value, np.ndarray):
                value = list(value)
            monitored_attribute_values[attr_name] = value

        self._update_component_state(**monitored_attribute_values)

    @classmethod
    def _event_consumer(
        cls,
        event_queue: Queue,
        event_handler: Callable,
        task_abort_event: Optional[Event] = None,
    ) -> None:
        while task_abort_event and not task_abort_event.is_set():
            try:
                event_data = event_queue.get(timeout=1)
                event_handler(event_data)
            except Empty:
                pass

    def _stop_event_consumer_thread(self) -> None:
        """Stop the event consumer thread if it is alive."""
        if (
            self._event_consumer_thread is not None
            and self._event_consumer_abort_event is not None
            and self._event_consumer_thread.is_alive()
        ):
            self._event_consumer_abort_event.set()
            self._event_consumer_thread.join()

    def _start_event_consumer_thread(self) -> None:
        """Start the event consumer thread.

        This method is idempotent. When called the existing (if any)
        event consumer thread is removed and recreated.
        """
        self._stop_event_consumer_thread()

        self._event_consumer_abort_event = Event()
        self._event_consumer_thread = Thread(
            target=self._event_consumer,
            args=[
                self._events_queue,
                self.dispatch_event,
                self._event_consumer_abort_event,
            ],
        )

        # e.g. mid-dish/simulator-spfc/SKA001 -> mid_dish.simulator_spfc.SKA001
        formatted_fqdn = self._tango_device_fqdn.replace("/", ".").replace("-", "_")
        self._event_consumer_thread.name = f"{formatted_fqdn}.event_consumer_thread"
        self._event_consumer_thread.start()

    def _interpret_command_reply(self, command_name: str, reply: Any) -> Tuple[TaskStatus, Any]:
        """Default interpretation: return IN_PROGRESS and the reply."""
        reply = reply or f"{command_name} successfully executed"
        return TaskStatus.IN_PROGRESS, reply

    def _is_dish_manager_controlled(self) -> bool:
        """Return whether DishManager's own controlMode allows control."""
        if self._check_component_controlled:
            try:
                self._check_component_controlled()
            except faults.StateModelError:
                return False
        return True

    def _is_sub_device_controlled(self) -> bool:
        """Return whether DishManager is configured to control this sub-device."""
        return self.configured_control_mode == ControlMode.MONITOR_AND_CONTROL

    def control_allowed(self) -> None:
        """Check that DishManager may control this sub-device.

        Both DishManager's controlMode and the control mode configured for this
        sub-device (spfControlMode, spfrxControlMode or b5dcControlMode) must be
        MONITOR_AND_CONTROL.

        :raises faults.StateModelError: If either control mode does not allow control.
        """
        if not self._is_dish_manager_controlled():
            raise faults.StateModelError("DishManager control is disabled")

        if not self._is_sub_device_controlled():
            raise faults.StateModelError(
                f"DishManager is configured to not allow control on {self._tango_device_fqdn}: "
                f"sub-component control mode is {self.configured_control_mode.name}"
            )

    def execute_command(
        self, command_name: str, command_arg: Any, truncate_arg_in_logs: bool = False
    ) -> Tuple[TaskStatus, Any]:
        """Check the connection and execute the command on the Tango device.

        The command is not sent, and FAILED is returned, if ``control_allowed()`` fails.
        Set `truncate_arg_in_logs` for commands whose argument is too large to log in full.
        """
        try:
            self.control_allowed()
        except faults.StateModelError as err:
            self.logger.error(str(err))
            return TaskStatus.FAILED, str(err)

        arg_preview = command_arg
        if truncate_arg_in_logs:
            arg_preview = str(command_arg)
            if len(arg_preview) > LOGGED_ARG_MAX_LENGTH:
                arg_preview = f"{arg_preview[:LOGGED_ARG_MAX_LENGTH]}..."
        self.logger.debug(
            "About to execute command [%s] on device [%s] with param [%s]",
            command_name,
            self._tango_device_fqdn,
            arg_preview,
        )
        reply = None

        try:
            device_proxy = self._device_proxy_factory(self._tango_device_fqdn)
            with tango.EnsureOmniThread():
                reply = device_proxy.command_inout(command_name, command_arg)
        except tango.DevFailed as err:
            err_description = "".join([str(arg.desc) for arg in err.args])
            self.logger.error(
                "Encountered an error executing [%s] with arg [%s] on [%s]: %s",
                command_name,
                arg_preview,
                self._tango_device_fqdn,
                err_description,
            )
            return TaskStatus.FAILED, err_description
        except RuntimeError as err:
            err_description = str(err)
            self.logger.error(
                "Encountered an error executing [%s] with arg [%s] on [%s]: %s",
                command_name,
                arg_preview,
                self._tango_device_fqdn,
                err_description,
            )
            return TaskStatus.FAILED, err_description

        if not isinstance(reply, (list, tuple)):
            reply = reply or f"{command_name} successfully executed"
            return TaskStatus.IN_PROGRESS, reply
        return self._interpret_command_reply(command_name, reply)

    def read_attribute_value(self, attribute_name: str, log_read: bool = True) -> Any:
        """Check the connection and read an attribute."""
        if log_read:
            self.logger.debug(
                "About to read attribute [%s] on device [%s]",
                attribute_name,
                self._tango_device_fqdn,
            )
        try:
            device_proxy = self._device_proxy_factory(self._tango_device_fqdn)
            with tango.EnsureOmniThread():
                device_attribute: DeviceAttribute = device_proxy.read_attribute(attribute_name)
            result = device_attribute.value  # ty: ignore[unresolved-attribute]
        except (tango.DevFailed, RuntimeError):
            self.logger.exception(
                "Could not read attribute [%s] on [%s]",
                attribute_name,
                self._tango_device_fqdn,
            )
            raise
        if log_read:
            self.logger.debug(
                "Result of reading [%s] on [%s] is [%s]",
                attribute_name,
                self._tango_device_fqdn,
                result,
            )
        return result

    def write_attribute_value(self, attribute_name: str, attribute_value: Any) -> None:
        """Check the connection and write an attribute.

        Raises:
            faults.StateModelError: If ``control_allowed()`` fails
            tango.DevFailed: If there is an error writing the attribute.
            RuntimeError: If there is a connection interruption creating a device proxy.

        """
        try:
            self.control_allowed()
        except faults.StateModelError as err:
            self.logger.error(str(err))
            raise

        self.logger.debug(
            "About to write attribute [%s] on device [%s]",
            attribute_name,
            self._tango_device_fqdn,
        )

        try:
            device_proxy = self._device_proxy_factory(self._tango_device_fqdn)
            with tango.EnsureOmniThread():
                device_proxy.write_attribute(attribute_name, attribute_value)
        except (tango.DevFailed, RuntimeError):
            self.logger.exception(
                "Could not write to attribute [%s] with [%s] on [%s]",
                attribute_name,
                attribute_value,
                self._tango_device_fqdn,
            )
            raise

    def start_communicating(self) -> None:
        """Establish communication with the device."""
        self._update_communication_state(CommunicationStatus.NOT_ESTABLISHED)
        self.logger.info(
            f"Establishing communication with {self._tango_device_fqdn}.", extra=OPERATOR_TAG
        )
        self._dp_factory_signal.clear()
        self._tango_device_monitor.monitor()
        self._start_event_consumer_thread()

    def stop_communicating(self) -> None:
        """Stop communication with the device."""
        self.logger.info(
            f"Stopping communication with {self._tango_device_fqdn}.", extra=OPERATOR_TAG
        )
        self._dp_factory_signal.set()
        self._tango_device_monitor.stop_monitoring()
        self._active_attr_event_subscriptions.clear()
        self._stop_event_consumer_thread()
        self._events_queue.queue.clear()
        self._update_communication_state(CommunicationStatus.DISABLED)
