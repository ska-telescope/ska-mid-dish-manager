"""Test command timeout."""

import json
import time

import pytest
import tango

from ska_mid_dish_manager.models.constants import DEFAULT_ACTION_TIMEOUT_S
from ska_mid_dish_manager.models.dish_enums import DishMode, SPFOperatingMode
from tests.utils import remove_subscriptions, setup_subscriptions


@pytest.mark.acceptance
def test_action_timeout(
    monitor_tango_servers,
    event_store_class,
    dish_manager_proxy,
    ds_device_proxy,
    spf_device_proxy,
    restore_action_timeout,
):
    """Test commanded action timeout."""
    dish_mode_event_store = event_store_class()
    result_event_store = event_store_class()
    cmds_in_queue_store = event_store_class()
    spf_operating_mode_store = event_store_class()

    attr_cb_mapping = {
        "dishMode": dish_mode_event_store,
        "lrcFinished": result_event_store,
        "lrcQueue": cmds_in_queue_store,
    }
    subscriptions = setup_subscriptions(dish_manager_proxy, attr_cb_mapping)

    # Precondition: SPF must NOT be in OPERATE, otherwise SetOperateMode skips the SPF fan-out
    # and the action can't time out. STANDBY_FP from the reset fixture leaves SPF in OPERATE.
    sub_id = spf_device_proxy.subscribe_event(
        "operatingMode", tango.EventType.CHANGE_EVENT, spf_operating_mode_store
    )
    spf_operating_mode_store.clear_queue()
    spf_device_proxy.SetStandbyLPMode()
    spf_operating_mode_store.wait_for_value(SPFOperatingMode.STANDBY_LP, timeout=10)
    spf_device_proxy.unsubscribe_event(sub_id)

    try:
        dish_manager_proxy.actionTimeoutSeconds = 5
        spf_device_proxy.skipAttributeUpdates = True

        # Attempt to configure which will take SPF to Operate mode, this won't happen as
        # skipAttributeUpdates was set to True
        [[_], [configure_unique_id]] = dish_manager_proxy.ConfigureBand1(True)

        # Check that the Dish Manager did not transition
        dish_mode_event_store.wait_for_value(DishMode.UNKNOWN, timeout=60)
        assert dish_manager_proxy.dishMode == DishMode.UNKNOWN

        executing_uids = [json.loads(cmd).get("uid") for cmd in dish_manager_proxy.lrcExecuting]

        assert configure_unique_id in executing_uids, (
            f"Command {configure_unique_id} not found in {executing_uids}"
        )

        # Check lrcFinished event for the ConfigureBand1 command timeout
        result_event_store.wait_for_finished_command_result(
            configure_unique_id,
            "[3, \"Action 'SetOperateMode' timed out. Fanned out commands:\"]",
            timeout=30,
        )

        dish_manager_proxy.actionTimeoutSeconds = DEFAULT_ACTION_TIMEOUT_S

        # Bring the dish back to a known state
        # The test configure band times out from StandbyLP mode
        ds_device_proxy.SetStandbyMode()
        dish_mode_event_store.wait_for_value(DishMode.STANDBY_LP, timeout=10)

        [[_], [configure_unique_id]] = dish_manager_proxy.ConfigureBand2(True)

        time.sleep(DEFAULT_ACTION_TIMEOUT_S // 2)

        executing_uids = [json.loads(cmd).get("uid") for cmd in dish_manager_proxy.lrcExecuting]

        assert configure_unique_id in executing_uids, (
            f"Command {configure_unique_id} not found in {executing_uids}"
        )

        # Wait for time out
        result_event_store.wait_for_finished_command_result(
            configure_unique_id,
            "[3, \"Action 'SetStandbyFPMode'\"]",
            timeout=DEFAULT_ACTION_TIMEOUT_S,
        )
    except RuntimeError:
        # Abort only cancels the LRCs. AbortScan also returns the dish to STANDBY_FP, so the
        # following tests start from a known state. The original failure is still raised.
        dish_manager_proxy.AbortScan()
        try:
            dish_mode_event_store.wait_for_value(DishMode.STANDBY_FP, timeout=60)
        except RuntimeError:
            pass
        raise
    finally:
        spf_device_proxy.skipAttributeUpdates = False
        remove_subscriptions(subscriptions)
        dish_manager_proxy.actionTimeoutSeconds = DEFAULT_ACTION_TIMEOUT_S
