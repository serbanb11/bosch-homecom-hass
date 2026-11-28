"""Scenario tests for the OAuth token handling of the base coordinator (PR #247).

Unlike the mocked-``bhc`` tests in test_coordinator.py these run the real
homecom_alt client (``HomeComRac`` / ``HomeComK40`` and ``get_token``) against a
fake SingleKey token endpoint that enforces single-use refresh tokens, with the
coordinators wired the way ``__init__.py`` wires them: one ConnectionOptions
object shared by every pointt client, the first coordinator the auth provider.

Access tokens are opaque strings, so ``check_jwt`` never trusts them and every
poll of the auth provider refreshes. That is what happens once the real 60-minute
access token has expired, and it keeps the scenarios deterministic.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

from aiohttp import ClientResponseError
from homeassistant.const import CONF_TOKEN, CONF_USERNAME
from homeassistant.helpers.update_coordinator import UpdateFailed
from homecom_alt import ConnectionOptions, HomeComAlt, HomeComK40, HomeComRac
from homecom_alt.const import OAUTH_DOMAIN, OAUTH_ENDPOINT
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bosch_homecom.const import CONF_DEVICES, CONF_REFRESH, DOMAIN
from custom_components.bosch_homecom.coordinator import (
    BoschComModuleCoordinatorBaconRac,
    BoschComModuleCoordinatorK40,
    BoschComModuleCoordinatorRac,
)

from .test_coordinator import _make_bacon_client, _make_rac_data

FIRMWARE = {"value": "1.0.0"}
TOKEN_URL = OAUTH_DOMAIN + OAUTH_ENDPOINT


class FakeSingleKey:
    """A token endpoint with single-use refresh tokens, as SingleKey has.

    Also stands in for the aiohttp session: the library calls
    ``session.request(...)`` with ``raise_for_status=True``, so a refused
    refresh is a ClientResponseError(400), which the library turns into
    AuthFailedError, and a lost reply is a TimeoutError.
    """

    def __init__(self) -> None:
        self._serial = 0
        self.valid: set[str] = set()
        self.requests: list[str] = []
        # Called while a refresh request is in flight (a reauth racing it).
        self.during_request = None
        # Spend the token and issue a new pair, but lose the reply.
        self.lose_next_reply = False
        # Unreachable: no answer at all, nothing spent.
        self.down = False

    def issue(self) -> tuple[str, str]:
        self._serial += 1
        refresh = f"refresh-{self._serial}"
        self.valid.add(refresh)
        return f"access-{self._serial}", refresh

    def spend(self, refresh: str) -> None:
        self.valid.discard(refresh)

    async def request(self, method, url, **kwargs):  # noqa: ANN001, ANN003, ANN201
        assert url == TOKEN_URL, f"unexpected request to {url}"
        refresh = kwargs["data"]["refresh_token"]
        self.requests.append(refresh)
        if self.during_request is not None:
            hook, self.during_request = self.during_request, None
            hook()
        if self.down:
            raise TimeoutError
        if refresh not in self.valid:
            raise ClientResponseError(None, (), status=400, message="invalid_grant")
        self.spend(refresh)
        access, new_refresh = self.issue()
        if self.lose_next_reply:
            self.lose_next_reply = False
            raise TimeoutError
        response = Mock(status=200)
        response.json = AsyncMock(
            return_value={"access_token": access, "refresh_token": new_refresh}
        )
        return response


@pytest.fixture
def singlekey() -> FakeSingleKey:
    return FakeSingleKey()


@pytest.fixture
def entry(hass, singlekey):
    access, refresh = singlekey.issue()
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="test-user",
        unique_id="test-user",
        data={
            CONF_USERNAME: "test-user",
            CONF_TOKEN: access,
            CONF_REFRESH: refresh,
            CONF_DEVICES: {"dev0_rac": True, "dev1_rac": True},
        },
    )
    entry.add_to_hass(hass)
    entry.async_start_reauth = Mock()
    return entry


def _coordinators(hass, entry, singlekey, count=1, cls=BoschComModuleCoordinatorRac):
    """Wire coordinators as __init__.py does: shared options, first one owns auth."""
    options = ConnectionOptions(
        token=entry.data[CONF_TOKEN], refresh_token=entry.data[CONF_REFRESH]
    )
    client_cls = HomeComK40 if cls is BoschComModuleCoordinatorK40 else HomeComRac
    coordinators = []
    for index in range(count):
        device = {"deviceId": f"dev{index}", "deviceType": "rac"}
        client = client_cls(singlekey, options, device["deviceId"], index == 0)
        client.async_update = AsyncMock(return_value=_make_rac_data(device, FIRMWARE))
        coordinators.append(cls(hass, client, device, FIRMWARE, entry, index == 0))
    return coordinators


async def _poll(coordinator) -> str:
    try:
        await coordinator._async_update_data()
    except UpdateFailed as error:
        return str(error)
    return "ok"


def _store(hass, entry, pair) -> None:
    """Another writer (a reauth, another setup) stores a token pair."""
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_TOKEN: pair[0], CONF_REFRESH: pair[1]}
    )


def _stored(entry) -> tuple[str, str]:
    return entry.data[CONF_TOKEN], entry.data[CONF_REFRESH]


def _memory(coordinator) -> tuple[str, str]:
    return coordinator.bhc.token, coordinator.bhc.refresh_token


# --- baseline (must hold on main and with the PR) -------------------------------


async def test_baseline_rotation_is_persisted(hass, entry, singlekey):
    """A normal refresh spends the stored token and stores the new pair."""
    (provider,) = _coordinators(hass, entry, singlekey)
    first = entry.data[CONF_REFRESH]

    assert await _poll(provider) == "ok"

    assert singlekey.requests == [first]
    assert _stored(entry) == _memory(provider)
    assert entry.data[CONF_REFRESH] in singlekey.valid
    entry.async_start_reauth.assert_not_called()


async def test_baseline_only_the_auth_provider_refreshes_or_writes(
    hass, entry, singlekey
):
    """A second coordinator uses the shared options and never calls SingleKey."""
    provider, other = _coordinators(hass, entry, singlekey, count=2)
    assert await _poll(provider) == "ok"
    requests, stored = len(singlekey.requests), _stored(entry)

    assert await _poll(other) == "ok"

    assert len(singlekey.requests) == requests
    assert _stored(entry) == stored
    assert _memory(other) == _memory(provider)


async def test_baseline_unreachable_endpoint_is_retried_next_poll(
    hass, entry, singlekey
):
    """A timeout spends nothing, starts no reauth and is retried at once."""
    (provider,) = _coordinators(hass, entry, singlekey)
    singlekey.down = True
    assert (await _poll(provider)).startswith("Token refresh failed")
    singlekey.down = False

    assert await _poll(provider) == "ok"

    assert len(singlekey.requests) == 2  # noqa: PLR2004
    entry.async_start_reauth.assert_not_called()


async def test_baseline_failed_refresh_never_writes_over_a_reauth(
    hass, entry, singlekey
):
    """The #231 regression: a rejected refresh must not store its dead pair."""
    (provider,) = _coordinators(hass, entry, singlekey)
    singlekey.spend(entry.data[CONF_REFRESH])
    reauth = singlekey.issue()
    singlekey.during_request = lambda: _store(hass, entry, reauth)

    assert await _poll(provider) == "Re-authentication required"

    assert _stored(entry) == reauth


async def test_baseline_lost_reply_needs_a_reauth(hass, entry, singlekey):
    """A refresh whose reply is lost spent the stored token: unrecoverable.

    Documents the limit of any coordinator-side fix: the new pair only ever
    existed in the lost reply. homecom_alt 1.9.5 made this rare (60 s timeout).
    """
    (provider,) = _coordinators(hass, entry, singlekey)
    singlekey.lose_next_reply = True
    assert (await _poll(provider)).startswith("Token refresh failed")

    assert await _poll(provider) == "Re-authentication required"
    entry.async_start_reauth.assert_called_once()
    assert entry.data[CONF_REFRESH] not in singlekey.valid


# --- change 1: adopt the stored pair before refreshing ---------------------------


async def test_change1_refresh_uses_the_pair_another_writer_stored(
    hass, entry, singlekey
):
    """Another setup rotated (spending ours) and stored its pair: use that.

    On main the coordinator refreshes with the spent pair it holds in memory,
    gets invalid_grant and asks the user to re-authenticate needlessly.
    """
    (provider,) = _coordinators(hass, entry, singlekey)
    singlekey.spend(entry.data[CONF_REFRESH])
    newer = singlekey.issue()
    _store(hass, entry, newer)

    assert await _poll(provider) == "ok"

    assert singlekey.requests == [newer[1]]
    assert _stored(entry) == _memory(provider)
    assert entry.data[CONF_REFRESH] in singlekey.valid
    entry.async_start_reauth.assert_not_called()


async def test_change1_adopted_pair_reaches_every_coordinator(hass, entry, singlekey):
    """The adoption goes through the shared options to the other coordinators."""
    provider, other = _coordinators(hass, entry, singlekey, count=2)
    singlekey.spend(entry.data[CONF_REFRESH])
    _store(hass, entry, singlekey.issue())

    assert await _poll(provider) == "ok"

    assert _memory(other) == _memory(provider) == _stored(entry)


async def test_change1_forced_refresh_adopts_first(hass, entry, singlekey):
    """The K40 forced refresh (#221 path) also refreshes the stored pair."""
    (provider,) = _coordinators(
        hass, entry, singlekey, cls=BoschComModuleCoordinatorK40
    )
    singlekey.spend(entry.data[CONF_REFRESH])
    newer = singlekey.issue()
    _store(hass, entry, newer)

    assert await provider._async_force_token_refresh() is True

    assert singlekey.requests == [newer[1]]
    assert _stored(entry) == _memory(provider)
    assert entry.data[CONF_REFRESH] in singlekey.valid


# --- change 2: save only this instance's own rotation ---------------------------


async def test_change2_rotation_racing_a_reauth_leaves_usable_tokens(
    hass, entry, singlekey
):
    """A reauth stores its pair while our refresh is in flight.

    The property that matters: the entry and memory agree afterwards and both
    hold a pair SingleKey still accepts.
    """
    (provider,) = _coordinators(hass, entry, singlekey)
    reauth = singlekey.issue()
    singlekey.during_request = lambda: _store(hass, entry, reauth)

    assert await _poll(provider) == "ok"

    assert _stored(entry) == _memory(provider)
    assert entry.data[CONF_REFRESH] in singlekey.valid
    assert await _poll(provider) == "ok"


async def test_change2_rotation_racing_a_reauth_keeps_the_reauth_pair(
    hass, entry, singlekey
):
    """The PR's policy for the same race: the reauth's pair wins.

    On main the rotation overwrites it; see the test above for whether that
    leaves anything broken.
    """
    (provider,) = _coordinators(hass, entry, singlekey)
    reauth = singlekey.issue()
    singlekey.during_request = lambda: _store(hass, entry, reauth)

    assert await _poll(provider) == "ok"

    assert _stored(entry) == reauth
    assert _memory(provider) == reauth


async def test_change2_rejected_refresh_recovers_from_a_reauth_without_reload(
    hass, entry, singlekey
):
    """After a rejection, the reauth's stored pair is used by the next poll.

    On main the entry is right (baseline test) but memory keeps the dead pair,
    so the coordinator stays failed until the entry reloads.
    """
    (provider,) = _coordinators(hass, entry, singlekey)
    singlekey.spend(entry.data[CONF_REFRESH])
    reauth = singlekey.issue()
    singlekey.during_request = lambda: _store(hass, entry, reauth)
    assert await _poll(provider) == "Re-authentication required"

    assert await _poll(provider) == "ok"

    assert singlekey.requests[-1] == reauth[1]
    assert _stored(entry) == _memory(provider)


# --- change 3: park a rejected refresh token ------------------------------------


async def test_change3_rejected_token_is_not_resent_every_poll(
    hass, entry, singlekey, freezer
):
    """Five polls after a rejection send the dead token once.

    Each poll still asks for the reauth (Home Assistant ignores that while a
    reauth flow is in progress), so a dismissed flow comes back.
    """
    (provider,) = _coordinators(hass, entry, singlekey)
    singlekey.spend(entry.data[CONF_REFRESH])

    for _ in range(5):
        assert await _poll(provider) == "Re-authentication required"
        freezer.tick(timedelta(minutes=1))

    assert len(singlekey.requests) == 1
    assert entry.async_start_reauth.call_count == 5  # noqa: PLR2004


async def test_change3_rejected_token_stays_parked_until_the_entry_changes(
    hass, entry, singlekey, freezer
):
    """A rejected refresh token stays rejected: it is never sent again.

    (#247 first retried it hourly; SingleKey answers invalid_grant every time.)
    """
    (provider,) = _coordinators(hass, entry, singlekey)
    singlekey.spend(entry.data[CONF_REFRESH])
    assert await _poll(provider) == "Re-authentication required"

    for _ in range(3):
        freezer.tick(timedelta(hours=2))
        assert await _poll(provider) == "Re-authentication required"

    assert len(singlekey.requests) == 1


async def test_change3_reauth_while_parked_is_used_at_once(
    hass, entry, singlekey, freezer
):
    """A reauth's pair ends the parking at the next poll, not an hour later."""
    (provider,) = _coordinators(hass, entry, singlekey)
    singlekey.spend(entry.data[CONF_REFRESH])
    assert await _poll(provider) == "Re-authentication required"
    reauth = singlekey.issue()
    _store(hass, entry, reauth)
    freezer.tick(timedelta(minutes=1))

    assert await _poll(provider) == "ok"

    assert singlekey.requests[-1] == reauth[1]
    # Recovered for good: the next polls refresh normally.
    assert await _poll(provider) == "ok"


async def test_change3_timeout_is_not_parked(hass, entry, singlekey, freezer):
    """Only a rejection parks the token; an unreachable endpoint does not."""
    (provider,) = _coordinators(hass, entry, singlekey)
    singlekey.down = True
    await _poll(provider)
    singlekey.down = False
    freezer.tick(timedelta(minutes=1))

    assert await _poll(provider) == "ok"
    assert len(singlekey.requests) == 2  # noqa: PLR2004


# --- bacon: the same entry sync for the MQTT token owner -------------------------


def _bacon_owner(hass, entry, singlekey):
    """A bacon-only account: the bacon coordinator owns the token refresh."""
    options = ConnectionOptions(
        token=entry.data[CONF_TOKEN], refresh_token=entry.data[CONF_REFRESH]
    )
    token_manager = HomeComAlt(singlekey, options, True)
    return BoschComModuleCoordinatorBaconRac(
        hass,
        Mock(),
        {"deviceId": "86DM-1", "deviceType": "bacon_rac"},
        FIRMWARE,
        entry,
        _make_bacon_client(),
        token_manager,
        asyncio.Lock(),
        True,
    )


async def test_bacon_rotation_is_persisted(hass, entry, singlekey):
    """Baseline: the MQTT token owner's refresh is stored on the entry."""
    owner = _bacon_owner(hass, entry, singlekey)

    token = await owner._async_session_token()

    assert token == entry.data[CONF_TOKEN]
    assert entry.data[CONF_REFRESH] in singlekey.valid


async def test_bacon_refresh_uses_the_pair_another_writer_stored(
    hass, entry, singlekey
):
    """As change 1, for the bacon token owner (MQTT session)."""
    owner = _bacon_owner(hass, entry, singlekey)
    singlekey.spend(entry.data[CONF_REFRESH])
    newer = singlekey.issue()
    _store(hass, entry, newer)

    await owner._async_session_token()

    assert singlekey.requests == [newer[1]]
    assert entry.data[CONF_REFRESH] in singlekey.valid
    entry.async_start_reauth.assert_not_called()


async def test_bacon_rotation_racing_a_reauth_keeps_the_reauth_pair(
    hass, entry, singlekey
):
    """As change 2, for the bacon token owner."""
    owner = _bacon_owner(hass, entry, singlekey)
    reauth = singlekey.issue()
    singlekey.during_request = lambda: _store(hass, entry, reauth)

    await owner._async_session_token()

    assert _stored(entry) == reauth
    assert (owner.token_manager.token, owner.token_manager.refresh_token) == reauth
