"""The parsers against the United Energy captures in ``tests/fixtures/united_energy``.

The same checks ``test_portal.py`` and ``test_nem12.py`` make of the CitiPower/Powercor captures,
with United Energy's values. These files come from a real United Energy sign-in and download,
scrubbed from a HAR and then anonymised further by hand: placeholder record ids, dates and NMIs,
and meter readings scaled by an unrecorded factor (so totals here are not anyone's real use). See
docs/TESTING.md.

Where United Energy differs from CitiPower/Powercor, the test says so.
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from custom_components.citipower_myenergy.const import MARKET_TZ
from custom_components.citipower_myenergy.models import (
    parse_account_info,
    parse_meter_data,
    parse_nmi_list,
)
from custom_components.citipower_myenergy.nem12 import daily_total
from custom_components.citipower_myenergy.portal import (
    build_context,
    extract_descriptor,
    extract_return_value,
    find_client_redirect,
    is_mfa_page,
    login_redirect,
    parse_aura_body,
    parse_mfa_page,
    parse_remoting_result,
    session_seconds_remaining,
    token_cookie_name,
)

UE = "united_energy/"


@pytest.fixture
def ue_text(fixture_text):
    return lambda name: fixture_text(UE + name)


@pytest.fixture
def ue_json(fixture_json):
    return lambda name: fixture_json(UE + name)


# --- sign-in ---------------------------------------------------------------------------------


def test_login_page_has_a_descriptor_and_no_token(ue_text):
    """Captured for United Energy (it never was for Powercor): the page communityLogin runs on."""
    html = ue_text("login_page.html")
    assert token_cookie_name(html) is None  # so the Aura token is the literal "null"
    context = build_context(extract_descriptor(html))
    assert context["app"] == "siteforce:loginApp2"
    assert context["fwuid"]
    assert context["loaded"]


def test_login_response_yields_the_ue_frontdoor_url(ue_text):
    url = login_redirect(extract_return_value(parse_aura_body(ue_text("login_response.json"))))
    assert url is not None
    assert url.startswith("https://myenergy.ue.com.au/secur/frontdoor.jsp?")
    assert "sid=" in url
    assert "retURL=%2Fs%2F" in url


def test_frontdoor_redirects_to_the_ue_mfa_page(ue_text):
    target = find_client_redirect(ue_text("frontdoor.html"))
    # The same path and return URL as Powercor, on the United Energy host.
    assert target == "https://myenergy.ue.com.au/apex/MFA_Enabler?retURL=%2Fs%2F"


def test_mfa_post_redirects_home(ue_text):
    assert find_client_redirect(ue_text("mfa_post.html")) == "/s/"


def test_mfa_page_is_recognised(ue_text):
    assert is_mfa_page(ue_text("mfa_enabler.html"))
    assert not is_mfa_page(ue_text("community_page.html"))


def test_mfa_page_parse(ue_text):
    page = parse_mfa_page(ue_text("mfa_enabler.html"))
    assert page.brand == "UE"  # the only difference from the Powercor page that matters
    assert page.controller == "MFAEnablerController"
    assert page.vid == "066OY0000004czZ"  # the same Visualforce page as Powercor's
    assert set(page.methods) == {"initiateMFA", "verifyMFA", "verifyMFARegister"}
    assert page.methods["verifyMFA"].ver == 60
    assert page.options == ["sms", "email"]
    assert page.email_hint == "user@example.com"
    assert page.final_form_action == "/MFA_Enabler"
    assert set(page.final_form_fields) == {
        "j_id0:j_id29",
        "j_id0:j_id29:j_id31",
        "com.salesforce.visualforce.ViewState",
        "com.salesforce.visualforce.ViewStateVersion",
        "com.salesforce.visualforce.ViewStateMAC",
        "com.salesforce.visualforce.ViewStateCSRF",
    }


def test_remoting_results(ue_json):
    result = parse_remoting_result(ue_json("initiate_mfa.json"), "initiateMFA")
    assert result["success"] is True
    assert result["isRegistration"] is False
    assert result["verificationIdentifier"]
    assert parse_remoting_result(ue_json("verify_mfa.json"), "verifyMFA") == {"success": True}


def test_community_page_context(ue_text):
    html = ue_text("community_page.html")
    assert token_cookie_name(html).startswith("__Host-ERIC_")
    context = build_context(extract_descriptor(html))
    assert context["app"] == "siteforce:communityApp"
    assert context["fwuid"]


def test_session_seconds(ue_text):
    assert session_seconds_remaining(ue_text("session_time.txt")) == 7167


# --- data ------------------------------------------------------------------------------------


def test_nmi_list_has_both_of_the_accounts_nmis(ue_json):
    """Two NMIs, one without a description: the setup flow asks which to follow."""
    nmis = parse_nmi_list(extract_return_value(ue_json("nmi_assignments.json")))
    assert [(n.nmi, n.description, n.active) for n in nmis] == [
        ("64070000011", "", True),
        ("64070000001", "Home", True),
    ]
    assert all(n.address == "1 EXAMPLE STREET MELBOURNE VIC 3000" for n in nmis)
    assert all(n.assign_id and n.nmi_id for n in nmis)
    assert len({n.assign_id for n in nmis}) == 2


def test_account_info_names_united_energy(ue_json):
    info = parse_account_info(extract_return_value(ue_json("account_info.json")))
    # Sent back to getMeterData as its company, where Powercor's is "Citipower".
    assert info.company == "United Energy"
    assert info.start == date(2026, 6, 22)
    assert info.end == date(2026, 12, 30)
    assert info.has_access


def test_meter_data_is_30_minute_nem12(ue_json):
    channels = parse_meter_data(extract_return_value(ue_json("meter_data.json")))
    assert list(channels) == ["E1"]
    e1 = channels["E1"]
    # The 10-digit form of 64070000011, the first NMI in the list.
    assert e1.nmi == "6407000001"
    assert e1.interval_minutes == 30  # Powercor's capture is 5-minute
    assert e1.unit == "KWH"
    assert not e1.is_export
    assert sorted(e1.days) == [date(2026, 12, d) for d in range(25, 30)]
    assert len(e1.hours) == 5 * 24
    assert min(e1.hours) == datetime(2026, 12, 25, 0, 0, tzinfo=MARKET_TZ)
    assert all(hour.minute == 0 for hour in e1.hours)
    assert daily_total(e1, date(2026, 12, 29)) == 22.824
    assert e1.updated[date(2026, 12, 29)].date() == date(2026, 12, 30)
