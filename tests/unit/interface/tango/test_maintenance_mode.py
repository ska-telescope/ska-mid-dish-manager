"""Unit tests verify SetMaintenanceMode behaviour."""

import json
from unittest.mock import call

import pytest
import tango
from ska_control_model import ResultCode, TaskStatus

from ska_mid_dish_manager.component_managers.ap_manager_cm import APComponentManager
from ska_mid_dish_manager.models.dish_enums import (
    DishMode,
    DSOperatingMode,
    SPFOperatingMode,
    SPFRxOperatingMode,
)
from tests.utils import remove_subscriptions, setup_subscriptions


@pytest.mark.unit
@pytest.mark.forked
def test_happy_case(dish_manager_resources, event_store_class):
    device_proxy, dish_manager_cm = dish_manager_resources
    ds_cm = dish_manager_cm.sub_component_managers["DS"]
    spf_cm = dish_manager_cm.sub_component_managers["SPF"]

    dish_mode_event_store = event_store_class()
    progress_event_store = event_store_class()
    result_event_store = event_store_class()

    attr_cb_mapping = {
        "lrcFinished": result_event_store,
        "dishMode": dish_mode_event_store,
    }

    device_proxy.subscribe_event(
        "lrcExecuting",
        tango.EventType.CHANGE_EVENT,
        progress_event_store,
    )
    subscriptions = setup_subscriptions(device_proxy, attr_cb_mapping)

    device_proxy.SetMaintenanceMode()
    result_event_store.get_queue_values()
    ds_cm._update_component_state(operatingmode=DSOperatingMode.STOW)
    spf_cm._update_component_state(operatingmode=SPFOperatingMode.MAINTENANCE)

    expected_progress_update = "SetMaintenanceMode completed."
    progress_event_store.wait_for_progress_update(expected_progress_update, timeout=60)
    dish_mode_event_store.wait_for_value(DishMode.MAINTENANCE)

    # Check that the ReleaseAuth command was executed
    execute_command_args = ds_cm.execute_command.call_args_list[-1]
    assert execute_command_args == call("ReleaseAuth", None)

    remove_subscriptions(subscriptions)


@pytest.mark.unit
@pytest.mark.forked
def test_happy_case_with_ap_manager(dish_manager_resources_with_ap_manager, event_store_class):
    device_proxy, dish_manager_cm = dish_manager_resources_with_ap_manager
    ds_cm = dish_manager_cm.sub_component_managers["DS"]
    spf_cm = dish_manager_cm.sub_component_managers["SPF"]
    spfrx_cm = dish_manager_cm.sub_component_managers["SPFRX"]

    assert isinstance(ds_cm, APComponentManager)

    # Ensure lrcFinished returns the completed APMaintenance result
    # when attr value read by the action handler
    command_id = "ap_maintenance_command_id"
    ds_cm.execute_command.return_value = (TaskStatus.IN_PROGRESS, command_id)
    ds_cm.read_attribute_value.return_value = (
        json.dumps(
            {
                "uid": command_id,
                "name": "APMaintenance",
                "status": TaskStatus.COMPLETED.name,
                "result": [int(ResultCode.OK), "AP maintenance completed"],
            }
        ),
    )

    # Progress is reported on lrcExecuting
    progress_event_store = event_store_class()
    subscriptions = setup_subscriptions(
        device_proxy,
        {"lrcExecuting": progress_event_store},
    )

    device_proxy.SetMaintenanceMode()

    # The AP path awaits reported operating modes, not a dishMode of STOW.
    ds_cm._update_component_state(operatingmode=DSOperatingMode.MAINTENANCE)
    spf_cm._update_component_state(operatingmode=SPFOperatingMode.MAINTENANCE)
    spfrx_cm._update_component_state(operatingmode=SPFRxOperatingMode.STANDBY)

    progress_event_store.wait_for_progress_update("SetMaintenanceMode completed", timeout=10)

    ds_cm.execute_command.assert_any_call("APMaintenance", None)
    remove_subscriptions(subscriptions)


@pytest.mark.unit
@pytest.mark.forked
def test_ap_maintenance_lrc_failure_finishes_action(
    dish_manager_resources_with_ap_manager, event_store_class
):
    """A failed APMaintenance LRC should fail SetMaintenanceMode without waiting for timeout."""
    device_proxy, dish_manager_cm = dish_manager_resources_with_ap_manager
    ds_cm = dish_manager_cm.sub_component_managers["DS"]
    command_id = "ap_maintenance_command_id"
    failure_message = "AP maintenance failed"
    ds_cm.execute_command.return_value = (TaskStatus.IN_PROGRESS, command_id)
    ds_cm.read_attribute_value.return_value = (
        json.dumps(
            {
                "uid": command_id,
                "name": "APMaintenance",
                "status": TaskStatus.COMPLETED.name,
                "result": [3, failure_message],
            }
        ),
    )

    result_event_store = event_store_class()
    subscriptions = setup_subscriptions(device_proxy, {"lrcFinished": result_event_store})
    [[_], [unique_id]] = device_proxy.SetMaintenanceMode()

    expected_result = json.dumps([3, failure_message])
    result_event_store.wait_for_finished_command_result(unique_id, expected_result, timeout=10)

    remove_subscriptions(subscriptions)


@pytest.mark.unit
@pytest.mark.forked
def test_dish_does_not_stow(dish_manager_resources, event_store_class):
    device_proxy, _ = dish_manager_resources
    result_event_store = event_store_class()

    subscriptions = setup_subscriptions(device_proxy, {"lrcFinished": result_event_store})

    init_dish_mode = device_proxy.dishMode

    device_proxy.SetMaintenanceMode()
    result_event_store.get_queue_values()

    assert device_proxy.dishMode == init_dish_mode

    remove_subscriptions(subscriptions)


@pytest.mark.unit
@pytest.mark.forked
def test_exception_on_callback(dish_manager_resources, event_store_class):
    """Test that SetMaintenanceMode handles exceptions properly when subdevice command fails."""
    device_proxy, dish_manager_cm = dish_manager_resources
    ds_cm = dish_manager_cm.sub_component_managers["DS"]

    result_event_store = event_store_class()

    attr_cb_mapping = {
        "lrcFinished": result_event_store,
    }
    subscriptions = setup_subscriptions(device_proxy, attr_cb_mapping)

    ds_cm.execute_command.return_value = TaskStatus.FAILED, "Simulated failure"

    [[_], [unique_id]] = device_proxy.SetMaintenanceMode()

    expected_result = "[3, 'SetMaintenanceMode failed Simulated failure']"

    result_event_store.wait_for_finished_command_result(unique_id, expected_result, timeout=10)

    remove_subscriptions(subscriptions)
