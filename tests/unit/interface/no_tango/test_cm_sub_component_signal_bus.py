"""Unit tests for sharing the signal bus with the sub-component managers."""

import threading
from collections import defaultdict
from typing import Any

import pytest
from ska_tango_base.software_bus import Signal
from ska_tango_base.software_bus.testing import bus_test_context

from ska_mid_dish_manager.component_managers.tango_device_cm import TangoDeviceComponentManager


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


def _tango_sub_component_managers(component_manager) -> dict[str, TangoDeviceComponentManager]:
    return {
        key: sub_cm
        for key, sub_cm in component_manager.sub_component_managers.items()
        if isinstance(sub_cm, TangoDeviceComponentManager)
    }


@pytest.fixture
def probe_signal(component_manager, monkeypatch):
    """Declare a temporary signal on the DS component manager's class."""
    ds_cm = component_manager.sub_component_managers["DS"]
    monkeypatch.setattr(type(ds_cm), "probe", Signal[int](name="probe"), raising=False)
    return ds_cm


@pytest.mark.unit
def test_sub_component_managers_have_no_bus_without_a_device(component_manager):
    """Without a device nothing shares a bus, so the sub-component managers have none."""
    sub_cms = _tango_sub_component_managers(component_manager)
    assert sub_cms
    for sub_cm in sub_cms.values():
        assert sub_cm._shared_bus is None


@pytest.mark.unit
def test_sub_component_managers_share_the_bus(component_manager):
    """Each tango sub-component manager gets the bus under a prefix from its key."""
    with bus_test_context(component_manager) as bus:
        bus.wait_for_thread()
        for key, sub_cm in _tango_sub_component_managers(component_manager).items():
            assert sub_cm._shared_bus is bus
            assert sub_cm.observer_prefix == (f"{component_manager.observer_prefix}{key.lower()}.")


@pytest.mark.unit
def test_sub_component_manager_emits_under_its_prefix(component_manager, probe_signal):
    """A signal emitted by a sub-component manager reaches the bus under its prefix."""
    recorder = SignalRecorder()
    with bus_test_context(recorder, component_manager) as bus:
        probe_signal._emit_signal("probe", 42)
        bus.wait_for_thread()

        assert recorder.values_for(f"{probe_signal.observer_prefix}probe") == [42]


@pytest.mark.unit
def test_sub_component_manager_emits_nothing_without_a_bus(component_manager, probe_signal):
    """Without a bus, emitting from a sub-component manager does nothing."""
    probe_signal._emit_signal("probe", 42)


@pytest.mark.unit
def test_cleanup_detaches_the_sub_component_managers(component_manager, probe_signal):
    """Cleanup detaches the sub-component managers too, so late emits are dropped."""
    recorder = SignalRecorder()
    with bus_test_context(recorder, component_manager) as bus:
        bus.wait_for_thread()

        component_manager.cleanup()
        probe_signal._emit_signal("probe", 42)
        bus.wait_for_thread()

        for sub_cm in _tango_sub_component_managers(component_manager).values():
            assert sub_cm._shared_bus is None
        assert recorder.values_for(f"{probe_signal.observer_prefix}probe") == []
