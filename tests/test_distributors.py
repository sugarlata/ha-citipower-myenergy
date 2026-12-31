"""The distributor table: derived URLs, lookups and the default for older entries. Pure."""

from __future__ import annotations

import pytest

from custom_components.citipower_myenergy.const import CONF_DISTRIBUTOR
from custom_components.citipower_myenergy.distributors import (
    CITIPOWER_POWERCOR,
    DEFAULT_DISTRIBUTOR,
    DISTRIBUTORS,
    UNITED_ENERGY,
    Distributor,
    UnknownDistributor,
    distributor_for,
    get_distributor,
)
from custom_components.citipower_myenergy.exceptions import MyEnergyError


def test_both_distributors_are_known_with_their_own_host_and_suffix() -> None:
    powercor, ue = DISTRIBUTORS[CITIPOWER_POWERCOR], DISTRIBUTORS[UNITED_ENERGY]
    assert (powercor.base_url, powercor.username_suffix) == (
        "https://myenergy.powercor.com.au",
        ".VPN",
    )
    assert (ue.base_url, ue.username_suffix) == ("https://myenergy.ue.com.au", ".UE")
    # Keys are what entries store; they must match the table's own keys.
    assert all(key == distributor.key for key, distributor in DISTRIBUTORS.items())


@pytest.mark.parametrize(
    ("key", "host"),
    [(CITIPOWER_POWERCOR, "myenergy.powercor.com.au"), (UNITED_ENERGY, "myenergy.ue.com.au")],
)
def test_every_url_is_derived_from_the_distributors_host(key: str, host: str) -> None:
    portal = DISTRIBUTORS[key]
    base = f"https://{host}"
    assert portal.host == host
    assert portal.aura_endpoint == f"{base}/s/sfsites/aura"
    assert portal.login_page == f"{base}/s/login/"
    assert portal.home_page == f"{base}/s/"
    assert portal.usage_page == f"{base}/s/energy-usage"
    assert portal.remoting_endpoint == f"{base}/apexremote"
    assert portal.session_time_url == (
        f"{base}/_nc_external/system/security/session/SessionTimeServlet"
    )


def test_the_host_of_a_local_test_server_keeps_its_port() -> None:
    local = Distributor(key="x", name="X", base_url="http://127.0.0.1:8123/", username_suffix=".X")
    assert local.host == "127.0.0.1:8123"


def test_distributors_are_immutable() -> None:
    with pytest.raises(AttributeError):
        DISTRIBUTORS[UNITED_ENERGY].base_url = "https://elsewhere.invalid"  # type: ignore[misc]


def test_an_entry_without_a_distributor_is_citipower_powercor() -> None:
    """Entries made before United Energy support store none, and must keep working unchanged."""
    assert DEFAULT_DISTRIBUTOR == CITIPOWER_POWERCOR
    assert get_distributor(None) is DISTRIBUTORS[CITIPOWER_POWERCOR]
    assert distributor_for({"nmi": "61020000001"}) is DISTRIBUTORS[CITIPOWER_POWERCOR]


@pytest.mark.parametrize("key", [CITIPOWER_POWERCOR, UNITED_ENERGY])
def test_an_entry_gets_the_distributor_it_names(key: str) -> None:
    assert distributor_for({CONF_DISTRIBUTOR: key}) is DISTRIBUTORS[key]


@pytest.mark.parametrize("key", ["jemena", "", "United Energy"])
def test_an_unknown_distributor_is_refused_not_defaulted(key: str) -> None:
    """A wrong guess would send the entry's cookies to another company's portal."""
    with pytest.raises(UnknownDistributor, match="Unknown distributor"):
        distributor_for({CONF_DISTRIBUTOR: key})
    assert issubclass(UnknownDistributor, MyEnergyError)
