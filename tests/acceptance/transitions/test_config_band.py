"""Test ConfigureBand2."""

import pytest
from ska_control_model import ResultCode
from ska_mid_dish_dcp_lib.device.b5dc_device_mappings import B5dcFrequency

from ska_mid_dish_manager.models.constants import AP_MANAGER_TRL_FAMILY_NAME
from ska_mid_dish_manager.models.dish_enums import Band, DishMode
from tests.utils import remove_subscriptions, setup_subscriptions


@pytest.fixture
def slow_spfrx_proxy(spfrx_device_proxy, event_store_class):
    """Make the SPFRx configureband slower."""
    # introduce a delay in SPFRx band configuration to simulate a
    # long-running operation (10s before and 10s during configuration)
    spfrx_device_proxy.configureBandStartDelay = 10
    spfrx_device_proxy.configureModeDuration = 10

    yield spfrx_device_proxy

    event_store = event_store_class()

    retry_interval = 1
    timeout = 60

    counter = 0
    while spfrx_device_proxy.configureBandStartDelay != 0.5 and counter <= timeout:
        counter += 1
        try:
            spfrx_device_proxy.configureBandStartDelay = 0.5
            spfrx_device_proxy.configureModeDuration = 0.5
        except Exception:
            event_store.get_queue_values(timeout=retry_interval)


@pytest.mark.acceptance
def test_configure_band_a(monitor_tango_servers, event_store_class, dish_manager_proxy):
    """Test ConfigureBand2."""
    dm_event_store = event_store_class()
    config_band_event_store = event_store_class()
    result_event_store = event_store_class()
    progress_event_store = event_store_class()

    attr_cb_mapping = {
        "dishMode": dm_event_store,
        "configuredBand": config_band_event_store,
        "lrcExecuting": progress_event_store,
        "lrcFinished": result_event_store,
    }
    subscriptions = setup_subscriptions(dish_manager_proxy, attr_cb_mapping)

    # make sure configuredBand is not B2
    if dish_manager_proxy.configuredBand != Band.B1:
        [[_], [unique_id]] = dish_manager_proxy.ConfigureBand1(True)
        result_event_store.wait_for_command_id(unique_id, timeout=30)
        assert dish_manager_proxy.configuredBand == Band.B1
        assert dm_event_store.wait_for_value(DishMode.OPERATE, timeout=60)

    dm_event_store.clear_queue()
    config_band_event_store.clear_queue()
    progress_event_store.clear_queue()

    [[_], [unique_id]] = dish_manager_proxy.ConfigureBand2(True)
    result_event_store.wait_for_finished_command_result(
        unique_id, '[0, "SetOperateMode completed."]', timeout=30
    )
    config_band_event_store.wait_for_value(Band.B2, timeout=30)
    # wait for dish mode CONFIG then OPERATE
    dm_event_store.wait_for_value(DishMode.OPERATE, timeout=30)
    assert dish_manager_proxy.configuredBand == Band.B2
    assert dish_manager_proxy.dishMode == DishMode.OPERATE

    expected_progress_updates = [
        # ConfigureBand2
        "Running SetIndexPosition on device DS",
        "SPFRX.ConfigureBand2 started",
        "Awaiting DS indexerposition change to B2",
        "Awaiting SPFRX operatingmode change to CONFIGURE",
        "Awaiting SPFRX configuredband change to B2",
        "Awaiting DS indexerposition change to B2",
        "SPFRX configuredband changed to B2",
        "SPFRX.Wait for configuredband 2 completed",
        "ConfigureBand2: Wait for configuredband 2 on device SPFRX completed",
        "ConfigureBand2 complete",
        "ConfigureBand2 complete. Triggering on success action.",
        # # Then SetOperateMode
        "SPF operatingmode already OPERATE, not fanning out SetOperateMode command",
        "DS operatingmode already POINT, not fanning out SetPointMode command",
        "SetOperateMode completed.",
    ]

    events = progress_event_store.get_queue_values()
    events_string = "".join([str(attr_value) for _, attr_value in events])
    for message in expected_progress_updates:
        assert message in events_string

    remove_subscriptions(subscriptions)


@pytest.mark.acceptance
@pytest.mark.parametrize(
    ("band_request", "expected_band", "message_str"),
    [
        ("ConfigureBand1", Band.B1, "B1"),
        ("ConfigureBand3", Band.B3, "B3"),
        ("ConfigureBand4", Band.B4, "B4"),
        ("ConfigureBand5a", Band.B5a, "B5a"),
        ("ConfigureBand5b", Band.B5b, "B5b"),
        # End up in B2 again
        ("ConfigureBand2", Band.B2, "B2"),
    ],
)
def test_configure_band_b(
    band_request: str,
    expected_band: Band,
    message_str: str,
    monitor_tango_servers,
    event_store_class,
    dish_manager_proxy,
    ds_device_fqdn,
):
    """Test ConfigureBand."""
    if AP_MANAGER_TRL_FAMILY_NAME in ds_device_fqdn and band_request in [
        "ConfigureBand4",
        "ConfigureBand5a",
        "ConfigureBand5b",
    ]:
        pytest.skip(reason=f"Skipping {band_request} test for unsupported command on APManager.")

    # Just skip the band we already are in
    if expected_band == dish_manager_proxy.configuredBand:
        pytest.skip(f"Already in band {expected_band}")  # ty: ignore[too-many-positional-arguments]

    main_event_store = event_store_class()
    dish_mode_event_store = event_store_class()
    result_event_store = event_store_class()
    progress_event_store = event_store_class()

    attr_cb_mapping = {
        "configuredBand": main_event_store,
        "dishMode": dish_mode_event_store,
        "lrcExecuting": progress_event_store,
        "lrcFinished": result_event_store,
    }
    subscriptions = setup_subscriptions(dish_manager_proxy, attr_cb_mapping)

    res = dish_manager_proxy.command_inout(band_request, True)
    assert res
    assert len(res) == 2
    [_], [unique_id] = res
    main_event_store.wait_for_value(expected_band, timeout=15)
    assert dish_manager_proxy.configuredBand == expected_band

    spfrx_config_band_cmd = f"SPFRX.{band_request}"
    if expected_band == Band.B5b:
        spfrx_config_band_cmd = "SPFRX.ConfigureBand1"
        message_str = "B1"

    expected_progress_updates = [
        f"{spfrx_config_band_cmd} started",
        "Running SetIndexPosition on device DS",
        f"Running {spfrx_config_band_cmd.replace('SPFRX.', '')} on device SPFRX",
        f"Awaiting SPFRX configuredband change to {message_str}",
    ]
    events = progress_event_store.wait_for_progress_update(f"{band_request} complete", timeout=6)
    events_string = "".join([str(event.attr_value.value) for event in events])

    # Check that all the expected progress messages appeared
    # in the event store.
    for message in expected_progress_updates:
        assert message in events_string

    # "<band_request> complete" is reported before the final SetOperateMode step, so wait for
    # the command to finish and the dish to settle in OPERATE. Otherwise the next test can
    # command the dish while it is still changing band and its dishMode is UNKNOWN.
    result_event_store.wait_for_finished_command_result(
        unique_id, '[0, "SetOperateMode completed."]', timeout=30
    )
    dish_mode_event_store.wait_for_value(DishMode.OPERATE, timeout=30)

    remove_subscriptions(subscriptions)


@pytest.mark.acceptance
def test_configure_band_2_from_stow(
    monitor_tango_servers,
    event_store_class,
    dish_manager_proxy,
):
    """Test ConfigureBand2."""
    dm_event_store = event_store_class()
    config_band_event_store = event_store_class()
    result_event_store = event_store_class()
    progress_event_store = event_store_class()

    attr_cb_mapping = {
        "dishMode": dm_event_store,
        "configuredBand": config_band_event_store,
        "lrcExecuting": progress_event_store,
        "lrcFinished": result_event_store,
    }
    subscriptions = setup_subscriptions(dish_manager_proxy, attr_cb_mapping)

    # make sure configuredBand is not B2
    [[_], [unique_id]] = dish_manager_proxy.ConfigureBand1(True)
    result_event_store.wait_for_finished_command_result(
        unique_id, '[0, "SetOperateMode completed."]', timeout=30
    )
    assert dish_manager_proxy.configuredBand == Band.B1
    assert dish_manager_proxy.dishMode == DishMode.OPERATE

    dm_event_store.clear_queue()
    config_band_event_store.clear_queue()
    progress_event_store.clear_queue()

    # Stow the dish
    current_el = dish_manager_proxy.achievedPointing[2]
    stow_position = 90.2  # NOTE We have no defined STOW position for the AP Manager
    estimate_stow_duration = stow_position - current_el  # elevation speed is 1 degree per second
    [[result_code], [message]] = dish_manager_proxy.SetStowMode()
    # SetStowMode is a fast command: its message is the command reply, not an LRC progress update
    assert result_code == ResultCode.STARTED
    assert message == "Stow called on Dish Structure, monitor achievedPointing and dishmode"
    dm_event_store.wait_for_value(DishMode.STOW, timeout=estimate_stow_duration + 10)

    [[_], [unique_id]] = dish_manager_proxy.ConfigureBand2(True)
    result_event_store.wait_for_finished_command_result(
        unique_id, '[0, "ConfigureBand2 completed."]', timeout=30
    )
    config_band_event_store.wait_for_value(Band.B2, timeout=30)

    expected_progress_updates = [
        "ConfigureBand2 started",
        "DS.SetIndexPosition started",
        "Awaiting DS indexerposition change to B2",
        "Running SetIndexPosition on device DS",
        "SPFRX.ConfigureBand2 started",
        "Running ConfigureBand2 on device SPFRX",
        "ConfigureBand2 on SPFRX timeout is 0",
        "Awaiting SPFRX operatingmode change to CONFIGURE",
        "Running Wait for operatingMode.CONFIGURE on device SPFRX",
        "Awaiting SPFRX operatingmode change to CONFIGURE",
        "SPFRX operatingmode changed to CONFIGURE",
        "SPFRX.Wait for operatingMode.CONFIGURE completed",
        "ConfigureBand2: Wait for operatingMode.CONFIGURE on device SPFRX completed",
        "Awaiting SPFRX operatingmode change to OPERATE",
        "Running Wait for operatingMode.OPERATE on device SPFRX",
        "Awaiting SPFRX operatingmode change to OPERATE",
        "SPFRX operatingmode changed to OPERATE",
        "SPFRX.Wait for operatingMode.OPERATE completed",
        "ConfigureBand2: Wait for operatingMode.OPERATE on device SPFRX completed",
        "Awaiting SPFRX configuredband change to B2",
        "Running Wait for configuredband 2 on device SPFRX",
        "Awaiting SPFRX configuredband change to B2",
        "SPFRX configuredband changed to B2",
        "SPFRX.Wait for configuredband 2 completed",
        "ConfigureBand2: Wait for configuredband 2 on device SPFRX completed",
        "ConfigureBand2 completed.",
    ]

    events = progress_event_store.get_queue_values(timeout=0)

    events_string = "".join([str(attr_value) for _, attr_value in events])
    for message in expected_progress_updates:
        assert message in events_string

    assert dish_manager_proxy.configuredBand == Band.B2
    assert dish_manager_proxy.dishMode == DishMode.STOW

    remove_subscriptions(subscriptions)


@pytest.mark.acceptance
def test_configure_band_json(
    monitor_tango_servers,
    event_store_class,
    dish_manager_proxy,
):
    """Test ConfigureBand with JSON string."""
    dm_event_store = event_store_class()
    config_band_event_store = event_store_class()
    result_event_store = event_store_class()
    progress_event_store = event_store_class()

    attr_cb_mapping = {
        "dishMode": dm_event_store,
        "configuredBand": config_band_event_store,
        "lrcExecuting": progress_event_store,
        "lrcFinished": result_event_store,
    }
    subscriptions = setup_subscriptions(dish_manager_proxy, attr_cb_mapping)

    json_payload_1 = """
    {
        "dish": {
            "receiver_band": "1",
            "spfrx_processing_parameters": [
                {
                    "dishes": ["all"],
                    "sync_pps": true
                }
            ]
        }
    }
    """
    # make sure configuredBand is not B2
    [[_], [unique_id]] = dish_manager_proxy.ConfigureBand(json_payload_1)
    result_event_store.wait_for_finished_command_result(
        unique_id, '[0, "SetOperateMode completed."]', timeout=30
    )
    assert dish_manager_proxy.configuredBand == Band.B1
    assert dish_manager_proxy.dishMode == DishMode.OPERATE

    dm_event_store.clear_queue()
    config_band_event_store.clear_queue()
    progress_event_store.clear_queue()

    json_payload_2 = """
    {
        "dish": {
            "receiver_band": "2",
            "spfrx_processing_parameters": [
                {
                    "dishes": ["all"],
                    "sync_pps": true
                }
            ]
        }
    }
    """
    [[_], [unique_id]] = dish_manager_proxy.ConfigureBand(json_payload_2)
    result_event_store.wait_for_finished_command_result(
        unique_id, '[0, "SetOperateMode completed."]', timeout=30
    )
    assert dish_manager_proxy.configuredBand == Band.B2
    assert dish_manager_proxy.dishMode == DishMode.OPERATE

    expected_progress_updates = [
        # ConfigureBand
        "ConfigureBand started",
        "DS.SetIndexPosition started",
        "Awaiting DS indexerposition change to B2",
        "Running SetIndexPosition on device DS",
        "SPFRX.ConfigureBand started",
        "Awaiting SPFRX configuredband, operatingmode change to B2, OPERATE",
        "Running ConfigureBand on device SPFRX",
        "ConfigureBand on SPFRX timeout is 0",
        "Awaiting SPFRX operatingmode change to CONFIGURE",
        "Running Wait for operatingMode.CONFIGURE on device SPFRX",
        "Awaiting SPFRX operatingmode change to CONFIGURE",
        "SPFRX operatingmode changed to CONFIGURE",
        "SPFRX.Wait for operatingMode.CONFIGURE completed",
        "ConfigureBand: Wait for operatingMode.CONFIGURE on device SPFRX completed",
        "Awaiting SPFRX operatingmode change to OPERATE",
        "Running Wait for operatingMode.OPERATE on device SPFRX",
        "Awaiting SPFRX operatingmode change to OPERATE",
        "SPFRX operatingmode changed to OPERATE",
        "SPFRX.Wait for operatingMode.OPERATE completed",
        "ConfigureBand: Wait for operatingMode.OPERATE on device SPFRX completed",
        "Awaiting SPFRX configuredband change to B2",
        "Running Wait for configuredband 2 on device SPFRX",
        "Awaiting SPFRX configuredband change to B2",
        "SPFRX configuredband changed to B2",
        "SPFRX.Wait for configuredband 2 completed",
        "ConfigureBand: Wait for configuredband 2 on device SPFRX completed",
        "ConfigureBand complete. Triggering on success action.",
        "SetOperateMode started",
        "SPF operatingmode already OPERATE, not fanning out SetOperateMode command",
        "DS operatingmode already POINT, not fanning out SetPointMode command",
        "Fanned out commands: None",
        "Awaiting dishmode change to OPERATE",
        "SetOperateMode completed.",
    ]

    events = progress_event_store.get_queue_values(timeout=0)

    events_string = "".join([str(attr_value) for _, attr_value in events])
    for message in expected_progress_updates:
        assert message in events_string

    # Do it again to check result
    result_event_store.clear_queue()
    progress_event_store.clear_queue()
    # Check that dish manager allows configure band when already in requested band
    # but does not set the indexer position again.
    [[_], [unique_id]] = dish_manager_proxy.ConfigureBand(json_payload_2)
    result_event_store.wait_for_finished_command_result(
        unique_id, '[0, "SetOperateMode completed."]', timeout=30
    )
    assert dish_manager_proxy.configuredBand == Band.B2
    dm_event_store.wait_for_value(DishMode.OPERATE, timeout=60)

    expected_progress_updates = [
        "ConfigureBand started",
        "SPFRX.ConfigureBand started",
        "Awaiting SPFRX configuredband, operatingmode change to B2, OPERATE",
        "Running ConfigureBand on device SPFRX",
        "ConfigureBand on SPFRX timeout is 0",
        "Awaiting SPFRX operatingmode change to CONFIGURE",
        "Running Wait for operatingMode.CONFIGURE on device SPFRX",
        "Awaiting SPFRX operatingmode change to CONFIGURE",
        "SPFRX operatingmode changed to CONFIGURE",
        "SPFRX.Wait for operatingMode.CONFIGURE completed",
        "ConfigureBand: Wait for operatingMode.CONFIGURE on device SPFRX completed",
        "Awaiting SPFRX operatingmode change to OPERATE",
        "Running Wait for operatingMode.OPERATE on device SPFRX",
        "Awaiting SPFRX operatingmode change to OPERATE",
        "SPFRX operatingmode changed to OPERATE",
        "SPFRX.Wait for operatingMode.OPERATE completed",
        "ConfigureBand: Wait for operatingMode.OPERATE on device SPFRX completed",
        "Awaiting SPFRX configuredband change to B2",
        "Running Wait for configuredband 2 on device SPFRX",
        "Awaiting SPFRX configuredband change to B2",
        "SPFRX configuredband changed to B2",
        "SPFRX.Wait for configuredband 2 completed",
        "ConfigureBand: Wait for configuredband 2 on device SPFRX completed",
        "ConfigureBand complete. Triggering on success action.",
        "SetOperateMode started",
        "SPF operatingmode already OPERATE, not fanning out SetOperateMode command",
        "DS operatingmode already POINT, not fanning out SetPointMode command",
        "Fanned out commands: None",
        "Awaiting dishmode change to OPERATE",
        "SetOperateMode completed.",
    ]

    events = progress_event_store.get_queue_values(timeout=0)

    events_string = "".join([str(attr_value) for _, attr_value in events])
    for message in expected_progress_updates:
        assert message in events_string

    remove_subscriptions(subscriptions)


@pytest.mark.b5dc
@pytest.mark.acceptance
def test_configure_band_json_with_b5dc_fanout(
    monitor_tango_servers,
    event_store_class,
    dish_manager_proxy,
    b5dc_device_proxy,
):
    """Test ConfigureBand with receiver band 5b and sub band configuration."""
    dm_event_store = event_store_class()
    config_band_event_store = event_store_class()
    result_event_store = event_store_class()
    progress_event_store = event_store_class()

    dm_attr_cb_mapping = {
        "dishMode": dm_event_store,
        "configuredBand": config_band_event_store,
        "lrcExecuting": progress_event_store,
        "lrcFinished": result_event_store,
    }

    # Setup Dish Manager subscriptions
    subscriptions = setup_subscriptions(dish_manager_proxy, dm_attr_cb_mapping)

    # Setup B5DC proxy subscription to subband attr
    b5dc_subband_evt_store = event_store_class()

    b5dc_subband_sub = setup_subscriptions(
        b5dc_device_proxy, {"rfcmFrequency": b5dc_subband_evt_store}
    )

    # Ensure configuredBand is not B5b
    json_payload_1 = """
    {
        "dish": {
            "receiver_band": "2",
            "spfrx_processing_parameters": [
                {
                    "dishes": ["all"],
                    "sync_pps": true
                }
            ]
        }
    }
    """
    [[_], [unique_id]] = dish_manager_proxy.ConfigureBand(json_payload_1)
    result_event_store.wait_for_finished_command_result(
        unique_id, "[0, 'SetOperateMode completed.']", timeout=60
    )
    assert dish_manager_proxy.configuredBand == Band.B2
    assert dish_manager_proxy.dishMode == DishMode.OPERATE

    # Ensure B5dc proxy sub band is not 11.1GHz
    current_sub_band = b5dc_device_proxy.rfcmFrequency
    if current_sub_band == B5dcFrequency.F_11_1_GHZ.frequency_value_ghz():
        b5dc_device_proxy.SetFrequency(B5dcFrequency.F_13_2_GHZ)

        # Increased timeout period to account for the polling
        # loop refreshing the b5dc attribute values
        b5dc_subband_evt_store.wait_for_value(B5dcFrequency.F_13_2_GHZ.frequency_value_ghz(), 30)

    dm_event_store.clear_queue()
    b5dc_subband_evt_store.clear_queue()

    json_payload_with_sub_band = """
    {
        "dish": {
            "receiver_band": "5b",
            "sub_band": "1",
            "spfrx_processing_parameters": [
                {
                    "dishes": ["all"],
                    "sync_pps": true
                }
            ]
        }
    }
    """
    [[_], [unique_id]] = dish_manager_proxy.ConfigureBand(json_payload_with_sub_band)
    result_event_store.wait_for_finished_command_result(
        unique_id, "[0, 'SetOperateMode completed.']", timeout=60
    )
    assert dish_manager_proxy.configuredBand == Band.B5b
    assert dish_manager_proxy.dishMode == DishMode.OPERATE
    assert b5dc_subband_evt_store.wait_for_value(
        B5dcFrequency.F_11_1_GHZ.frequency_value_ghz(), 30
    )

    expected_status_updates = [
        "ConfigureBand started",
        "DS.SetIndexPosition started",
        "Awaiting DS indexerposition change to B2",
        "Running SetIndexPosition on device DS",
        "SPFRX.ConfigureBand started",
        "Awaiting SPFRX configuredband, operatingmode change to B2, OPERATE",
        "Running ConfigureBand on device SPFRX",
        "ConfigureBand on SPFRX timeout is 0",
        "Awaiting SPFRX operatingmode change to CONFIGURE",
        "Running Wait for operatingMode.CONFIGURE on device SPFRX",
        "Awaiting SPFRX operatingmode change to CONFIGURE",
        "SPFRX operatingmode changed to CONFIGURE",
        "SPFRX.Wait for operatingMode.CONFIGURE completed",
        "ConfigureBand: Wait for operatingMode.CONFIGURE on device SPFRX completed",
        "Awaiting SPFRX operatingmode change to OPERATE",
        "Running Wait for operatingMode.OPERATE on device SPFRX",
        "Awaiting SPFRX operatingmode change to OPERATE",
        "SPFRX operatingmode changed to OPERATE",
        "SPFRX.Wait for operatingMode.OPERATE completed",
        "ConfigureBand: Wait for operatingMode.OPERATE on device SPFRX completed",
        "Awaiting SPFRX configuredband change to B2",
        "Running Wait for configuredband 2 on device SPFRX",
        "Awaiting SPFRX configuredband change to B2",
        "SPFRX configuredband changed to B2",
        "SPFRX.Wait for configuredband 2 completed",
    ]

    events = progress_event_store.get_queue_values(timeout=0)

    events_string = "".join([str(attr_value) for _, attr_value in events])
    for message in expected_status_updates:
        assert message in events_string

    remove_subscriptions(b5dc_subband_sub)
    remove_subscriptions(subscriptions)


@pytest.mark.acceptance
def test_configure_band_6_from_stow(
    monitor_tango_servers,
    event_store_class,
    dish_manager_proxy,
):
    """Test ConfigureBand6."""
    dm_event_store = event_store_class()
    config_band_event_store = event_store_class()
    result_event_store = event_store_class()
    progress_event_store = event_store_class()

    attr_cb_mapping = {
        "dishMode": dm_event_store,
        "configuredBand": config_band_event_store,
        "lrcExecuting": progress_event_store,
        "lrcFinished": result_event_store,
    }
    subscriptions = setup_subscriptions(dish_manager_proxy, attr_cb_mapping)

    # make sure configuredBand is not B2
    [[_], [unique_id]] = dish_manager_proxy.ConfigureBand1(True)
    result_event_store.wait_for_finished_command_result(
        unique_id, '[0, "SetOperateMode completed."]', timeout=30
    )
    assert dish_manager_proxy.configuredBand == Band.B1
    assert dish_manager_proxy.dishMode == DishMode.OPERATE

    dm_event_store.clear_queue()
    config_band_event_store.clear_queue()
    progress_event_store.clear_queue()

    # Stow the dish
    current_el = dish_manager_proxy.achievedPointing[2]
    stow_position = 90.2
    estimate_stow_duration = stow_position - current_el  # elevation speed is 1 degree per second
    dish_manager_proxy.SetStowMode()
    dm_event_store.wait_for_value(DishMode.STOW, timeout=estimate_stow_duration + 10)

    [[_], [unique_id]] = dish_manager_proxy.ConfigureBand6()
    result_event_store.wait_for_finished_command_result(
        unique_id, '[0, "ConfigureBand6 completed."]', timeout=30
    )
    config_band_event_store.wait_for_value(Band.B6, timeout=30)

    expected_progress_updates = [
        # ConfigureBand6
        "Fanned out commands: DS.SetIndexPosition",
        "Awaiting DS indexerposition change to B6",
        "Awaiting configuredband change to B6",
        "DS indexerposition changed to B6",
        "DS.SetIndexPosition completed",
    ]

    events = progress_event_store.get_queue_values(timeout=0)

    events_string = "".join([str(attr_value) for _, attr_value in events])
    for message in expected_progress_updates:
        assert message in events_string

    assert dish_manager_proxy.configuredBand == Band.B6
    assert dish_manager_proxy.dishMode == DishMode.STOW

    remove_subscriptions(subscriptions)


@pytest.mark.acceptance
def test_slow_spfrx_configure_band(
    monitor_tango_servers, event_store_class, dish_manager_proxy, slow_spfrx_proxy
):
    """Test ConfigureBand with JSON string with a slow SPFRx."""
    assert slow_spfrx_proxy.configureBandStartDelay == 10
    assert slow_spfrx_proxy.configureModeDuration == 10
    dm_event_store = event_store_class()
    result_event_store = event_store_class()
    progress_event_store = event_store_class()

    attr_cb_mapping = {
        "dishMode": dm_event_store,
        "lrcExecuting": progress_event_store,
        "lrcFinished": result_event_store,
    }
    subscriptions = setup_subscriptions(dish_manager_proxy, attr_cb_mapping)

    json_payload_1 = """
    {
        "dish": {
            "receiver_band": "1",
            "spfrx_processing_parameters": [
                {
                    "dishes": ["all"],
                    "sync_pps": true
                }
            ]
        }
    }
    """
    # make sure configuredBand is not B2
    [[_], [unique_id]] = dish_manager_proxy.ConfigureBand(json_payload_1)
    result_event_store.wait_for_finished_command_result(
        unique_id,
        '[0, "SetOperateMode completed."]',
        timeout=60,
    )

    assert dish_manager_proxy.dishMode == DishMode.OPERATE
    assert dish_manager_proxy.configuredBand == Band.B1

    result_event_store.clear_queue()
    progress_event_store.clear_queue()
    dm_event_store.clear_queue()

    json_payload_2 = """
    {
        "dish": {
            "receiver_band": "2",
            "spfrx_processing_parameters": [
                {
                    "dishes": ["all"],
                    "sync_pps": true
                }
            ]
        }
    }
    """
    [[_], [unique_id]] = dish_manager_proxy.ConfigureBand(json_payload_2)
    result_event_store.wait_for_finished_command_result(
        unique_id, '[0, "SetOperateMode completed."]', timeout=30
    )

    assert dish_manager_proxy.dishMode == DishMode.OPERATE
    assert dish_manager_proxy.configuredBand == Band.B2
    events = progress_event_store.get_queue_values(timeout=0)

    expected_progress_updates = (
        "ConfigureBand started",
        "DS.SetIndexPosition started",
        "Awaiting DS indexerposition change to B2",
        "Running SetIndexPosition on device DS",
        "SPFRX.ConfigureBand started",
        "Awaiting SPFRX configuredband, operatingmode change to B2, OPERATE",
        "Running ConfigureBand on device SPFRX",
        "ConfigureBand on SPFRX timeout is 0",
        "Awaiting SPFRX operatingmode change to CONFIGURE",
        "Running Wait for operatingMode.CONFIGURE on device SPFRX",
        "Awaiting SPFRX operatingmode change to CONFIGURE",
        "SPFRX operatingmode changed to CONFIGURE",
        "SPFRX.Wait for operatingMode.CONFIGURE completed",
        "ConfigureBand: Wait for operatingMode.CONFIGURE on device SPFRX completed",
        "Awaiting SPFRX operatingmode change to OPERATE",
        "Running Wait for operatingMode.OPERATE on device SPFRX",
        "Awaiting SPFRX operatingmode change to OPERATE",
        "SPFRX operatingmode changed to OPERATE",
        "SPFRX.Wait for operatingMode.OPERATE completed",
        "ConfigureBand: Wait for operatingMode.OPERATE on device SPFRX completed",
        "Awaiting SPFRX configuredband change to B2",
        "Running Wait for configuredband 2 on device SPFRX",
        "Awaiting SPFRX configuredband change to B2",
        "SPFRX configuredband changed to B2",
        "SPFRX.Wait for configuredband 2 completed",
        "ConfigureBand: Wait for configuredband 2 on device SPFRX completed",
        "ConfigureBand complete. Triggering on success action.",
        "SetOperateMode started",
        "SPF operatingmode already OPERATE, not fanning out SetOperateMode command",
        "DS operatingmode already POINT, not fanning out SetPointMode command",
        "Fanned out commands: None",
        "Awaiting dishmode change to OPERATE",
        "SetOperateMode completed.",
    )

    events_string = " ".join([str(attr_value) for _, attr_value in events])
    for message in expected_progress_updates:
        assert message in events_string

    # Do it again to check result
    result_event_store.clear_queue()
    progress_event_store.clear_queue()
    dm_event_store.clear_queue()
    # Check that dish manager allows configure band when already in requested band
    # but does not set the indexer position again.
    [[_], [unique_id]] = dish_manager_proxy.ConfigureBand(json_payload_2)
    result_event = result_event_store.wait_for_finished_command_result(
        unique_id, '[0, "SetOperateMode completed."]', timeout=30
    )

    config_event = dm_event_store.wait_for_value(DishMode.CONFIG, timeout=20)
    operate_event = dm_event_store.wait_for_value(DishMode.OPERATE, timeout=20)
    assert dish_manager_proxy.configuredBand == Band.B2

    # Check that the LRC finishes AFTER all the mode transitions
    assert result_event.reception_date.totime() > config_event.reception_date.totime()
    assert result_event.reception_date.totime() > operate_event.reception_date.totime()

    # Check that we go CONFIG -> OPERATE
    assert operate_event.reception_date.totime() > config_event.reception_date.totime()

    expected_progress_updates = [
        # ConfigureBand action
        "ConfigureBand started",
        "SPFRX.ConfigureBand started",
        "Awaiting SPFRX configuredband, operatingmode change to B2, OPERATE",
        "Running ConfigureBand on device SPFRX",
        "ConfigureBand on SPFRX timeout is 0",
        "Awaiting SPFRX operatingmode change to CONFIGURE",
        "Running Wait for operatingMode.CONFIGURE on device SPFRX",
        "Awaiting SPFRX operatingmode change to CONFIGURE",
        "SPFRX operatingmode changed to CONFIGURE",
        "SPFRX.Wait for operatingMode.CONFIGURE completed",
        "ConfigureBand: Wait for operatingMode.CONFIGURE on device SPFRX completed",
        "Awaiting SPFRX operatingmode change to OPERATE",
        "Running Wait for operatingMode.OPERATE on device SPFRX",
        "Awaiting SPFRX operatingmode change to OPERATE",
        "SPFRX operatingmode changed to OPERATE",
        "SPFRX.Wait for operatingMode.OPERATE completed",
        "ConfigureBand: Wait for operatingMode.OPERATE on device SPFRX completed",
        "Awaiting SPFRX configuredband change to B2",
        "Running Wait for configuredband 2 on device SPFRX",
        "Awaiting SPFRX configuredband change to B2",
        "SPFRX configuredband changed to B2",
        "SPFRX.Wait for configuredband 2 completed",
        "ConfigureBand: Wait for configuredband 2 on device SPFRX completed",
        "ConfigureBand complete. Triggering on success action.",
        # SetOperateMode action
        "SetOperateMode started",
        "SPF operatingmode already OPERATE, not fanning out SetOperateMode command",
        "DS operatingmode already POINT, not fanning out SetPointMode command",
        "Fanned out commands: None",
        "Awaiting dishmode change to OPERATE",
        "SetOperateMode completed.",
    ]

    events = progress_event_store.get_queue_values(timeout=0)

    events_string = "".join([str(attr_value) for _, attr_value in events])
    for message in expected_progress_updates:
        assert message in events_string

    remove_subscriptions(subscriptions)
