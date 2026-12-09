"""Contains pytest fixtures for tango unit tests setup."""

import json
from typing import cast
from unittest.mock import Mock, patch

import pytest
import tango
from ska_control_model import CommunicationStatus, TaskStatus
from ska_control_model.future import ControlMode
from tango import server
from tango.test_context import DeviceTestContext

from ska_mid_dish_manager.component_managers.ap_manager_cm import APComponentManager
from ska_mid_dish_manager.component_managers.dish_manager_cm import DishManagerComponentManager
from ska_mid_dish_manager.devices.DishManagerDS import DishManager
from ska_mid_dish_manager.models.dish_enums import (
    DSOperatingMode,
    DSPowerState,
    SPFOperatingMode,
    SPFRxOperatingMode,
)


@pytest.fixture
def dish_manager_resources():
    with (
        patch("ska_mid_dish_manager.component_managers.spfrx_cm.MonitorPing"),
        patch(
            "ska_mid_dish_manager.component_managers.tango_device_cm."
            "TangoDeviceComponentManager.start_communicating"
        ),
        patch("ska_mid_dish_manager.component_managers.dish_manager_cm.TangoDbAccessor"),
    ):
        tango_context = DeviceTestContext(DishManager)
        tango_context.start()
        device_proxy = tango_context.device
        assert device_proxy is not None
        device_proxy.controlMode = ControlMode.MONITOR_AND_CONTROL

        class_instance = cast(DishManager, DishManager.instances.get(device_proxy.name()))
        dish_manager_cm = cast(DishManagerComponentManager, class_instance.component_manager)
        ds_cm = dish_manager_cm.sub_component_managers["DS"]
        spf_cm = dish_manager_cm.sub_component_managers["SPF"]
        spfrx_cm = dish_manager_cm.sub_component_managers["SPFRX"]
        # trigger communication established on all sub components
        for com_man in [ds_cm, spf_cm, spfrx_cm]:
            com_man._update_communication_state(
                communication_state=CommunicationStatus.ESTABLISHED
            )

        # set up mocks for methods creating a device proxy to the sub component
        candidate_stub_methods = [
            "update_state_from_monitored_attributes",
            "write_attribute_value",
            "read_attribute_value",
            "execute_command",
        ]
        for method_name in candidate_stub_methods:
            if method_name == "execute_command":
                mock_method = Mock(return_value=(TaskStatus.IN_PROGRESS, "12345"))
            elif method_name == "read_attribute_value":
                mock_method = Mock(
                    return_value=(
                        json.dumps(
                            {
                                "uid": "12345",
                                "result": "some result message",
                                "status": TaskStatus.COMPLETED.name,
                            }
                        ),
                    )
                )
            else:
                mock_method = Mock()
            setattr(ds_cm, method_name, mock_method)
            setattr(spf_cm, method_name, mock_method)
            setattr(spfrx_cm, method_name, mock_method)

        # trigger transition to StandbyLP mode
        ds_cm._update_component_state(operatingmode=DSOperatingMode.STANDBY)
        ds_cm._update_component_state(powerstate=DSPowerState.LOW_POWER)
        spfrx_cm._update_component_state(operatingmode=SPFRxOperatingMode.STANDBY)
        spf_cm._update_component_state(operatingmode=SPFOperatingMode.STANDBY_LP)

        yield device_proxy, dish_manager_cm


@pytest.fixture
def dish_manager_resources_with_b5dc_monitoring():
    with (
        patch("ska_mid_dish_manager.component_managers.spfrx_cm.MonitorPing"),
        patch(
            "ska_mid_dish_manager.component_managers.tango_device_cm."
            "TangoDeviceComponentManager.start_communicating"
        ),
        patch("ska_mid_dish_manager.component_managers.dish_manager_cm.TangoDbAccessor"),
    ):

        class PatchedDM(DishManager):
            B5DCDeviceFqdn = server.device_property(
                dtype=tango.DevVarStringArray, default_value="a/b/c"
            )

        tango_context = DeviceTestContext(PatchedDM)

        tango_context.start()
        device_proxy = tango_context.device
        assert device_proxy is not None
        device_proxy.controlMode = ControlMode.MONITOR_AND_CONTROL

        class_instance = cast(DishManager, DishManager.instances.get(device_proxy.name()))
        dish_manager_cm = cast(DishManagerComponentManager, class_instance.component_manager)

        ds_cm = dish_manager_cm.sub_component_managers["DS"]
        spf_cm = dish_manager_cm.sub_component_managers["SPF"]
        spfrx_cm = dish_manager_cm.sub_component_managers["SPFRX"]
        b5dc_cm = dish_manager_cm.sub_component_managers["B5DC"]

        # Mock the underlying B5dc server connection state to init to NOT_ESTABLISHED
        setattr(
            b5dc_cm, "read_attribute_value", Mock(return_value=CommunicationStatus.NOT_ESTABLISHED)
        )

        # trigger communication established on all sub components
        for com_man in [ds_cm, spf_cm, spfrx_cm, b5dc_cm]:
            com_man._update_communication_state(
                communication_state=CommunicationStatus.ESTABLISHED
            )

        # set up mocks for methods creating a device proxy to the sub component
        candidate_stub_methods = [
            "update_state_from_monitored_attributes",
            "write_attribute_value",
            "read_attribute_value",
            "execute_command",
        ]
        for method_name in candidate_stub_methods:
            if method_name == "execute_command":
                mock_method = Mock(return_value=(TaskStatus.IN_PROGRESS, "some string"))
            else:
                mock_method = Mock()
            setattr(ds_cm, method_name, mock_method)
            setattr(spf_cm, method_name, mock_method)
            setattr(spfrx_cm, method_name, mock_method)
            setattr(b5dc_cm, method_name, mock_method)

        # trigger transition to StandbyLP mode
        ds_cm._update_component_state(operatingmode=DSOperatingMode.STANDBY)
        ds_cm._update_component_state(powerstate=DSPowerState.LOW_POWER)
        spfrx_cm._update_component_state(operatingmode=SPFRxOperatingMode.STANDBY)
        spf_cm._update_component_state(operatingmode=SPFOperatingMode.STANDBY_LP)

        yield device_proxy, dish_manager_cm


@pytest.fixture
def dish_manager_resources_with_ap_manager():
    with (
        patch("ska_mid_dish_manager.component_managers.spfrx_cm.MonitorPing"),
        patch(
            "ska_mid_dish_manager.component_managers.tango_device_cm."
            "TangoDeviceComponentManager.start_communicating"
        ),
        patch("ska_mid_dish_manager.component_managers.dish_manager_cm.TangoDbAccessor"),
    ):
        # Disable the DS Manager monitor and setup monitoring for an AP Manager instance
        class PatchedDishManager(DishManager):
            DSDeviceFqdn = ""
            APManagerDeviceFqdn = server.device_property(
                dtype=str,
                default_value="mid-dish/meerkat-ap-manager/SKA001",
            )

        tango_context = DeviceTestContext(PatchedDishManager)
        tango_context.start()

        device_proxy = tango_context.device
        assert device_proxy is not None
        device_proxy.controlMode = ControlMode.MONITOR_AND_CONTROL

        device_instance = cast(
            PatchedDishManager,
            PatchedDishManager.instances.get(device_proxy.name()),
        )
        dish_manager_cm = cast(
            DishManagerComponentManager,
            device_instance.component_manager,
        )

        ds_cm = dish_manager_cm.sub_component_managers["DS"]
        spf_cm = dish_manager_cm.sub_component_managers["SPF"]
        spfrx_cm = dish_manager_cm.sub_component_managers["SPFRX"]

        assert isinstance(ds_cm, APComponentManager)

        for component_manager in (ds_cm, spf_cm, spfrx_cm):
            component_manager.update_state_from_monitored_attributes = Mock()
            component_manager.write_attribute_value = Mock()
            component_manager.read_attribute_value = Mock()
            component_manager.execute_command = Mock(
                return_value=(TaskStatus.IN_PROGRESS, "Command called in progress")
            )

        for component_manager in (ds_cm, spf_cm, spfrx_cm):
            component_manager._update_communication_state(CommunicationStatus.ESTABLISHED)

        # Go to StandbyLP
        ds_cm._update_component_state(operatingmode=DSOperatingMode.STANDBY)
        ds_cm._update_component_state(powerstate=DSPowerState.LOW_POWER)
        spfrx_cm._update_component_state(operatingmode=SPFRxOperatingMode.STANDBY)
        spf_cm._update_component_state(operatingmode=SPFOperatingMode.STANDBY_LP)

        yield device_proxy, dish_manager_cm
