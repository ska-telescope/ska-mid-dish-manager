import json
import logging
import threading
from collections.abc import Generator
from unittest.mock import MagicMock, patch

import pytest
from ska_control_model import CommunicationStatus, TaskStatus
from ska_tango_base.type_hints import BusProtocol

from ska_mid_dish_manager.component_managers.dish_manager_cm import DishManagerComponentManager
from tests.utils import ComponentStateStore, MethodCallsStore

LOGGER = logging.getLogger(__name__)


@pytest.fixture()
def task_abort_event() -> threading.Event:
    """Return an unset event used to request task abortion."""
    return threading.Event()


@pytest.fixture()
def callbacks() -> dict[str, MagicMock | ComponentStateStore | MethodCallsStore]:
    """Return a dictionary of callbacks."""
    return {
        "build_state_cb": MagicMock(),
        "quality_state_cb": MagicMock(),
        "comm_state_cb": MagicMock(),
        "comp_state_cb": ComponentStateStore(),
        "task_cb": MagicMock(),
        "progress_cb": MethodCallsStore(),
    }


def execute_command_side_effect(command_name, command_arg=None, truncate_arg_in_logs=False):
    # fast commands
    if command_name in ["SetKValue", "TrackLoadTable", "ReleaseAuth"]:
        return (TaskStatus.COMPLETED, f"{command_name} successfully executed")

    # LRC commands
    return (TaskStatus.IN_PROGRESS, "command_id_123")


@pytest.fixture()
def component_manager(
    callbacks: dict[str, MagicMock], shared_bus: BusProtocol
) -> Generator[DishManagerComponentManager]:
    """Fixture that returns the component manager under test.

    :param callbacks: a dictionary of mocks passed as callbacks
    :param shared_bus: the signal bus shared with the component manager

    :return: the component manager under test
    """
    with (
        patch.multiple(
            "ska_mid_dish_manager.component_managers.tango_device_cm.TangoDeviceComponentManager",
            write_attribute_value=MagicMock(),
            update_state_from_monitored_attributes=MagicMock(),
            execute_command=MagicMock(side_effect=execute_command_side_effect),
            read_attribute_value=MagicMock(
                return_value=(
                    json.dumps(
                        {
                            "uid": "command_id_123",
                            "result": "some result message",
                            "status": TaskStatus.COMPLETED.name,
                        }
                    ),
                )
            ),
        ),
        patch("ska_mid_dish_manager.component_managers.tango_device_cm.DeviceProxyManager"),
        patch("ska_mid_dish_manager.component_managers.spfrx_cm.MonitorPing"),
        patch.multiple(
            "ska_mid_dish_manager.utils.schedulers.WatchdogTimer",
            disable=MagicMock(),
        ),
        patch("ska_mid_dish_manager.component_managers.dish_manager_cm.TangoDbAccessor"),
        patch.multiple(
            "ska_mid_dish_manager.component_managers.dish_manager_cm.DishManagerComponentManager",
            _update_dish_health_state_and_info=MagicMock(),
        ),
    ):
        dish_manager_cm = DishManagerComponentManager(
            LOGGER,
            shared_bus,
            callbacks["build_state_cb"],
            callbacks["quality_state_cb"],
            "device-1",
            "sub-device-1",
            "",  # Disable AP Manager monitoring while DS Manager is enabled
            "sub-device-2",
            "sub-device-3",
            "sub-device-4",
            action_timeout_s=5,
            communication_state_callback=callbacks["comm_state_cb"],
            component_state_callback=callbacks["comp_state_cb"],
        )
        dish_manager_cm.start_communicating()
        # since the devices are mocks, no change events
        # will be emitted to transition the state to ESTABLISHED
        for sub_component_manager in dish_manager_cm.sub_component_managers.values():
            sub_component_manager._update_communication_state(CommunicationStatus.ESTABLISHED)

        yield dish_manager_cm

        # cleanup resources
        dish_manager_cm.stop_communicating()
