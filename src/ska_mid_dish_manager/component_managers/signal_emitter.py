"""Emit signals on the signal bus from a component manager."""

from typing import Any

from ska_tango_base.software_bus import SharingObserver, Signal


class SignalEmitter(SharingObserver):
    """Mixin for a component manager that emits values on the signal bus.

    The bus is shared with the component manager by its owner; until then, and
    after ``cleanup``, emitting does nothing.
    """

    def _emit_signal(self, signal: str, value: Any) -> None:
        """Emit a value for one of this component manager's signals.

        Does nothing while there is no bus: before the owner shares its bus, after
        ``cleanup``, or when this component manager is used without a device (unit
        tests). Setting the Signal descriptor would raise RuntimeError in that case.

        :param signal: name of a Signal declared on this class
        :param value: the value to emit
        :raises ValueError: if no Signal with that name is declared on this class
        """
        descriptor = getattr(type(self), signal, None)
        if not isinstance(descriptor, Signal):
            raise ValueError(f"{type(self).__name__} has no signal named {signal!r}")
        bus = self._shared_bus
        if bus is None:
            return
        bus.emit(f"{self.observer_prefix}{descriptor.relative_name}", value)

    def cleanup(self) -> None:
        """Detach from the signal bus.

        Called by ``ComponentManagerMixin.delete_device`` (on device deletion and
        ``Init``) before the bus thread is shut down. Late updates then do not queue
        up on a bus that will never process them.
        """
        self._shared_bus = None
