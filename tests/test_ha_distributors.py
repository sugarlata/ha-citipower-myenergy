"""Two distributors in Home Assistant: the setup choice, reauth, older entries, both at once.

The config-flow tests replace the login (as ``test_ha_config_flow.py`` does) and check which
distributor it was built for and what the entry stores. The end-to-end test runs two real
entries, one per distributor, against two local servers at the same time, each replaying its own
distributor's captures (``tests/fixtures`` and ``tests/fixtures/united_energy``).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.citipower_myenergy.auth import SignedIn
from custom_components.citipower_myenergy.const import (
    CONF_COMPANY,
    CONF_COOKIES,
    CONF_DISTRIBUTOR,
    CONF_NMI,
    CONF_SIGNED_IN_AT,
    DOMAIN,
)
from custom_components.citipower_myenergy.coordinator import MyEnergyCoordinator, MyEnergyData
from custom_components.citipower_myenergy.diagnostics import async_get_config_entry_diagnostics
from custom_components.citipower_myenergy.distributors import (
    CITIPOWER_POWERCOR,
    DISTRIBUTORS,
    UNITED_ENERGY,
)
from custom_components.citipower_myenergy.exceptions import MyEnergyInvalidAuth
from custom_components.citipower_myenergy.models import AccountInfo, NmiInfo
from custom_components.citipower_myenergy.portal import (
    AuraContext,
    parse_mfa_page,
    token_cookie_name,
)
from custom_components.citipower_myenergy.statistics import statistic_id_for

FIXTURES = Path(__file__).parent / "fixtures"
FIXTURE_DIRS = {CITIPOWER_POWERCOR: FIXTURES, UNITED_ENERGY: FIXTURES / "united_energy"}
PACKAGE = "custom_components.citipower_myenergy"
EMAIL = "someone@example.invalid"
PASSWORD = "correct-horse-battery-staple"
NMI = NmiInfo(
    assign_id="a1B000000000001",
    nmi_id="a1C000000000001",
    nmi="61020000001",
    description="Home",
    address="1 EXAMPLE STREET MELBOURNE VIC 3000",
    active=True,
)
SIGNED_IN = SignedIn(
    cookies={"sid": "session-value"},
    context=AuraContext(context={"fwuid": "x"}, token="t"),
)


def _text(name: str) -> str:
    return (FIXTURES / name).read_text()


# --- config flow -----------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_real_session(request: pytest.FixtureRequest):
    """Flow tests mock the login, so nothing may open (and leak) a real HTTP session."""
    if "two_portals" in request.fixturenames:
        yield  # the end-to-end test opens real sessions on purpose
        return
    with patch(
        f"{PACKAGE}.config_flow.async_create_session",
        new=AsyncMock(return_value=MagicMock(close=AsyncMock())),
    ):
        yield


class Flow:
    """The mocked login and API, with what the flow built them with."""

    def __init__(self, submit_error: Exception | None = None) -> None:
        self.login = MagicMock()
        self.login.mfa_page = parse_mfa_page(_text("mfa_enabler.html"))
        self.login.method = "sms"
        self.login.async_submit_credentials = AsyncMock(
            side_effect=submit_error, return_value=self.login.mfa_page
        )
        self.login.async_send_code = AsyncMock()
        self.login.async_verify_code = AsyncMock(return_value=SIGNED_IN)
        self.login.session.close = AsyncMock()
        self.api = MagicMock()
        self.api.async_list_nmis = AsyncMock(return_value=[NMI])
        self.api.async_account_info = AsyncMock(
            return_value=AccountInfo(
                company="", start=date(2025, 6, 18), end=date(2026, 10, 31), has_access=True
            )
        )
        self.login_class = MagicMock(side_effect=self._build_login)
        self.client_class = MagicMock()

    def _build_login(self, session, distributor):
        # The real MyEnergyLogin exposes the distributor it was built for; so does the mock.
        self.login.distributor = distributor
        return self.login

    def patches(self):
        return (
            patch(f"{PACKAGE}.config_flow.MyEnergyLogin", new=self.login_class),
            patch(f"{PACKAGE}.config_flow.MyEnergyApi", return_value=self.api),
            patch(f"{PACKAGE}.config_flow.MyEnergyAuraClient", new=self.client_class),
            patch(f"{PACKAGE}.async_setup_entry", return_value=True),
        )

    @property
    def distributors_used(self) -> list:
        return [call.args[1] for call in self.login_class.call_args_list]


async def _verify(hass: HomeAssistant, flow_id: str):
    result = await hass.config_entries.flow.async_configure(flow_id, {"mfa_method": "sms"})
    assert result["step_id"] == "code"
    return await hass.config_entries.flow.async_configure(
        flow_id, {"code": "123456", "resend": False}
    )


def _field(result, name: str):
    return next((key for key in result["data_schema"].schema if key == name), None)


async def test_the_first_step_offers_both_distributors_defaulting_to_powercor(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["step_id"] == "user"
    field = _field(result, CONF_DISTRIBUTOR)
    assert field is not None
    assert field.default() == CITIPOWER_POWERCOR
    selector = result["data_schema"].schema[field]
    assert selector.config["options"] == [CITIPOWER_POWERCOR, UNITED_ENERGY]
    assert selector.config["translation_key"] == CONF_DISTRIBUTOR


async def test_united_energy_setup_signs_in_there_and_stores_the_choice(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    flow = Flow()
    p1, p2, p3, p4 = flow.patches()
    with p1, p2, p3, p4:
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_DISTRIBUTOR: UNITED_ENERGY, CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD},
        )
        result = await _verify(hass, result["flow_id"])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DISTRIBUTOR] == UNITED_ENERGY
    assert flow.distributors_used == [DISTRIBUTORS[UNITED_ENERGY]]
    # The client that lists the NMIs talks to the same portal the login signed in to.
    assert flow.client_class.call_args.args[1] is DISTRIBUTORS[UNITED_ENERGY]
    flow.login.async_submit_credentials.assert_awaited_once_with(EMAIL, PASSWORD)
    assert PASSWORD not in repr(result["data"])


async def test_without_a_choice_the_entry_is_powercor_and_says_so(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    flow = Flow()
    p1, p2, p3, p4 = flow.patches()
    with p1, p2, p3, p4:
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
        )
        result = await _verify(hass, result["flow_id"])

    assert result["data"][CONF_DISTRIBUTOR] == CITIPOWER_POWERCOR
    assert flow.distributors_used == [DISTRIBUTORS[CITIPOWER_POWERCOR]]


async def test_a_refused_password_keeps_the_distributor_and_email_chosen(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    """Otherwise a United Energy user's retry would quietly go to the default portal."""
    flow = Flow(submit_error=MyEnergyInvalidAuth("no"))
    p1, p2, p3, p4 = flow.patches()
    with p1, p2, p3, p4:
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_DISTRIBUTOR: UNITED_ENERGY, CONF_EMAIL: EMAIL, CONF_PASSWORD: "wrong"},
        )

    assert result["errors"] == {"base": "invalid_auth"}
    suggested = {
        str(key): (key.description or {}).get("suggested_value")
        for key in result["data_schema"].schema
    }
    assert suggested == {CONF_DISTRIBUTOR: UNITED_ENERGY, CONF_EMAIL: EMAIL, CONF_PASSWORD: None}


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (UNITED_ENERGY, UNITED_ENERGY),
        (CITIPOWER_POWERCOR, CITIPOWER_POWERCOR),
        # An entry from before the choice existed is CitiPower/Powercor.
        (None, CITIPOWER_POWERCOR),
    ],
)
async def test_reauth_uses_the_entrys_distributor_without_asking(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration, stored, expected
) -> None:
    data = {CONF_NMI: NMI.nmi, CONF_COOKIES: {"sid": "old"}, CONF_SIGNED_IN_AT: "x"}
    if stored is not None:
        data[CONF_DISTRIBUTOR] = stored
    entry = MockConfigEntry(domain=DOMAIN, unique_id=NMI.nmi, data=data)
    entry.add_to_hass(hass)
    flow = Flow()
    p1, p2, p3, p4 = flow.patches()
    with p1, p2, p3, p4:
        result = await entry.start_reauth_flow(hass)
        assert result["step_id"] == "reauth_confirm"
        assert _field(result, CONF_DISTRIBUTOR) is None
        assert {str(key) for key in result["data_schema"].schema} == {CONF_EMAIL, CONF_PASSWORD}
        portal = DISTRIBUTORS[expected]
        placeholders = result["description_placeholders"]
        assert (placeholders["distributor"], placeholders["host"]) == (portal.name, portal.host)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
        )
        result = await _verify(hass, result["flow_id"])

    assert result["reason"] == "reauth_successful"
    assert flow.distributors_used == [portal]
    # Signing in again records the distributor, so an older entry now names it.
    assert entry.data[CONF_DISTRIBUTOR] == expected
    assert entry.data[CONF_COOKIES] == SIGNED_IN.cookies


async def test_a_refused_password_on_reauth_stays_on_the_reauth_form(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=NMI.nmi,
        data={CONF_NMI: NMI.nmi, CONF_COOKIES: {}, CONF_DISTRIBUTOR: UNITED_ENERGY},
    )
    entry.add_to_hass(hass)
    flow = Flow(submit_error=MyEnergyInvalidAuth("no"))
    p1, p2, p3, p4 = flow.patches()
    with p1, p2, p3, p4:
        result = await entry.start_reauth_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: "wrong"}
        )

    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "invalid_auth"}
    assert result["description_placeholders"]["host"] == "myenergy.ue.com.au"
    assert flow.distributors_used == [DISTRIBUTORS[UNITED_ENERGY]]


async def test_reauth_for_an_unknown_distributor_aborts_without_signing_in(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=NMI.nmi,
        data={CONF_NMI: NMI.nmi, CONF_COOKIES: {}, CONF_DISTRIBUTOR: "from_the_future"},
    )
    entry.add_to_hass(hass)
    flow = Flow()
    p1, p2, p3, p4 = flow.patches()
    with p1, p2, p3, p4:
        result = await entry.start_reauth_flow(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "unknown_distributor"
    flow.login_class.assert_not_called()


# --- setup -----------------------------------------------------------------------------------


@pytest.fixture
def mocked_portal() -> Iterator[MagicMock]:
    """Set entries up without a portal; yield the client class to read its arguments."""
    account = AccountInfo(
        company="", start=date(2026, 10, 1), end=date(2026, 10, 21), has_access=True
    )
    with (
        patch(f"{PACKAGE}.MyEnergyApi"),
        patch(f"{PACKAGE}.MyEnergyAuraClient") as client_class,
        patch(f"{PACKAGE}.async_create_session", new=AsyncMock(return_value=AsyncMock())),
        patch(f"{PACKAGE}.get_session_store") as store,
        patch.object(
            MyEnergyCoordinator,
            "_async_update_data",
            AsyncMock(return_value=MyEnergyData(account=account)),
        ),
        patch.object(MyEnergyCoordinator, "async_start_keepalive"),
    ):
        store.return_value.async_load = AsyncMock()
        store.return_value.cookies.return_value = None
        store.return_value.context.return_value = None
        yield client_class


def _entry(hass: HomeAssistant, nmi: str, distributor: str | None, **extra) -> MockConfigEntry:
    data = {CONF_NMI: nmi, CONF_COOKIES: {"sid": f"{nmi}-session"}, **extra}
    if distributor is not None:
        data[CONF_DISTRIBUTOR] = distributor
    entry = MockConfigEntry(domain=DOMAIN, unique_id=nmi, data=data)
    entry.add_to_hass(hass)
    return entry


@pytest.mark.parametrize(
    ("stored", "expected"),
    [(UNITED_ENERGY, UNITED_ENERGY), (CITIPOWER_POWERCOR, CITIPOWER_POWERCOR), (None, None)],
)
async def test_setup_gives_the_client_the_entrys_distributor_and_the_device_its_portal(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    custom_integration,
    mocked_portal: MagicMock,
    stored,
    expected,
) -> None:
    portal = DISTRIBUTORS[expected or CITIPOWER_POWERCOR]
    entry = _entry(hass, "61020000001", stored)

    assert await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED
    assert mocked_portal.call_args.args[1] is portal
    # An older entry is not rewritten at setup: it works as it is, and a downgrade still reads it.
    assert entry.data.get(CONF_DISTRIBUTOR) == expected

    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, "61020000001")})
    assert device.configuration_url == portal.usage_page
    assert device.manufacturer == portal.name  # no company stored yet: the distributor's name


async def test_a_stored_company_names_the_manufacturer(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration, mocked_portal: MagicMock
) -> None:
    entry = _entry(hass, "61020000001", UNITED_ENERGY, **{CONF_COMPANY: "United Energy Pty"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, "61020000001")})
    assert device.manufacturer == "United Energy Pty"


async def test_an_entry_for_an_unknown_distributor_does_not_set_up(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration, mocked_portal: MagicMock
) -> None:
    entry = _entry(hass, "61020000001", "from_the_future")

    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "Unknown distributor" in (entry.reason or "")
    mocked_portal.assert_not_called()  # nothing was sent to any portal


@pytest.mark.parametrize(
    ("stored", "expected"),
    [(UNITED_ENERGY, UNITED_ENERGY), (None, CITIPOWER_POWERCOR)],
)
async def test_diagnostics_name_the_distributor_in_use(
    hass: HomeAssistant, stored, expected
) -> None:
    data = {CONF_NMI: "61020000001", CONF_COOKIES: {"sid": "secret"}}
    if stored is not None:
        data[CONF_DISTRIBUTOR] = stored
    entry = MockConfigEntry(domain=DOMAIN, unique_id="61020000001", data=data)
    coordinator = MagicMock(data=None, session_dead=False)
    coordinator.api.client.cookies = {"sid": "secret"}
    entry.runtime_data = coordinator

    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["distributor"] == expected
    assert "secret" not in json.dumps(result, default=str)


# --- both distributors at once, end to end ---------------------------------------------------


class Portal:
    """One distributor's portal on a local server: the usage page and the Aura endpoint."""

    def __init__(self, key: str) -> None:
        self.fixtures = FIXTURE_DIRS[key]
        self.page = self._text("community_page.html")
        self.token_cookie = token_cookie_name(self.page)
        assert self.token_cookie
        self.origin = ""
        # (path, Origin header, session cookie, Apex method, params) for every request.
        self.seen: list[tuple[str, str | None, str | None, str | None, Any]] = []

    async def usage(self, request: web.Request) -> web.Response:
        self.seen.append((request.path, None, request.cookies.get("sid"), None, None))
        response = web.Response(text=self.page, content_type="text/html")
        response.set_cookie(self.token_cookie, "token")
        return response

    async def aura(self, request: web.Request) -> web.Response:
        form = await request.post()
        params = json.loads(form["message"])["actions"][0]["params"]
        method = params["method"]
        self.seen.append(
            (
                request.path,
                request.headers.get("Origin"),
                request.cookies.get("sid"),
                method,
                params["params"],
            )
        )
        if method == "retrieveAccountHolderInfo":
            body = self._text("account_info.json")
        else:
            assert method == "getMeterData"
            body = self._text("meter_data.json")
        return web.Response(text=body, content_type="application/json")

    def _text(self, name: str) -> str:
        return (self.fixtures / name).read_text()

    @property
    def companies_sent(self) -> set[str]:
        return {p["company"] for _, _, _, m, p in self.seen if m == "getMeterData"}


@pytest.fixture
async def two_portals(socket_enabled, monkeypatch: pytest.MonkeyPatch):
    """Run one local server per distributor and point that distributor at it."""
    portals = {key: Portal(key) for key in (CITIPOWER_POWERCOR, UNITED_ENERGY)}
    servers = []
    for key, portal in portals.items():
        app = web.Application()
        app.router.add_get("/s/energy-usage", portal.usage)
        app.router.add_post("/s/sfsites/aura", portal.aura)
        server = TestServer(app)
        await server.start_server()
        servers.append(server)
        portal.origin = str(server.make_url("")).rstrip("/")
        monkeypatch.setitem(DISTRIBUTORS, key, replace(DISTRIBUTORS[key], base_url=portal.origin))
    yield portals
    for server in servers:
        await server.close()


async def _hours_stored(hass: HomeAssistant, nmi: str) -> int:
    await async_wait_recording_done(hass)
    statistic_id = statistic_id_for(nmi, "E1")
    rows = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {statistic_id},
        "hour",
        None,
        {"sum"},
    )
    return len(rows.get(statistic_id, []))


async def test_entries_for_both_distributors_run_side_by_side(
    recorder_mock: Recorder, hass: HomeAssistant, custom_integration, two_portals
) -> None:
    """An older Powercor entry and a United Energy entry, loaded and polled together.

    Each entry's requests reach only its own portal, from its own origin, with its own session
    cookie and its own company; neither entry's setup changed what the other uses. The NMIs are
    the ones each capture's meter data is for.
    """
    powercor_entry = _entry(hass, "61020000001", None)  # older entry: no distributor stored
    ue_entry = _entry(hass, "64070000011", UNITED_ENERGY)

    def session_factory():
        # The default cookie jar ignores cookies for an IP address such as the local servers'.
        async def create(hass):
            return aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))

        return create

    with (
        patch(f"{PACKAGE}.async_create_session", new=session_factory()),
        patch.object(MyEnergyCoordinator, "async_start_keepalive"),
    ):
        # Setting up the integration sets up every entry it has, both at once.
        assert await hass.config_entries.async_setup(powercor_entry.entry_id)
        await hass.async_block_till_done()

        assert powercor_entry.state is ConfigEntryState.LOADED
        assert ue_entry.state is ConfigEntryState.LOADED

        for key, entry, nmi in (
            (CITIPOWER_POWERCOR, powercor_entry, "61020000001"),
            (UNITED_ENERGY, ue_entry, "64070000011"),
        ):
            portal = two_portals[key]
            assert portal.seen, key
            aura_calls = [s for s in portal.seen if s[0] == "/s/sfsites/aura"]
            assert {origin for _, origin, _, _, _ in aura_calls} == {portal.origin}
            assert {cookie for _, _, cookie, _, _ in portal.seen} == {f"{nmi}-session"}
            assert {p["nmi"] for _, _, _, _, p in aura_calls} == {nmi}
            assert entry.runtime_data.api.client.distributor is DISTRIBUTORS[key]
            assert await _hours_stored(hass, nmi) > 0

        # Each company comes from that portal's own account-holder reply.
        assert two_portals[CITIPOWER_POWERCOR].companies_sent == {"Citipower"}
        assert two_portals[UNITED_ENERGY].companies_sent == {"United Energy"}

        assert await hass.config_entries.async_unload(powercor_entry.entry_id)
        assert await hass.config_entries.async_unload(ue_entry.entry_id)
