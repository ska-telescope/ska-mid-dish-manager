"""Test Abort."""

import pytest

from ska_mid_dish_manager.models.constants import (
    AP_MANAGER_TRL_FAMILY_NAME,
    MAX_AZIMUTH,
    MAX_ELEVATION_SCIENCE,
    MIN_AZIMUTH_ACU,
    MIN_ELEVATION_SCIENCE,
    STOW_ELEVATION_DEGREES,
    STOW_ELEVATION_DEGREES_ACU_SIMULATOR,
)
from ska_mid_dish_manager.models.dish_enums import (
    Band,
    DishMode,
    PointingState,
    TrackTableLoadMode,
)
from tests.utils import calculate_slew_target, remove_subscriptions, setup_subscriptions


@pytest.mark.acceptance
def test_abort_scan(
    monitor_tango_servers,
    event_store_class,
    dish_manager_proxy,
    spf_device_proxy,
):
    """Test AbortScan aborts the executing long running command."""
    dish_mode_event_store = event_store_class()
    progress_event_store = event_store_class()
    result_event_store = event_store_class()
    cmds_in_queue_store = event_store_class()

    attr_cb_mapping = {
        "dishMode": dish_mode_event_store,
        "lrcFinished": result_event_store,
        "lrcQueue": cmds_in_queue_store,
        "lrcExecuting": progress_event_store,
    }
    subscriptions = setup_subscriptions(dish_manager_proxy, attr_cb_mapping)
    dish_manager_proxy.SetStowMode()
    dish_mode_event_store.wait_for_value(DishMode.STOW, timeout=120)

    dish_manager_proxy.ConfigureBand3(True)

    [[_], [unique_id]] = dish_manager_proxy.AbortScan()
    # confirm Configure action was aborted
    result_event_store.wait_for_finished_command_result(
        unique_id, '[0, "Abort sequence completed. Abort completed OK"]', timeout=30
    )
    progress_event_store.wait_for_progress_update("ConfigureBand3 aborted", timeout=30)

    # confirm that abort finished and the queue is cleared
    cmds_in_queue_store.wait_for_value((), timeout=30)
    # check that the dish is left in STOW as part of the Abort sequence
    assert dish_manager_proxy.dishMode == DishMode.STOW

    remove_subscriptions(subscriptions)


@pytest.fixture
def track_a_sample(
    event_store_class,
    dish_manager_proxy,
    ds_device_proxy,
):
    """Execute a track command to slew the dish to a new position."""
    main_event_store = event_store_class()
    band_event_store = event_store_class()
    result_event_store = event_store_class()

    attr_cb_mapping = {
        "dishMode": main_event_store,
        "pointingState": main_event_store,
        "lrcFinished": result_event_store,
        "configuredBand": band_event_store,
    }
    subscriptions = setup_subscriptions(dish_manager_proxy, attr_cb_mapping)

    dish_manager_proxy.ConfigureBand1(True)
    band_event_store.wait_for_value(Band.B1, timeout=30)
    main_event_store.wait_for_value(DishMode.OPERATE, timeout=30, proxy=dish_manager_proxy)

    # Load a track table
    current_az, current_el = dish_manager_proxy.achievedPointing[1:]
    current_time_tai_s = ds_device_proxy.GetCurrentTAIOffset()

    # Use constant azimuth and elevation to track for simplicity
    reference_az = current_az
    reference_el = current_el
    # if near limits, adjust to be well within limits
    if current_el >= MAX_ELEVATION_SCIENCE:
        reference_el = current_el - 10.0
    if current_el <= MIN_ELEVATION_SCIENCE:
        reference_el = current_el + 10.0
    if current_az >= MAX_AZIMUTH:
        reference_az = current_az - 10.0
    # Use the ACU min elevation to ensure limits are not exceeded
    # regardless of dish structure type
    if current_az <= MIN_AZIMUTH_ACU:
        reference_az = current_az + 10.0

    # create a long track table with last three reference positions the same
    track_table = [
        current_time_tai_s + 3,
        reference_az,
        reference_el,
        current_time_tai_s + 5,
        reference_az,
        reference_el,
        current_time_tai_s + 7,
        reference_az,
        reference_el,
        current_time_tai_s + 20,
        reference_az,
        reference_el,
        current_time_tai_s + 30,
        reference_az,
        reference_el,
    ]

    dish_manager_proxy.trackTableLoadMode = TrackTableLoadMode.NEW
    dish_manager_proxy.programTrackTable = track_table

    [[_], [unique_id]] = dish_manager_proxy.Track()
    # Wait for the track command to return
    result_event_store.wait_for_command_id(unique_id, timeout=30)
    main_event_store.wait_for_value(PointingState.TRACK, timeout=30)

    remove_subscriptions(subscriptions)
    yield


@pytest.mark.acceptance
def test_abort_scan_during_track(
    monitor_tango_servers,
    track_a_sample,
    event_store_class,
    dish_manager_proxy,
):
    """Test that AbortScan aborts the executing track command."""
    result_event_store = event_store_class()
    main_event_store = event_store_class()

    attr_cb_mapping = {
        "dishMode": main_event_store,
        "lrcFinished": result_event_store,
    }
    subscriptions = setup_subscriptions(dish_manager_proxy, attr_cb_mapping)

    # Call Abort on DishManager
    [[_], [unique_id]] = dish_manager_proxy.AbortScan()
    result_event_store.wait_for_finished_command_result(
        unique_id, '[0, "Abort sequence completed. Abort completed OK"]', timeout=30
    )

    main_event_store.wait_for_value(DishMode.STANDBY_FP, timeout=10)
    assert dish_manager_proxy.dishMode == DishMode.STANDBY_FP

    remove_subscriptions(subscriptions)


@pytest.mark.acceptance
def test_abort_scan_during_slew(
    monitor_tango_servers,
    event_store_class,
    dish_manager_proxy,
    ds_device_fqdn,
):
    """Test that AbortScan aborts the executing slew command."""
    result_event_store = event_store_class()
    main_event_store = event_store_class()
    pointing_state_event_store = event_store_class()
    configured_band_event_store = event_store_class()

    attr_cb_mapping = {
        "dishMode": main_event_store,
        "pointingState": pointing_state_event_store,
        "lrcFinished": result_event_store,
        "configuredBand": configured_band_event_store,
    }
    subscriptions = setup_subscriptions(dish_manager_proxy, attr_cb_mapping)

    dish_manager_proxy.ConfigureBand1(True)
    configured_band_event_store.wait_for_value(Band.B1, timeout=30)
    main_event_store.wait_for_value(DishMode.OPERATE, timeout=30)

    # Slew the dish
    current_az, current_el = dish_manager_proxy.achievedPointing[1:]
    requested_az, requested_el = calculate_slew_target(
        ds_device_fqdn, current_az, current_el, 30.0, 15.0
    )
    dish_manager_proxy.Slew([requested_az, requested_el])
    pointing_state_event_store.wait_for_value(PointingState.SLEW, timeout=30)

    # Call Abort on DishManager
    [[_], [unique_id]] = dish_manager_proxy.AbortScan()
    result_event_store.wait_for_finished_command_result(
        unique_id, '[0, "Abort sequence completed. Abort completed OK"]', timeout=30
    )

    main_event_store.wait_for_value(DishMode.STANDBY_FP, timeout=30)
    # Check that the dish is in standby FP mode
    assert dish_manager_proxy.dishMode == DishMode.STANDBY_FP
    # Check that the dish did not slew to the requested position
    achieved_az, achieved_el = dish_manager_proxy.achievedPointing[1:]
    assert achieved_az != pytest.approx(requested_az)
    assert achieved_el != pytest.approx(requested_el)

    remove_subscriptions(subscriptions)


@pytest.mark.acceptance
def test_abort_scan_during_stow(
    monitor_tango_servers,
    event_store_class,
    dish_manager_proxy,
    ds_device_proxy,
):
    """Test that AbortScan aborts the executing stow command."""
    result_event_store = event_store_class()
    main_event_store = event_store_class()

    attr_cb_mapping = {
        "dishMode": main_event_store,
        "pointingState": main_event_store,
        "lrcFinished": result_event_store,
    }
    subscriptions = setup_subscriptions(dish_manager_proxy, attr_cb_mapping)

    # If already in stow position, move to different position
    # so that effort of aborting stow can be observed
    current_pointing = dish_manager_proxy.achievedPointing
    desired_el = 70.0
    if current_pointing[2] == pytest.approx(STOW_ELEVATION_DEGREES):
        ds_device_proxy.Slew([current_pointing[1], desired_el])
        main_event_store.clear_queue()
        main_event_store.wait_for_value(PointingState.READY, timeout=30)

    # Stow the dish
    dish_manager_proxy.SetStowMode()
    main_event_store.wait_for_value(PointingState.SLEW, timeout=30)

    # Call Abort on DishManager
    [[_], [unique_id]] = dish_manager_proxy.AbortScan()
    result_event_store.wait_for_finished_command_result(
        unique_id, '[0, "Abort sequence completed. Abort completed OK"]', timeout=30
    )

    main_event_store.wait_for_value(DishMode.STANDBY_FP, timeout=30)
    # Check that the dish is in standby FP mode
    assert dish_manager_proxy.dishMode == DishMode.STANDBY_FP
    # Check that the dish did not slew to the stow position
    # Get the expected stow elevation based on whether the DS or
    # AP Manager is being monitored
    ds_fqdn = ds_device_proxy.name()
    if AP_MANAGER_TRL_FAMILY_NAME in ds_fqdn:
        stow_el_position = STOW_ELEVATION_DEGREES_ACU_SIMULATOR
    else:
        stow_el_position = STOW_ELEVATION_DEGREES

    achieved_el = dish_manager_proxy.achievedPointing[2]
    assert achieved_el != pytest.approx(stow_el_position)

    remove_subscriptions(subscriptions)


@pytest.mark.acceptance
def test_abort_scan_in_maintenance_mode(
    monitor_tango_servers,
    event_store_class,
    dish_manager_proxy,
):
    """Test that AbortScan only cancels LRC in maintenance mode."""
    lrc_finished_events = event_store_class()
    main_event_store = event_store_class()

    attr_cb_mapping = {
        "dishMode": main_event_store,
        "lrcFinished": lrc_finished_events,
    }
    subscriptions = setup_subscriptions(dish_manager_proxy, attr_cb_mapping)

    if dish_manager_proxy.dishMode != DishMode.MAINTENANCE:
        dish_manager_proxy.SetMaintenanceMode()
        main_event_store.wait_for_value(DishMode.MAINTENANCE, timeout=180)

    [[_], [unique_id]] = dish_manager_proxy.AbortScan()
    lrc_finished_events.wait_for_finished_command_result(
        unique_id, '[0, "Abort completed OK"]', timeout=30
    )

    # check that the dish is in maintenance mode
    assert dish_manager_proxy.dishMode == DishMode.MAINTENANCE
    remove_subscriptions(subscriptions)
