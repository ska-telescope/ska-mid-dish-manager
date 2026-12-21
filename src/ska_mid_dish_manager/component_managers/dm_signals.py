"""Signals published by the DishManager component manager on the signal bus."""

import logging
from typing import Any, Mapping, Optional

from ska_control_model import CommunicationStatus
from ska_tango_base.software_bus import AttrSignal, SharingObserver

from ska_mid_dish_manager.component_managers.signal_emitter import SignalEmitter


class DMSignals(SignalEmitter):
    """Mixin that publishes DishManager component manager values on the signal bus.

    The bus is shared with the component manager by DishManager
    (``ComponentManagerMixin.on_new_shared_bus``); the attributes declared with
    ``attribute_from_signal`` on the device read these signals.

    The bus is also shared with every sub-component manager that is a
    SharingObserver, under the prefix ``<this prefix><key in lower case>.``,
    e.g. ``._component_manager.ds.``.
    """

    logger: logging.Logger
    sub_component_managers: Mapping[str, Any]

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

    def on_new_shared_bus(self) -> None:
        """Share the new bus with the sub-component managers.

        The library only shares the bus with SharingObservers held directly as
        attributes; the sub-component managers are held in a dict, so they are
        shared here. The dict key gives each a stable prefix, so the DS and AP
        managers (both under "DS") publish under the same names.
        """
        super().on_new_shared_bus()
        for key, sub_cm in self.sub_component_managers.items():
            if isinstance(sub_cm, SharingObserver):
                sub_cm._path_from_root = f"{self.observer_prefix}{key.lower()}."
                sub_cm.shared_bus = self.shared_bus

    def cleanup(self) -> None:
        """Detach this component manager and its sub-component managers from the bus.

        Called by ``ComponentManagerMixin.delete_device`` (on device deletion and
        ``Init``) before the bus thread is shut down. Late updates from subservient
        devices then do not queue up on a bus that will never process them.
        """
        for sub_cm in self.sub_component_managers.values():
            if isinstance(sub_cm, SignalEmitter):
                sub_cm.cleanup()
        super().cleanup()
