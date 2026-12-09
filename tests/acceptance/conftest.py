"""Fixtures for running ska-mid-dish-manager acceptance tests."""

import asyncio
import logging
import os
import time

import pytest
import tango
from aiokatcp import Client
from ska_control_model import CommunicationStatus
from ska_control_model.future import ControlMode
from ska_ser_logging import configure_logging

from ska_mid_dish_manager.models.constants import (
    AP_MANAGER_TRL_FAMILY_NAME,
    DEFAULT_ACTION_TIMEOUT_S,
)
from ska_mid_dish_manager.models.dish_enums import (
    DishMode,
    DSOperatingMode,
    DSPowerState,
)
from tests.utils import (
    EventPrinter,
    TrackedDevice,
    remove_subscriptions,
    setup_subscriptions,
)

configure_logging()
logger = logging.getLogger(__name__)

DEFAULT_MK_WEATHER_SIMULATOR_PORT = "7147"
SUB_DEVICE_CONNECTION_TIMEOUT_S = 300


def _is_device_defined(device_fqdn: str) -> bool:
    """Return whether a device is defined in the Tango database (i.e. deployed)."""
    try:
        tango.DeviceProxy(device_fqdn)
    except tango.DevFailed:
        return False
    return True


@pytest.fixture(scope="session", autouse=True)
def wait_for_sub_device_connections(dish_manager_device_fqdn, b5dc_device_fqdn, wms_device_fqdn):
    """Wait for DishManager to be connected to its sub-devices before any test runs.

    k8s-wait only waits for the DishManager device servers. Straight after a deployment
    the DS manager can still be connecting to the DSC, and DishManager to its
    sub-devices, so the first test's fixtures would read sub-device attributes that have
    no value yet.

    Checks the <x>ConnectionState attributes on DishManager, skipping sub-devices that are
    not deployed (B5DC and WMS are not in every deployment) or whose control mode on
    DishManager is NO_MONITOR_NO_CONTROL.
    """
    dish_manager_proxy = tango.DeviceProxy(dish_manager_device_fqdn)

    def is_monitored(control_mode_attribute: str) -> bool:
        """A sub-device in NO_MONITOR_NO_CONTROL is not connected to by DishManager."""
        control_mode = dish_manager_proxy.read_attribute(control_mode_attribute).value
        return ControlMode(control_mode) != ControlMode.NO_MONITOR_NO_CONTROL

    connection_attributes = ["dsConnectionState", "dscConnectionState"]
    if is_monitored("spfControlMode"):
        connection_attributes.append("spfConnectionState")
    if is_monitored("spfrxControlMode"):
        connection_attributes.append("spfrxConnectionState")
    if is_monitored("b5dcControlMode") and _is_device_defined(b5dc_device_fqdn):
        connection_attributes.append("b5dcConnectionState")
    if _is_device_defined(wms_device_fqdn):
        connection_attributes.append("wmsConnectionState")

    def not_established() -> dict[str, str]:
        states = {}
        for attribute in connection_attributes:
            try:
                state = CommunicationStatus(dish_manager_proxy.read_attribute(attribute).value)
            except tango.DevFailed as err:
                states[attribute] = err.args[0].desc.strip()
                continue
            if state != CommunicationStatus.ESTABLISHED:
                states[attribute] = state.name
        return states

    deadline = time.time() + SUB_DEVICE_CONNECTION_TIMEOUT_S
    waiting = not_established()
    while waiting and time.time() < deadline:
        time.sleep(1)
        waiting = not_established()
    if waiting:
        raise RuntimeError(
            f"DishManager not connected to its sub-devices after "
            f"{SUB_DEVICE_CONNECTION_TIMEOUT_S}s: {waiting}. "
            f"DishManager status: {dish_manager_proxy.status()}"
        )


@pytest.fixture(scope="function", autouse=True)
def log_test_lifecycle(request):
    logger.info(f"== START TEST: {request.node.name} ==")
    yield
    logger.info(f"== END TEST: {request.node.name} ==")


@pytest.fixture
def undo_raise_exceptions(spf_device_proxy, spfrx_device_proxy):
    """Undo any updates to raiseCmdException in SPF and SPFRx."""
    yield
    spf_device_proxy.raiseCmdException = False
    spfrx_device_proxy.raiseCmdException = False


@pytest.fixture
def toggle_skip_attributes(spf_device_proxy):
    """Ensure that attribute updates on spf is restored."""
    # Set a flag on SPF to skip attribute updates.
    # This is useful to ensure that the long running command
    # does not finish executing
    spf_device_proxy.skipAttributeUpdates = True
    yield
    spf_device_proxy.skipAttributeUpdates = False


@pytest.fixture
def restore_action_timeout(dish_manager_proxy):
    """Ensure that attribute updates on spf is restored."""
    yield
    dish_manager_proxy.actionTimeoutSeconds = DEFAULT_ACTION_TIMEOUT_S


@pytest.fixture(scope="package")
def dish_manager_proxy(dish_manager_device_fqdn):
    dev_proxy = tango.DeviceProxy(dish_manager_device_fqdn)
    # increase client request timeout to 5 seconds
    dev_proxy.set_timeout_millis(5000)
    return dev_proxy


@pytest.fixture(scope="package")
def ds_device_proxy(ds_device_fqdn):
    dev_proxy = tango.DeviceProxy(ds_device_fqdn)
    # increase client request timeout to 5 seconds
    dev_proxy.set_timeout_millis(5000)
    return dev_proxy


@pytest.fixture(scope="package")
def b5dc_device_proxy(b5dc_device_fqdn):
    dev_proxy = tango.DeviceProxy(b5dc_device_fqdn)
    # increase client request timeout to 5 seconds
    dev_proxy.set_timeout_millis(5000)
    return dev_proxy


@pytest.fixture(scope="package")
def spf_device_proxy(spf_device_fqdn):
    return tango.DeviceProxy(spf_device_fqdn)


@pytest.fixture(scope="package")
def spfrx_device_proxy(spfrx_device_fqdn):
    return tango.DeviceProxy(spfrx_device_fqdn)


@pytest.fixture(scope="package")
def wms_device_proxy(wms_device_fqdn):
    return tango.DeviceProxy(wms_device_fqdn)


def pytest_addoption(parser):
    """Register the KATCP weather simulator endpoint."""
    default_mk_wms_svc_name = "katcp-wms-sim-s1-svc"
    namespace = os.environ.get("KUBE_NAMESPACE", "")
    cluster_domain = os.environ.get("CLUSTER_DOMAIN", "")

    if namespace and cluster_domain:
        default_endpoint = (
            f"{default_mk_wms_svc_name}.{namespace}.svc.{cluster_domain}:"
            f"{DEFAULT_MK_WEATHER_SIMULATOR_PORT}"
        )
    else:
        default_endpoint = f"{default_mk_wms_svc_name}:{DEFAULT_MK_WEATHER_SIMULATOR_PORT}"

    parser.addoption(
        "--weather-simulator-endpoint",
        action="store",
        default=default_endpoint,
        help="Endpoint for the KATCP weather simulator",
    )


@pytest.fixture(scope="session")
def weather_simulator_endpoint(request):
    """Retrieve the KATCP weather simulator endpoint."""
    return request.config.getoption("--weather-simulator-endpoint")


@pytest.fixture(scope="package")
def trigger_weather_sensor(weather_simulator_endpoint):
    """Trigger a weather sensor on the KATCP weather simulator."""

    def trigger(sensor, value, duration):
        async def _trigger():
            host, port = weather_simulator_endpoint.rsplit(":", 1)
            port = int(port)

            logger.info(
                "Connecting to weather simulator at %s:%s",
                host,
                port,
            )

            try:
                client = await asyncio.wait_for(
                    Client.connect(host, port),
                    timeout=10,
                )
            except asyncio.TimeoutError as exc:
                raise TimeoutError(
                    f"Timed out connecting to weather simulator at {host}:{port}"
                ) from exc

            try:
                logger.info(
                    "Triggering sensor=%s, value=%s, duration=%s",
                    sensor,
                    value,
                    duration,
                )

                result = await asyncio.wait_for(
                    client.request(
                        "trigger-weather-sensor",
                        sensor,
                        str(value),
                        str(duration),
                    ),
                    timeout=10,
                )

                logger.info("Weather sensor trigger response: %s", result)
                return result

            except asyncio.TimeoutError as exc:
                raise TimeoutError(
                    f"Timed out triggering sensor {sensor!r} at {host}:{port}"
                ) from exc

            finally:
                client.close()

        return asyncio.run(_trigger())

    return trigger


@pytest.fixture
def monitor_tango_servers(request: pytest.FixtureRequest, dish_manager_proxy, ds_device_proxy):
    event_files_dir = request.config.getoption("--event-storage-files-path")
    if event_files_dir is None:
        yield None
        return

    if not os.path.exists(event_files_dir):
        os.makedirs(event_files_dir)

    file_name = ".".join((f"events_{request.node.name}", "txt"))
    file_path = os.path.join(event_files_dir, file_name)

    dm_tracker = TrackedDevice(
        dish_manager_proxy,
        (
            "dishmode",
            "capturing",
            "healthstate",
            "pointingstate",
            "b1capabilitystate",
            "b2capabilitystate",
            "b3capabilitystate",
            "b4capabilitystate",
            "b5acapabilitystate",
            "b5bcapabilitystate",
            "achievedtargetlock",
            "dsccmdauth",
            "dscctrlstate",
            "configuretargetlock",
            "achievedpointing",
            "configuredband",
            "spfconnectionstate",
            "spfrxconnectionstate",
            "dsconnectionstate",
            "b5dcconnectionstate",
            "lastTangoEventError",
            "lrcExecuting",
            "lrcFinished",
            "lrcQueue",
        ),
    )
    ds_tracker = TrackedDevice(
        ds_device_proxy,
        (
            "operatingMode",
            "powerState",
            "healthState",
            "pointingState",
            "indexerPosition",
            "achievedPointing",
            "achievedTargetLock",
            "dscCmdAuth",
            "dscCtrlState",
            "configureTargetLock",
        ),
    )

    event_printer = EventPrinter(file_path, (dm_tracker, ds_tracker))
    with event_printer:
        with open(file_path, "a", encoding="utf-8") as open_file:
            open_file.write("\n\nEvents set up, test starting\n")
        yield


@pytest.fixture
def reset_dish_to_standby(
    event_store_class,
    dish_manager_proxy,
    ds_device_proxy,
    spf_device_proxy,
    spfrx_device_proxy,
):
    """Reset the tango devices to a fresh state before each test."""
    # this wait is very important for our AUTOMATED tests!!!
    # ensure lrc mechanisim is shut down before resetting the
    # sub devices to a clean state for the next test.
    # this will also cancel any action whose timeout has not
    # expired before the test wait_for_value assertion fails
    lrc_finished_events = event_store_class()
    abort_subscriptions = setup_subscriptions(
        dish_manager_proxy, {"lrcFinished": lrc_finished_events}
    )
    [[_], [uid]] = dish_manager_proxy.Abort()
    try:
        lrc_finished_events.wait_for_finished_command_result(
            uid, '[0, "Abort completed OK"]', timeout=15
        )
    finally:
        remove_subscriptions(abort_subscriptions)

    subscriptions = {}
    op_mode_events = event_store_class()
    power_state_events = event_store_class()
    dish_mode_events = event_store_class()
    subscriptions.update(
        setup_subscriptions(
            ds_device_proxy,
            {"operatingMode": op_mode_events, "powerState": power_state_events},
        )
    )
    subscriptions.update(setup_subscriptions(dish_manager_proxy, {"dishMode": dish_mode_events}))

    # reset the simulated devices
    spfrx_device_proxy.ResetToDefault()
    spf_device_proxy.ResetToDefault()

    update_messages = []

    try:
        # Special case to get the APManager out of STARTUP to STANDBY operatingMode
        if (
            ds_device_proxy.operatingMode == DSOperatingMode.STARTUP
            and AP_MANAGER_TRL_FAMILY_NAME in ds_device_proxy.name()
        ):
            ds_device_proxy.SetStandbyMode()
            op_mode_events.wait_for_value(DSOperatingMode.STANDBY, timeout=20)
            power_state_events.wait_for_value(DSPowerState.LOW_POWER, timeout=20)

        if dish_manager_proxy.dishMode == DishMode.MAINTENANCE:
            ds_device_proxy.TakeAuthority()
            # wait 10s for the horn to go off
            dish_mode_events.get_queue_values(timeout=10)

            dish_manager_proxy.SetStowMode()
            dish_mode_events.wait_for_value(DishMode.STOW, timeout=120)
            update_messages.append("Got dishmode out of MAINTENANCE into STOW")

        if ds_device_proxy.operatingMode != DSOperatingMode.STANDBY:
            ds_device_proxy.SetStandbyMode()
            op_mode_events.wait_for_value(DSOperatingMode.STANDBY, timeout=60)
            update_messages.append("DS not in standby, got it into STANDBY")

        # go to FP
        if ds_device_proxy.powerState != DSPowerState.FULL_POWER:
            ds_device_proxy.SetPowerMode([0.0, 14.7])
            power_state_events.wait_for_value(DSPowerState.FULL_POWER, timeout=20)
            update_messages.append("Got DS to FP")

        if dish_manager_proxy.dishMode != DishMode.STANDBY_FP:
            # drop earlier events so an old STANDBY_FP event can't satisfy the wait
            dish_mode_events.clear_queue()
            dish_manager_proxy.SetStandbyFPMode()
            dish_mode_events.wait_for_value(DishMode.STANDBY_FP, timeout=30)

    except (RuntimeError, tango.DevFailed, AssertionError):
        logger.exception(
            "Failed to get to known state. Successfully completed: %s", update_messages
        )
        logger.error("DishManager status: %s", dish_manager_proxy.status())
        logger.error("DSManager status: %s", ds_device_proxy.status())
        logger.error("\n\nDM component state: %s\n\n", dish_manager_proxy.GetComponentStates())
        raise
    finally:
        remove_subscriptions(subscriptions)

    yield
