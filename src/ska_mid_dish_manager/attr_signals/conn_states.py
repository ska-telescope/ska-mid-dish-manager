"""Module that houses all the attributes and signals for connection states."""

from ska_control_model import CommunicationStatus
from ska_tango_base.future import SharingObserver, Signal, attribute_from_signal
from tango import AttrWriteType


class ConnectionStateSignalsMixin(SharingObserver):
    """Mixin that adds the attributes and signals for communication states."""

    spf_connection_state = Signal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED, stored=True
    )
    spfrx_connection_state = Signal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED, stored=True
    )
    ds_connection_state = Signal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED, stored=True
    )
    wms_connection_state = Signal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED, stored=True
    )
    b5dc_connection_state = Signal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED, stored=True
    )
    # connection of the DS manager to the dish structure controller
    dsc_connection_state = Signal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED, stored=True
    )
    # connection of the B5DC proxy to the B5DC server
    b5dc_server_connection_state = Signal[CommunicationStatus](
        initial_value=CommunicationStatus.DISABLED, stored=True
    )

    spfConnectionState = attribute_from_signal(  # noqa: N815
        spf_connection_state,
        dtype=CommunicationStatus,
        access=AttrWriteType.READ,
        doc="Displays connection status to SPF device",
    )
    spfrxConnectionState = attribute_from_signal(  # noqa: N815
        spfrx_connection_state,
        dtype=CommunicationStatus,
        access=AttrWriteType.READ,
        doc="Displays connection status to SPFRx device",
    )
    dsConnectionState = attribute_from_signal(  # noqa: N815
        ds_connection_state,
        dtype=CommunicationStatus,
        access=AttrWriteType.READ,
        doc="Displays connection status to DS device",
    )
    wmsConnectionState = attribute_from_signal(  # noqa: N815
        wms_connection_state,
        dtype=CommunicationStatus,
        access=AttrWriteType.READ,
        doc="Displays connection status to wms device",
    )
    b5dcConnectionState = attribute_from_signal(  # noqa: N815
        b5dc_connection_state,
        dtype=CommunicationStatus,
        access=AttrWriteType.READ,
        doc="Return the status of the connection to the B5DC proxy.",
    )
    dscConnectionState = attribute_from_signal(  # noqa: N815
        dsc_connection_state,
        dtype=CommunicationStatus,
        access=AttrWriteType.READ,
        doc="Return the status of the connection of the DSManager device to the dish controller.",
    )
    b5dcServerConnectionState = attribute_from_signal(  # noqa: N815
        b5dc_server_connection_state,
        dtype=CommunicationStatus,
        access=AttrWriteType.READ,
        doc="Return the status of the connection of the B5dc Proxy device to the B5dc server.",
    )
