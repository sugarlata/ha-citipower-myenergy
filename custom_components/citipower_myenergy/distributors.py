"""The electricity distributors whose myEnergy portals this integration can read.

CitiPower/Powercor and United Energy run the same Salesforce Experience Cloud site on separate
hosts, and the login form tells them apart by a suffix on the email address. Everything
distributor-specific is here, and a ``Distributor`` is passed explicitly to the login, Aura
client and API code. Nothing is switched through module globals: entries for both
distributors can be loaded at the same time.

Pure: no Home Assistant or aiohttp imports.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .const import CONF_DISTRIBUTOR
from .exceptions import MyEnergyError

CITIPOWER_POWERCOR = "citipower_powercor"
UNITED_ENERGY = "united_energy"

# Entries created before United Energy was supported store no distributor; they are all
# CitiPower/Powercor.
DEFAULT_DISTRIBUTOR = CITIPOWER_POWERCOR

COMMUNITY_PATH = "/s"


@dataclass(frozen=True, slots=True)
class Distributor:
    """One distributor's portal: where it lives and how its usernames are spelt."""

    key: str
    name: str
    base_url: str
    # The login form appends the network's brand to the email address before posting it.
    username_suffix: str

    @property
    def host(self) -> str:
        """Return the portal's host name, for messages to the user."""
        return self.base_url.split("://", 1)[-1].rstrip("/")

    @property
    def aura_endpoint(self) -> str:
        """Return the Aura endpoint every Apex call is posted to."""
        return f"{self.base_url}{COMMUNITY_PATH}/sfsites/aura"

    @property
    def login_page(self) -> str:
        """Return the login page, which carries the login app's Aura context."""
        return f"{self.base_url}{COMMUNITY_PATH}/login/"

    @property
    def home_page(self) -> str:
        """Return the community home page a finished sign-in lands on."""
        return f"{self.base_url}{COMMUNITY_PATH}/"

    @property
    def usage_page(self) -> str:
        """Return the energy usage page, the page the data calls are made from."""
        return f"{self.base_url}{COMMUNITY_PATH}/energy-usage"

    @property
    def remoting_endpoint(self) -> str:
        """Return the Visualforce remoting endpoint the MFA page calls."""
        return f"{self.base_url}/apexremote"

    @property
    def session_time_url(self) -> str:
        """Return the servlet that reports the session's remaining time."""
        return f"{self.base_url}/_nc_external/system/security/session/SessionTimeServlet"

    def portal_username(self, email: str) -> str:
        """Return the username the portal expects for an email address."""
        email = email.strip()
        if email.lower().endswith(self.username_suffix.lower()):
            return email
        return f"{email}{self.username_suffix}"


DISTRIBUTORS: dict[str, Distributor] = {
    CITIPOWER_POWERCOR: Distributor(
        key=CITIPOWER_POWERCOR,
        name="CitiPower / Powercor",
        base_url="https://myenergy.powercor.com.au",
        # Victoria Power Networks, the company behind CitiPower and Powercor.
        username_suffix=".VPN",
    ),
    UNITED_ENERGY: Distributor(
        key=UNITED_ENERGY,
        name="United Energy",
        base_url="https://myenergy.ue.com.au",
        username_suffix=".UE",
    ),
}


class UnknownDistributor(MyEnergyError):
    """An entry names a distributor this version does not know."""


def get_distributor(key: str | None) -> Distributor:
    """Return a distributor by key; no key means CitiPower/Powercor (older entries)."""
    if key is None:
        return DISTRIBUTORS[DEFAULT_DISTRIBUTOR]
    try:
        return DISTRIBUTORS[key]
    except KeyError:
        # Never fall back silently: that would sign in to, and send cookies to, the wrong portal.
        raise UnknownDistributor(f"Unknown distributor {key!r}") from None


def distributor_for(data: Mapping[str, Any]) -> Distributor:
    """Return the distributor a config entry's data names."""
    return get_distributor(data.get(CONF_DISTRIBUTOR))
