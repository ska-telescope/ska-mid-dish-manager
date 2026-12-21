"""Tango tests for the connection-state attributes published through the signal bus."""

from typing import cast

import pytest
import tango
from ska_control_model import CommunicationStatus

from ska_mid_dish_manager.component_managers.dish_manager_cm import DishManagerComponentManager
from ska_mid_dish_manager.component_managers.tango_device_cm import TangoDeviceComponentManager
from ska_mid_dish_manager.devices.DishManagerDS import DishManager


@pytest.mark.unit
@pytest.mark.forked
@pytest.mark.parametrize(
    ("attr_name", "expected"),
    [
        # the fixture establishes communication with DS, SPF, SPFRX and B5DC
        ("spfConnectionState", CommunicationStatus.ESTABLISHED),
        ("spfrxConnectionState", CommunicationStatus.ESTABLISHED),
        ("dsConnectionState", CommunicationStatus.ESTABLISHED),
        ("b5dcConnectionState", CommunicationStatus.ESTABLISHED),
        # no WMS devices are configured
        ("wmsConnectionState", CommunicationStatus.DISABLED),
        # the mocked DS never reports its connectionState
        ("dscConnectionState", CommunicationStatus.DISABLED),
        # the fixture mocks the B5DC proxy reporting NOT_ESTABLISHED
        ("b5dcServerConnectionState", CommunicationStatus.NOT_ESTABLISHED),
    ],
)
def test_connection_state_attr_values(
    dish_manager_resources_with_b5dc_monitoring, attr_name, expected
):
    """Each connection state attribute reads the published state with valid quality."""
    device_proxy, _ = dish_manager_resources_with_b5dc_monitoring
    attr = device_proxy.read_attribute(attr_name)

    assert attr.quality == tango.AttrQuality.ATTR_VALID
    assert attr.value == expected


@pytest.mark.unit
@pytest.mark.forked
@pytest.mark.parametrize(
    "event_type", [tango.EventType.CHANGE_EVENT, tango.EventType.ARCHIVE_EVENT]
)
def test_one_event_per_connection_state_change(
    dish_manager_resources, event_store_class, event_type
):
    """Each change of a connection state pushes one event; repeats push none."""
    device_proxy, dish_manager_cm = dish_manager_resources
    event_store = event_store_class()
    device_proxy.subscribe_event("wmsConnectionState", event_type, event_store)
    # the first event on subscription reports the current value
    initial = CommunicationStatus(event_store.get_queue_values(timeout=1)[0][1])
    first, second = (
        (CommunicationStatus.NOT_ESTABLISHED, CommunicationStatus.ESTABLISHED)
        if initial == CommunicationStatus.ESTABLISHED
        else (CommunicationStatus.ESTABLISHED, CommunicationStatus.NOT_ESTABLISHED)
    )

    for state in (first, first, second):
        dish_manager_cm._update_connection_state_attribute("WMS", state)

    values = [CommunicationStatus(value) for _, value in event_store.get_queue_values(timeout=1)]
    assert values == [first, second]


@pytest.mark.unit
@pytest.mark.forked
def test_connection_states_follow_new_component_manager_after_init(dish_manager_resources):
    """After Init, the old component manager is detached and the new one is published."""
    device_proxy, old_cm = dish_manager_resources

    device_proxy.Init()

    device = cast(DishManager, DishManager.instances.get(device_proxy.name()))
    new_cm = cast(DishManagerComponentManager, device.component_manager)
    assert new_cm is not old_cm
    assert old_cm._shared_bus is None
    assert new_cm._shared_bus is not None

    new_cm._update_connection_state_attribute("WMS", CommunicationStatus.NOT_ESTABLISHED)
    # a late update from the old component manager must not reach the device
    old_cm._update_connection_state_attribute("WMS", CommunicationStatus.ESTABLISHED)
    assert device_proxy.wmsConnectionState == CommunicationStatus.NOT_ESTABLISHED


def _tango_sub_component_managers(
    component_manager: DishManagerComponentManager,
) -> dict[str, TangoDeviceComponentManager]:
    return {
        key: sub_cm
        for key, sub_cm in component_manager.sub_component_managers.items()
        if isinstance(sub_cm, TangoDeviceComponentManager)
    }


@pytest.mark.unit
@pytest.mark.forked
def test_sub_component_managers_follow_new_bus_after_init(dish_manager_resources):
    """The device's bus reaches the sub-component managers, and is handed over on Init."""
    device_proxy, old_cm = dish_manager_resources
    old_sub_cms = _tango_sub_component_managers(old_cm)
    assert old_sub_cms
    for key, sub_cm in old_sub_cms.items():
        assert sub_cm._shared_bus is old_cm._shared_bus
        assert sub_cm.observer_prefix == f"._component_manager.{key.lower()}."

    device_proxy.Init()

    device = cast(DishManager, DishManager.instances.get(device_proxy.name()))
    new_cm = cast(DishManagerComponentManager, device.component_manager)
    for sub_cm in old_sub_cms.values():
        assert sub_cm._shared_bus is None
    new_sub_cms = _tango_sub_component_managers(new_cm)
    assert new_sub_cms.keys() == old_sub_cms.keys()
    for key, sub_cm in new_sub_cms.items():
        assert sub_cm is not old_sub_cms[key]
        assert sub_cm._shared_bus is new_cm._shared_bus
        assert sub_cm.observer_prefix == f"._component_manager.{key.lower()}."
