"""Unit tests checking generic component manager behaviour."""

import logging
import threading
from functools import partial
from threading import Event
from unittest.mock import MagicMock, patch

import pytest
import tango
from ska_control_model import CommunicationStatus, TaskStatus
from ska_control_model.future import ControlMode
from ska_tango_base import faults

from ska_mid_dish_manager.component_managers.tango_device_cm import TangoDeviceComponentManager

LOGGER = logging.getLogger(__name__)


def comm_state_callback(signal: threading.Event, communication_state: CommunicationStatus):
    pass


def construct_mock_valid_event_data(attr_name: str) -> tango.EventData:
    """Construct a mock valid event data for a given attribute."""
    mock_attr_value = MagicMock(name=f"mock_{attr_name}_value")
    mock_attr_value.name = attr_name

    mock_valid_event_data = tango.EventData()
    mock_valid_event_data.attr_value = mock_attr_value
    mock_valid_event_data.err = False
    return mock_valid_event_data


def construct_mock_invalid_quality_event_data(attr_name: str) -> tango.EventData:
    """Construct a mock attribute with invalid quality for a given attribute."""
    mock_attr_value = MagicMock(name=f"mock_{attr_name}_value")
    mock_attr_value.name = attr_name
    mock_attr_value.quality = tango.AttrQuality.ATTR_INVALID

    mock_valid_event_data = tango.EventData()
    mock_valid_event_data.attr_value = mock_attr_value
    mock_valid_event_data.err = True
    return mock_valid_event_data


def construct_mock_error_event_data(attr_name: str, reason: str) -> tango.EventData:
    """Construct a mock error event data for a given attribute."""
    mock_dev_errors = tango.DevError()
    mock_dev_errors.reason = reason

    mock_error_event_data = tango.EventData(errors=(mock_dev_errors,))
    mock_error_event_data.attr_name = f"tango://1.2.3.4:10000/some/tango/device/{attr_name}"
    mock_error_event_data.err = True
    return mock_error_event_data


def _raise_control_disabled() -> None:
    """DishManager.check_component_controlled when control is disabled."""
    raise faults.StateModelError("Control is disabled: controlMode is MONITOR_NO_CONTROL")


def _make_tc_manager(check_component_controlled=None) -> TangoDeviceComponentManager:
    """Build a component manager with a mocked device proxy factory."""
    tc_manager = TangoDeviceComponentManager(
        "a/b/c",
        LOGGER,
        ("some_attr",),
        check_component_controlled=check_component_controlled,
    )
    tc_manager._device_proxy_factory = MagicMock(name="mock_device_proxy_factory")
    return tc_manager


@pytest.mark.unit
@patch("ska_mid_dish_manager.component_managers.device_proxy_factory.tango")
def test_happy_path(patched_tango, caplog):
    """Tango device is reachable and communicates with component manager.

    Tango layer is mocked and checks are made on the mock for expected
    calls made when communication is established and component is
    updated accordingly
    """
    caplog.set_level(logging.DEBUG)

    tc_manager = TangoDeviceComponentManager(
        "a/b/c",
        LOGGER,
        ("some_attr",),
    )

    # configure mock and start communication
    tc_manager._fetch_build_state_information = MagicMock(name="mock_build_state")
    communication_state_changed = Event()
    tc_manager._communication_state_callback = partial(
        comm_state_callback, communication_state_changed
    )

    # Set up a valid mock event for some_attr
    mock_some_attr_event_data = construct_mock_valid_event_data("some_attr")
    # send valid events to the queue to trigger the valid event callback
    tc_manager.dispatch_event(mock_some_attr_event_data)

    # wait a bit for the state to change
    communication_state_changed.wait(timeout=1)
    assert tc_manager.communication_state == CommunicationStatus.ESTABLISHED


@pytest.mark.unit
@patch("ska_mid_dish_manager.component_managers.device_proxy_factory.tango")
def test_connection_with_invalid_attr(patched_tango, caplog):
    """Tango device establishes connection with invalid attribute quality."""
    caplog.set_level(logging.DEBUG)

    tc_manager = TangoDeviceComponentManager(
        "a/b/c",
        LOGGER,
        ("some_attr",),
    )

    # configure mock and start communication
    tc_manager._fetch_build_state_information = MagicMock(name="mock_build_state")
    communication_state_changed = Event()
    tc_manager._communication_state_callback = partial(
        comm_state_callback, communication_state_changed
    )

    # Set up an attribute with err and quality invalid
    mock_some_attr_event_data = construct_mock_invalid_quality_event_data("some_attr")
    # send valid events to the queue to trigger the valid event callback
    tc_manager.dispatch_event(mock_some_attr_event_data)

    # wait a bit for the state to change
    communication_state_changed.wait(timeout=1)
    assert tc_manager.communication_state == CommunicationStatus.ESTABLISHED


@pytest.mark.unit
@patch(
    "ska_mid_dish_manager.component_managers.device_proxy_factory.DeviceProxyManager.get_cached_proxy"
)
def test_device_goes_away(patch_cache_proxy, caplog):
    """Start up the component_manager.
    Signal a lost connection via an event
    Check for updated communication state.
    """
    caplog.set_level(logging.DEBUG)

    tc_manager = TangoDeviceComponentManager(
        "a/b/c",
        LOGGER,
        ("some_Attr", "some_other_attr"),
    )

    # configure mock and start communication
    tc_manager._fetch_build_state_information = MagicMock(name="mock_build_state")
    communication_state_changed = Event()
    tc_manager._communication_state_callback = partial(
        comm_state_callback, communication_state_changed
    )

    # Set up a valid mock event for some_attr and some_other_attr
    mock_some_attr_event_data = construct_mock_valid_event_data("some_attr")
    mock_some_other_attr_event_data = construct_mock_valid_event_data("some_other_attr")
    # send valid events to the queue to trigger the valid event callback
    tc_manager.dispatch_event(mock_some_attr_event_data)
    tc_manager.dispatch_event(mock_some_other_attr_event_data)
    # wait a bit for the state to change
    communication_state_changed.wait(timeout=1)
    assert tc_manager.communication_state == CommunicationStatus.ESTABLISHED

    # Set up an error mock event (API_MissedEvent), no action taken
    mock_some_attr_error_event_data = construct_mock_error_event_data(
        "some_attr", "API_MissedEvent"
    )
    # Trigger a failure event
    tc_manager.dispatch_event(mock_some_attr_error_event_data)
    # wait a bit for the state to change
    communication_state_changed.wait(timeout=1)
    assert tc_manager.communication_state == CommunicationStatus.ESTABLISHED

    # Set up a mock device proxy that raises DevFailed on ping
    mock_device_proxy = MagicMock(name="mock_device_proxy")
    mock_device_proxy.ping.side_effect = tango.DevFailed()
    patch_cache_proxy.return_value = mock_device_proxy
    # Set up an error mock event (API_EventTimeout)
    mock_some_attr_error_event_data = construct_mock_error_event_data(
        "some_attr", "API_EventTimeout"
    )
    # Trigger a failure event
    tc_manager.dispatch_event(mock_some_attr_error_event_data)
    # wait a bit for the state to change
    communication_state_changed.wait(timeout=1)
    assert tc_manager.communication_state == CommunicationStatus.NOT_ESTABLISHED

    # trigger a valid event
    tc_manager.dispatch_event(mock_some_attr_event_data)
    # wait a bit for the state to change
    communication_state_changed.wait(timeout=1)
    assert tc_manager.communication_state == CommunicationStatus.ESTABLISHED


@pytest.mark.unit
@patch(
    "ska_mid_dish_manager.component_managers.device_proxy_factory.DeviceProxyManager.get_cached_proxy"
)
def test_error_event_details_are_reported(patch_cache_proxy, caplog):
    """Error events report the device, attribute and reason on the error callback."""
    caplog.set_level(logging.DEBUG)

    tango_error_callback = MagicMock(name="mock_tango_error_callback")
    tc_manager = TangoDeviceComponentManager(
        "a/b/c",
        LOGGER,
        ("some_attr",),
        tango_error_callback=tango_error_callback,
    )

    # errors which are not actioned any further are still reported
    tc_manager.dispatch_event(construct_mock_error_event_data("some_attr", "API_MissedEvent"))
    tango_error_callback.assert_called_once_with("a/b/c", "some_attr", "API_MissedEvent")

    # so are the errors which flip the communication state
    mock_device_proxy = MagicMock(name="mock_device_proxy")
    mock_device_proxy.ping.side_effect = tango.DevFailed()
    patch_cache_proxy.return_value = mock_device_proxy

    tc_manager.dispatch_event(construct_mock_error_event_data("some_attr", "API_EventTimeout"))
    tango_error_callback.assert_called_with("a/b/c", "some_attr", "API_EventTimeout")
    assert tc_manager.communication_state == CommunicationStatus.NOT_ESTABLISHED

    # the callback is not called for valid events
    assert tango_error_callback.call_count == 2
    tc_manager.dispatch_event(construct_mock_valid_event_data("some_attr"))
    assert tango_error_callback.call_count == 2


@pytest.mark.unit
def test_error_event_reporting_failure_is_contained(caplog):
    """A failing tango error callback does not break error event handling."""
    caplog.set_level(logging.DEBUG)

    tango_error_callback = MagicMock(name="mock_tango_error_callback")
    tango_error_callback.side_effect = ValueError("something went wrong")
    tc_manager = TangoDeviceComponentManager(
        "a/b/c",
        LOGGER,
        ("some_attr",),
        tango_error_callback=tango_error_callback,
    )

    tc_manager.dispatch_event(construct_mock_error_event_data("some_attr", "API_MissedEvent"))

    assert "Error occured reporting the last tango error" in caplog.text


@pytest.mark.unit
def test_control_allowed_by_default():
    """Control is allowed when no check is given and the sub-device is MONITOR_AND_CONTROL."""
    tc_manager = _make_tc_manager()

    assert tc_manager.configured_control_mode == ControlMode.MONITOR_AND_CONTROL
    tc_manager.control_allowed()  # does not raise


@pytest.mark.unit
def test_control_allowed_when_dish_manager_controlled():
    """Control is allowed when DishManager's controlMode check passes."""
    check = MagicMock(name="mock_check_component_controlled")
    tc_manager = _make_tc_manager(check)

    tc_manager.control_allowed()
    check.assert_called_once_with()


@pytest.mark.unit
def test_control_not_allowed_when_dish_manager_not_controlled():
    """DishManager's own controlMode blocks control of the sub-device."""
    tc_manager = _make_tc_manager(_raise_control_disabled)

    with pytest.raises(faults.StateModelError, match="DishManager control is disabled"):
        tc_manager.control_allowed()


@pytest.mark.unit
@pytest.mark.parametrize(
    "mode", [ControlMode.NO_MONITOR_NO_CONTROL, ControlMode.MONITOR_NO_CONTROL]
)
def test_control_not_allowed_when_sub_device_not_controlled(mode):
    """The control mode configured for the sub-device blocks control of it."""
    tc_manager = _make_tc_manager()
    tc_manager.configured_control_mode = mode

    with pytest.raises(
        faults.StateModelError, match=f"a/b/c: sub-component control mode is {mode.name}"
    ):
        tc_manager.control_allowed()


@pytest.mark.unit
def test_dish_manager_check_reported_before_sub_device_check():
    """When both control modes block control, DishManager's is reported."""
    tc_manager = _make_tc_manager(_raise_control_disabled)
    tc_manager.configured_control_mode = ControlMode.NO_MONITOR_NO_CONTROL

    with pytest.raises(faults.StateModelError, match="DishManager control is disabled"):
        tc_manager.control_allowed()


@pytest.mark.unit
@pytest.mark.parametrize(
    "check, sub_device_mode, expected_reason",
    [
        (
            _raise_control_disabled,
            ControlMode.MONITOR_AND_CONTROL,
            "DishManager control is disabled",
        ),
        (None, ControlMode.NO_MONITOR_NO_CONTROL, "control mode is NO_MONITOR_NO_CONTROL"),
    ],
)
def test_execute_command_rejected_when_control_not_allowed(
    check, sub_device_mode, expected_reason, caplog
):
    """execute_command returns FAILED without contacting the device."""
    tc_manager = _make_tc_manager(check)
    tc_manager.configured_control_mode = sub_device_mode

    task_status, msg = tc_manager.execute_command("SomeCommand", None)

    assert task_status == TaskStatus.FAILED
    assert expected_reason in msg
    assert expected_reason in caplog.text
    tc_manager._device_proxy_factory.assert_not_called()


@pytest.mark.unit
def test_execute_command_sent_when_control_allowed():
    """execute_command reaches the device when control is allowed."""
    tc_manager = _make_tc_manager(MagicMock())
    device_proxy = tc_manager._device_proxy_factory.return_value
    device_proxy.command_inout.return_value = None

    task_status, msg = tc_manager.execute_command("SomeCommand", 1)

    device_proxy.command_inout.assert_called_once_with("SomeCommand", 1)
    assert task_status == TaskStatus.IN_PROGRESS
    assert msg == "SomeCommand successfully executed"


@pytest.mark.unit
@pytest.mark.parametrize(
    "check, sub_device_mode, expected_reason",
    [
        (
            _raise_control_disabled,
            ControlMode.MONITOR_AND_CONTROL,
            "DishManager control is disabled",
        ),
        (None, ControlMode.NO_MONITOR_NO_CONTROL, "control mode is NO_MONITOR_NO_CONTROL"),
    ],
)
def test_write_attribute_value_rejected_when_control_not_allowed(
    check, sub_device_mode, expected_reason
):
    """write_attribute_value raises faults.StateModelError without contacting the device."""
    tc_manager = _make_tc_manager(check)
    tc_manager.configured_control_mode = sub_device_mode

    with pytest.raises(faults.StateModelError, match=expected_reason):
        tc_manager.write_attribute_value("some_attr", 1)
    tc_manager._device_proxy_factory.assert_not_called()


@pytest.mark.unit
def test_write_attribute_value_written_when_control_allowed():
    """write_attribute_value reaches the device when control is allowed."""
    tc_manager = _make_tc_manager(MagicMock())

    tc_manager.write_attribute_value("some_attr", 1)

    device_proxy = tc_manager._device_proxy_factory.return_value
    device_proxy.write_attribute.assert_called_once_with("some_attr", 1)


@pytest.mark.unit
def test_read_attribute_value_not_blocked_by_control_mode():
    """Reads only need monitoring, so the control checks do not apply."""
    tc_manager = _make_tc_manager(_raise_control_disabled)
    tc_manager.configured_control_mode = ControlMode.NO_MONITOR_NO_CONTROL
    device_proxy = tc_manager._device_proxy_factory.return_value
    device_proxy.read_attribute.return_value.value = 42

    assert tc_manager.read_attribute_value("some_attr") == 42
