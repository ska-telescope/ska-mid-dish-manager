"""Unit tests for the connection-state signals of the DishManager component manager."""

import threading
from collections import defaultdict
from typing import Any

import pytest
from ska_control_model import CommunicationStatus
from ska_tango_base.software_bus.testing import bus_test_context

from ska_mid_dish_manager.component_managers.dish_manager_cm import DishManagerComponentManager
from ska_mid_dish_manager.models.dish_enums import DishDevice

CONNECTION_STATE_SIGNALS = (
    "spf_connection_state",
    "spfrx_connection_state",
    "ds_connection_state",
    "wms_connection_state",
    "b5dc_connection_state",
    "dsc_connection_state",
    "b5dc_server_connection_state",
)


class SignalRecorder:
    """Bus observer that records every emission."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._emissions: dict[str, list[Any]] = defaultdict(list)

    def notify_emission(self, signal: str, value: Any) -> None:
        with self._lock:
            self._emissions[signal].append(value)

    def values_for(self, signal: str) -> list[Any]:
        with self._lock:
            return list(self._emissions[signal])


def _signal_name(component_manager: DishManagerComponentManager, signal: str) -> str:
    return f"{component_manager.observer_prefix}{signal}"


def _connection_state_keys() -> set[str]:
    """The component state keys these signals replaced, e.g. "spfconnectionstate"."""
    return {signal.replace("_", "") for signal in CONNECTION_STATE_SIGNALS}


@pytest.mark.unit
def test_connection_states_are_not_component_state(component_manager):
    """The connection states are published on the bus, not through component state."""
    # Check nothing in common with `isdisjoint`
    assert _connection_state_keys().isdisjoint(component_manager.component_state)


@pytest.mark.unit
def test_connection_state_updates_without_a_bus(component_manager):
    """Without a bus (no device), connection updates are dropped without error."""
    assert component_manager._shared_bus is None

    component_manager._update_connection_state_attribute("SPF", CommunicationStatus.ESTABLISHED)
    component_manager._sub_device_component_state_changed(
        DishDevice.DS, connectionstate=CommunicationStatus.ESTABLISHED
    )

    # the updates are dropped, not put back into component state
    assert _connection_state_keys().isdisjoint(component_manager.component_state)


@pytest.mark.unit
def test_unknown_signal_is_rejected(component_manager):
    """Emitting to a name that is not a declared Signal raises, even without a bus."""
    with pytest.raises(ValueError, match="no signal named 'xyz_connection_state'"):
        component_manager._update_connection_state_attribute(
            "XYZ", CommunicationStatus.ESTABLISHED
        )


@pytest.mark.unit
def test_connection_states_start_disabled(component_manager):
    """Each connection state is first emitted as DISABLED when the bus is shared."""
    recorder = SignalRecorder()
    with bus_test_context(recorder, component_manager) as bus:
        bus.wait_for_thread()
        for signal in CONNECTION_STATE_SIGNALS:
            emitted = recorder.values_for(_signal_name(component_manager, signal))
            assert emitted[0] == CommunicationStatus.DISABLED


@pytest.mark.unit
@pytest.mark.parametrize(
    ("device", "signal"),
    [
        ("SPF", "spf_connection_state"),
        ("SPFRX", "spfrx_connection_state"),
        ("DS", "ds_connection_state"),
        ("WMS", "wms_connection_state"),
        ("B5DC", "b5dc_connection_state"),
    ],
)
def test_sub_device_connection_state_is_emitted(component_manager, device, signal):
    """A change in a sub-device's communication state is emitted on its signal."""
    recorder = SignalRecorder()
    with bus_test_context(recorder, component_manager) as bus:
        component_manager._update_connection_state_attribute(
            device, CommunicationStatus.NOT_ESTABLISHED
        )
        bus.wait_for_thread()
        assert recorder.values_for(_signal_name(component_manager, signal))[-1] == (
            CommunicationStatus.NOT_ESTABLISHED
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("device", "signal"),
    [
        ("DS", "dsc_connection_state"),
        ("B5DC", "b5dc_server_connection_state"),
    ],
)
def test_reported_connection_state_is_emitted_as_enum(component_manager, device, signal):
    """The connectionState reported by DS and B5DC is emitted as a CommunicationStatus."""
    recorder = SignalRecorder()
    with bus_test_context(recorder, component_manager) as bus:
        sub_component_manager = component_manager.sub_component_managers[device]
        sub_component_manager._update_component_state(
            connectionstate=int(CommunicationStatus.ESTABLISHED)
        )
        bus.wait_for_thread()
        last = recorder.values_for(_signal_name(component_manager, signal))[-1]
        assert last == CommunicationStatus.ESTABLISHED
        assert isinstance(last, CommunicationStatus)


@pytest.mark.unit
def test_invalid_reported_connection_state_is_emitted_as_none(component_manager):
    """An unknown connectionState value is published as None (reads as invalid)."""
    recorder = SignalRecorder()
    with bus_test_context(recorder, component_manager) as bus:
        component_manager._sub_device_component_state_changed(
            DishDevice.DS, connectionstate="not a state"
        )
        bus.wait_for_thread()
        signal = _signal_name(component_manager, "dsc_connection_state")
        assert recorder.values_for(signal)[-1] is None


@pytest.mark.unit
def test_cleanup_detaches_from_the_bus(component_manager):
    """After cleanup, connection updates are no longer emitted."""
    recorder = SignalRecorder()
    with bus_test_context(recorder, component_manager) as bus:
        bus.wait_for_thread()
        signal = _signal_name(component_manager, "spf_connection_state")
        emitted = recorder.values_for(signal)

        component_manager.cleanup()
        component_manager._update_connection_state_attribute(
            "SPF", CommunicationStatus.NOT_ESTABLISHED
        )
        bus.wait_for_thread()

        assert component_manager._shared_bus is None
        assert recorder.values_for(signal) == emitted
