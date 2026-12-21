"""Contains pytest fixtures for other tests setup."""

import logging
import threading
import time
from collections.abc import Generator

import pytest
from ska_tango_base.software_bus.testing import bus_test_context
from ska_tango_base.type_hints import BusProtocol

from ska_mid_dish_manager.attr_signals.conn_states import ConnectionStateSignalsMixin
from ska_mid_dish_manager.models.constants import (
    DEFAULT_B5DC_PROXY_TRL,
    DEFAULT_DISH_MANAGER_TRL,
    DEFAULT_DS_MANAGER_TRL,
    DEFAULT_MK_WMS_TRL,
    DEFAULT_SPFC_TRL,
    DEFAULT_SPFRX_TRL,
)
from tests.utils import ComponentStateStore, EventStore

LOGGER = logging.getLogger(__name__)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Log remaining threads at the end."""
    time.sleep(1)
    threads = threading.enumerate()
    for t in threads:
        LOGGER.info(
            "  - %s (Alive: %s, ident=%s, daemon=%s)", t.name, t.is_alive(), t.ident, t.daemon
        )
        if t is threading.main_thread():
            continue

    assert len(threads) == 1, "Unexpected threads remaining after tests"


def pytest_addoption(parser):
    """Add additional options."""
    parser.addoption(
        "--event-storage-files-path",
        action="store",
        default=None,
        help="File path to store event tracking files to",
    )
    parser.addoption(
        "--pointing-files-path",
        action="store",
        default=None,
        help="File path to store pointing files to when tests have the required fixture",
    )
    parser.addoption(
        "--ds-fqdn",
        action="store",
        default=DEFAULT_DS_MANAGER_TRL,
        help="FQDN of the DS/AP Manager Tango device",
    )


@pytest.fixture
def shared_bus() -> Generator[BusProtocol]:
    """Return a running signal bus set up like DishManager's.

    The connection state signals are marked as stored and hold their initial values.
    """
    with bus_test_context(ConnectionStateSignalsMixin()) as bus:
        yield bus


@pytest.fixture
def event_store():
    """Fixture for storing events."""
    return EventStore()


@pytest.fixture
def event_store_class() -> type[EventStore]:
    """Fixture for storing events."""
    return EventStore


@pytest.fixture
def component_state_store():
    """Fixture for storing component state changes over time."""
    return ComponentStateStore()


@pytest.fixture(scope="session")
def dish_manager_device_fqdn():
    return DEFAULT_DISH_MANAGER_TRL


@pytest.fixture(scope="session")
def ds_device_fqdn(request):
    """Allow for the substitution of the AP Manager, else default to DS Manager FQDN."""
    return request.config.getoption("--ds-fqdn")


@pytest.fixture(scope="session")
def spf_device_fqdn():
    return DEFAULT_SPFC_TRL


@pytest.fixture(scope="session")
def spfrx_device_fqdn():
    return DEFAULT_SPFRX_TRL


@pytest.fixture(scope="session")
def b5dc_device_fqdn():
    return DEFAULT_B5DC_PROXY_TRL


@pytest.fixture(scope="session")
def wms_device_fqdn():
    return DEFAULT_MK_WMS_TRL
