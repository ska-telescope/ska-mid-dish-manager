"""Signals published by the DishManager component manager on the signal bus."""

import logging
from typing import Any, Optional

from ska_control_model import CommunicationStatus
from ska_tango_base.software_bus import AttrSignal, SharingObserver, Signal


class DMSignals(SharingObserver):
    """Mixin that publishes DishManager component manager values on the signal bus.

    The bus is shared with the component manager by DishManager
    (``ComponentManagerMixin.on_new_shared_bus``); the attributes declared with
    ``attribute_from_signal`` on the device read these signals.
    """

    logger: logging.Logger

    # Connection states published on the signal bus. Each starts as DISABLED when the
    # bus is shared with this component manager.
    spf_connection_state = AttrSignal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED
    )
    spfrx_connection_state = AttrSignal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED
    )
    ds_connection_state = AttrSignal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED
    )
    wms_connection_state = AttrSignal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED
    )
    b5dc_connection_state = AttrSignal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED
    )
    # connection of the DS manager to the dish structure controller
    dsc_connection_state = AttrSignal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED
    )
    # connection of the B5DC proxy to the B5DC server
    b5dc_server_connection_state = AttrSignal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED
    )

    def _emit_signal(self, signal: str, value: Any) -> None:
        """Emit a value for one of this component manager's signals.

        Does nothing while there is no bus: before DishManager shares its bus, after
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

    def _to_communication_status(self, value: Any) -> Optional[CommunicationStatus]:
        """Convert a connectionState reported by a subservient device to the enum.

        Subservient devices may report the raw integer. A value that is not a
        CommunicationStatus is logged and replaced by None, so that the attribute
        reads as invalid instead of the update failing.
        """
        if value is None:
            return None
        try:
            return CommunicationStatus(value)
        except (ValueError, TypeError):
            self.logger.warning("Ignoring invalid connectionState value: %r", value)
            return None

    def cleanup(self) -> None:
        """Detach from the signal bus.

        Called by ``ComponentManagerMixin.delete_device`` (on device deletion and
        ``Init``) before the bus thread is shut down. Late updates from subservient
        devices then do not queue up on a bus that will never process them.
        """
        self._shared_bus = None
