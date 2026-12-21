import logging
import threading
from unittest.mock import MagicMock

import pytest
from ska_tango_base.software_bus.testing import bus_test_context

from ska_mid_dish_manager.attr_signals.conn_states import ConnectionStateSignalsMixin
from ska_mid_dish_manager.component_managers.dish_manager_cm import DishManagerComponentManager
from ska_mid_dish_manager.models.constants import (
    AP_MANAGER_TRL_FAMILY_NAME,
    DEFAULT_ACTION_TIMEOUT_S,
    DEFAULT_B5DC_PROXY_TRL,
    DEFAULT_DISH_MANAGER_TRL,
    DEFAULT_SPFC_TRL,
    DEFAULT_SPFRX_TRL,
    DEFAULT_WATCHDOG_TIMEOUT,
    MEAN_WIND_SPEED_THRESHOLD_MPS,
    WIND_GUST_THRESHOLD_MPS,
)

LOGGER = logging.getLogger(__name__)


@pytest.mark.acceptance
def test_dish_manager_component_manager_threads_management(component_state_store, ds_device_fqdn):
    """Test dish manager component mananger clears threads on stop communication."""
    # Configure the dish structure FQDN properties based on the type (DS/AP) being tested.
    ds_manager_fqdn = ""
    ap_manager_fqdn = ""
    if AP_MANAGER_TRL_FAMILY_NAME in ds_device_fqdn:
        ap_manager_fqdn = ds_device_fqdn
    else:
        ds_manager_fqdn = ds_device_fqdn

    ds_device_trl = ds_device_fqdn
    mock_callable = MagicMock()
    # the bus thread is shut down on leaving the context, before the final thread check
    with bus_test_context(ConnectionStateSignalsMixin()) as shared_bus:
        cm = DishManagerComponentManager(
            LOGGER,
            shared_bus=shared_bus,
            build_state_callback=mock_callable,
            quality_state_callback=mock_callable,
            tango_device_name=DEFAULT_DISH_MANAGER_TRL,
            ds_device_fqdn=ds_manager_fqdn,
            ap_manager_device_fqdn=ap_manager_fqdn,
            spf_device_fqdn=DEFAULT_SPFC_TRL,
            spfrx_device_fqdn=DEFAULT_SPFRX_TRL,
            b5dc_device_fqdn=DEFAULT_B5DC_PROXY_TRL,
            action_timeout_s=DEFAULT_ACTION_TIMEOUT_S,
            communication_state_callback=mock_callable,
            component_state_callback=component_state_store,
            wms_device_names=[],
            wind_stow_callback=mock_callable,
            default_watchdog_timeout=DEFAULT_WATCHDOG_TIMEOUT,
            default_mean_wind_speed_threshold=MEAN_WIND_SPEED_THRESHOLD_MPS,
            default_wind_gust_threshold=WIND_GUST_THRESHOLD_MPS,
        )

        cm.start_communicating()

        threads = threading.enumerate()

        assert (
            len(threads) == 11
        )  # (4x Subscription thread, 4x Consumer thread, MonitorPing thread, SignalBus thread,
        # main thread)
        threads_names = [t.name for t in threads]

        assert "MainThread" in threads_names
        for device_fqdn in [
            ds_device_trl,
            DEFAULT_SPFC_TRL,
            DEFAULT_SPFRX_TRL,
            DEFAULT_B5DC_PROXY_TRL,
        ]:
            fqdn = device_fqdn.replace("-", "_").replace("/", ".")
            assert f"{fqdn}.attribute_subscription_thread" in threads_names
            assert f"{fqdn}.event_consumer_thread" in threads_names
        assert "MonitorPingThread" in threads_names

        cm.stop_communicating()

    threads = threading.enumerate()
    assert len(threads) == 1  # (main thread)
    assert threads[0].name == "MainThread"
