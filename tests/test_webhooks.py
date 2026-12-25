"""Tests for Trello webhooks: URL choice, lifecycle, signed handler."""

import json
import logging
import re
import time
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import ClientConnectionResetError
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.network import NoURLAvailableError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.trello_todo.const import MODE_FEED, MODE_WEBHOOK
from custom_components.trello_todo.webhooks import WebhookManager, signature

from .common import (
    API,
    BOARD_URL,
    CLIENT_SECRET,
    TOKEN_URL,
    WEBHOOKS_URL,
    action,
    actions_url,
    board,
    board_subentry,
    board_url,
    calls,
    make_entry,
    second_board,
    subentry_id,
)

EXTERNAL = "https://ha.example.org"
CREATE_URL = re.compile(r"^https://api\.trello\.com/1/webhooks(\?.*)?$")
CARD = {"id": "c1", "name": "Buy stamps", "shortLink": "abc"}
ALEX_LIST = {"id": "l_alex", "name": "Alex"}


@pytest.fixture
async def external_url(hass):
    await hass.config.async_update(external_url=EXTERNAL)


async def _setup(hass, entry, mock_trello, *, boards=("b1",)):
    if "b1" in boards:
        mock_trello.get(BOARD_URL, payload=board(), repeat=True)
        mock_trello.get(actions_url("b1"), payload=[], repeat=True)
    if "b2" in boards:
        mock_trello.get(board_url("b2"), payload=second_board(), repeat=True)
        mock_trello.get(actions_url("b2"), payload=[], repeat=True)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _coordinator(entry, board_id="b1"):
    return entry.runtime_data.boards[subentry_id(entry, board_id)]


async def test_no_public_url_means_feed(hass, setup_credentials, mock_trello):
    entry = make_entry(hass)
    await _setup(hass, entry, mock_trello)
    assert _coordinator(entry).mode == MODE_FEED
    assert calls(mock_trello, "POST", WEBHOOKS_URL) == []
    assert entry.runtime_data.webhooks.failures == {"b1": "no_public_url"}


async def test_external_url_creates_webhook(hass, setup_credentials, mock_trello, external_url):
    entry = make_entry(hass)
    mock_trello.post(CREATE_URL, payload={"id": "w1", "active": True})
    await _setup(hass, entry, mock_trello)
    state = entry.data["webhooks"]["b1"]
    assert state["trello_webhook_id"] == "w1"
    assert state["callback_url"] == f"{EXTERNAL}/api/webhook/{state['webhook_id']}"
    (req,) = calls(mock_trello, "POST", WEBHOOKS_URL)
    assert req.kwargs["params"]["callbackURL"] == state["callback_url"]
    assert req.kwargs["params"]["idModel"] == "b1"
    coordinator = _coordinator(entry)
    assert coordinator.mode == MODE_WEBHOOK
    assert coordinator.update_interval == timedelta(minutes=15)


async def test_webhook_state_save_does_not_reload(
    hass, setup_credentials, mock_trello, external_url
):
    """Review Focus 1."""
    entry = make_entry(hass)
    mock_trello.post(CREATE_URL, payload={"id": "w1", "active": True})
    await _setup(hass, entry, mock_trello)
    runtime = entry.runtime_data
    await hass.async_block_till_done()
    assert entry.runtime_data is runtime


async def test_cloudhook_preferred(hass, setup_credentials, mock_trello, external_url):
    entry = make_entry(hass)
    mock_trello.post(CREATE_URL, payload={"id": "w1", "active": True})
    with (
        patch("custom_components.trello_todo.webhooks._cloud_active", return_value=True),
        patch(
            "custom_components.trello_todo.webhooks._create_cloudhook",
            AsyncMock(return_value="https://hooks.nabu.casa/x"),
        ),
    ):
        await _setup(hass, entry, mock_trello)
    assert entry.data["webhooks"]["b1"]["callback_url"] == "https://hooks.nabu.casa/x"


async def test_reuses_healthy_webhook(hass, setup_credentials, mock_trello, external_url):
    entry = make_entry(hass)
    url = f"{EXTERNAL}/api/webhook/hid"
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "webhooks": {
                "b1": {"webhook_id": "hid", "trello_webhook_id": "w1", "callback_url": url}
            },
        },
    )
    mock_trello.get(
        f"{WEBHOOKS_URL}/w1", payload={"id": "w1", "active": True, "callbackURL": url}, repeat=True
    )
    await _setup(hass, entry, mock_trello)
    assert calls(mock_trello, "POST", WEBHOOKS_URL) == []
    assert _coordinator(entry).mode == MODE_WEBHOOK


async def test_recreates_inactive_webhook(hass, setup_credentials, mock_trello, external_url):
    entry = make_entry(hass)
    url = f"{EXTERNAL}/api/webhook/hid"
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "webhooks": {
                "b1": {"webhook_id": "hid", "trello_webhook_id": "w1", "callback_url": url}
            },
        },
    )
    mock_trello.get(f"{WEBHOOKS_URL}/w1", payload={"id": "w1", "active": False, "callbackURL": url})
    mock_trello.delete(f"{WEBHOOKS_URL}/w1", payload={})
    mock_trello.post(CREATE_URL, payload={"id": "w2", "active": True})
    await _setup(hass, entry, mock_trello)
    assert len(calls(mock_trello, "DELETE", f"{WEBHOOKS_URL}/w1")) == 1
    assert entry.data["webhooks"]["b1"]["trello_webhook_id"] == "w2"


async def test_existing_webhook_gets_fresh_callback(
    hass, setup_credentials, mock_trello, external_url
):
    """Review Focus 5."""
    entry = make_entry(hass)
    mock_trello.post(
        CREATE_URL, status=400, body="A webhook with that callback, model, and token already exists"
    )
    mock_trello.post(CREATE_URL, payload={"id": "w2", "active": True})
    await _setup(hass, entry, mock_trello)
    first, second = calls(mock_trello, "POST", WEBHOOKS_URL)
    assert first.kwargs["params"]["callbackURL"] != second.kwargs["params"]["callbackURL"]
    assert entry.data["webhooks"]["b1"]["callback_url"] == second.kwargs["params"]["callbackURL"]
    assert _coordinator(entry).mode == MODE_WEBHOOK


async def test_creation_failure_means_feed(
    hass, setup_credentials, mock_trello, external_url, caplog
):
    entry = make_entry(hass)
    mock_trello.post(CREATE_URL, status=400, body="URL did not return 200 status code", repeat=True)
    await _setup(hass, entry, mock_trello)
    assert _coordinator(entry).mode == MODE_FEED
    assert "b1" in entry.runtime_data.webhooks.failures
    assert caplog.text.count("polling its activity instead") == 1


async def _post(hass, hass_client_no_auth, entry, body: bytes, sig: str | None):
    state = entry.data["webhooks"]["b1"]
    headers = {} if sig is None else {"X-Trello-Webhook": sig}
    client = await hass_client_no_auth()
    return await client.post(f"/api/webhook/{state['webhook_id']}", data=body, headers=headers)


@pytest.fixture
async def webhook_entry(hass, setup_credentials, mock_trello, external_url):
    entry = make_entry(hass)
    mock_trello.post(CREATE_URL, payload={"id": "w1", "active": True})
    await _setup(hass, entry, mock_trello)
    return entry


async def test_valid_post_fires_event(hass, hass_client_no_auth, webhook_entry):
    body = json.dumps(
        {"action": action("a1", "commentCard", card=CARD, list=ALEX_LIST, text="hi")}
    ).encode()
    sig = signature(CLIENT_SECRET, body, webhook_entry.data["webhooks"]["b1"]["callback_url"])
    resp = await _post(hass, hass_client_no_auth, webhook_entry, body, sig)
    assert resp.status == 200
    await hass.async_block_till_done()
    assert hass.states.get("event.household_activity").attributes["event_type"] == "comment_added"


async def test_bad_signature_rejected(hass, hass_client_no_auth, webhook_entry):
    """Review Focus 3."""
    body = json.dumps(
        {"action": action("a1", "commentCard", card=CARD, list=ALEX_LIST, text="hi")}
    ).encode()
    for sig in ("forged", None):
        resp = await _post(hass, hass_client_no_auth, webhook_entry, body, sig)
        assert resp.status == 401
    await hass.async_block_till_done()
    assert hass.states.get("event.household_activity").attributes.get("event_type") is None
    assert webhook_entry.runtime_data.webhooks.bad_signatures == 2


async def test_bad_body_rejected(hass, hass_client_no_auth, webhook_entry):
    body = b"not json"
    sig = signature(CLIENT_SECRET, body, webhook_entry.data["webhooks"]["b1"]["callback_url"])
    assert (await _post(hass, hass_client_no_auth, webhook_entry, body, sig)).status == 400


async def test_unknown_board_gone(hass, hass_client_no_auth, webhook_entry):
    webhook_entry.runtime_data.webhooks._boards.pop("b1")
    body = b"{}"
    sig = signature(CLIENT_SECRET, body, webhook_entry.data["webhooks"]["b1"]["callback_url"])
    assert (await _post(hass, hass_client_no_auth, webhook_entry, body, sig)).status == 410


async def test_reload_keeps_trello_webhook(hass, webhook_entry, mock_trello):
    url = webhook_entry.data["webhooks"]["b1"]["callback_url"]
    mock_trello.get(
        f"{WEBHOOKS_URL}/w1", payload={"id": "w1", "active": True, "callbackURL": url}, repeat=True
    )
    assert await hass.config_entries.async_reload(webhook_entry.entry_id)
    await hass.async_block_till_done()
    assert calls(mock_trello, "DELETE", f"{WEBHOOKS_URL}/w1") == []
    assert webhook_entry.data["webhooks"]["b1"]["trello_webhook_id"] == "w1"


async def test_board_removal_deletes_webhook(hass, setup_credentials, mock_trello, external_url):
    entry = make_entry(hass, board_subentry(), board_subentry("b2", "Projects", "archive", None))
    mock_trello.post(CREATE_URL, payload={"id": "w1", "active": True})
    mock_trello.post(CREATE_URL, payload={"id": "w2", "active": True})
    await _setup(hass, entry, mock_trello, boards=("b1", "b2"))
    b2_hook = entry.data["webhooks"]["b2"]["trello_webhook_id"]
    url_b1 = entry.data["webhooks"]["b1"]["callback_url"]
    b1_hook = entry.data["webhooks"]["b1"]["trello_webhook_id"]
    mock_trello.get(
        f"{WEBHOOKS_URL}/{b1_hook}",
        payload={"id": b1_hook, "active": True, "callbackURL": url_b1},
        repeat=True,
    )
    mock_trello.delete(f"{WEBHOOKS_URL}/{b2_hook}", payload={})
    hass.config_entries.async_remove_subentry(entry, subentry_id(entry, "b2"))
    await hass.async_block_till_done()
    assert len(calls(mock_trello, "DELETE", f"{WEBHOOKS_URL}/{b2_hook}")) == 1
    assert "b2" not in entry.data["webhooks"]


async def test_entry_removal_deletes_webhooks(hass, webhook_entry, mock_trello):
    mock_trello.delete(f"{WEBHOOKS_URL}/w1", payload={})
    assert await hass.config_entries.async_remove(webhook_entry.entry_id)
    await hass.async_block_till_done()
    assert len(calls(mock_trello, "DELETE", f"{WEBHOOKS_URL}/w1")) == 1


async def test_health_check_recreates(hass, webhook_entry, mock_trello):
    url = webhook_entry.data["webhooks"]["b1"]["callback_url"]
    mock_trello.get(f"{WEBHOOKS_URL}/w1", payload={"id": "w1", "active": False, "callbackURL": url})
    mock_trello.delete(f"{WEBHOOKS_URL}/w1", payload={})
    mock_trello.post(CREATE_URL, payload={"id": "w3", "active": True})
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=16))
    await hass.async_block_till_done()
    assert webhook_entry.data["webhooks"]["b1"]["trello_webhook_id"] == "w3"


@pytest.mark.parametrize("consecutive_failures", [0, 3])
async def test_failing_deliveries_recreate_the_webhook(
    hass, webhook_entry, mock_trello, consecutive_failures
):
    """Trello keeps a failing webhook active for 30 days or more, so `active` alone proves nothing."""
    url = webhook_entry.data["webhooks"]["b1"]["callback_url"]
    mock_trello.get(
        f"{WEBHOOKS_URL}/w1",
        payload={
            "id": "w1",
            "active": True,
            "callbackURL": url,
            "consecutiveFailures": consecutive_failures,
        },
    )
    mock_trello.delete(f"{WEBHOOKS_URL}/w1", payload={})
    mock_trello.post(CREATE_URL, payload={"id": "w3", "active": True})
    await webhook_entry.runtime_data.webhooks.async_ensure(_coordinator(webhook_entry))
    expected = "w3" if consecutive_failures else "w1"
    assert webhook_entry.data["webhooks"]["b1"]["trello_webhook_id"] == expected
    assert _coordinator(webhook_entry).mode == MODE_WEBHOOK


async def test_changed_external_url_recreates_the_webhook(hass, webhook_entry, mock_trello):
    old = webhook_entry.data["webhooks"]["b1"]["callback_url"]
    mock_trello.get(
        f"{WEBHOOKS_URL}/w1", payload={"id": "w1", "active": True, "callbackURL": old}, repeat=True
    )
    mock_trello.delete(f"{WEBHOOKS_URL}/w1", payload={})
    mock_trello.post(CREATE_URL, payload={"id": "w3", "active": True})
    await hass.config.async_update(external_url="https://new.example.org")
    await webhook_entry.runtime_data.webhooks.async_ensure(_coordinator(webhook_entry))
    state = webhook_entry.data["webhooks"]["b1"]
    assert state["trello_webhook_id"] == "w3"
    assert state["callback_url"] == f"https://new.example.org/api/webhook/{state['webhook_id']}"


async def test_changed_url_keeps_the_old_webhook_id_until_it_is_deleted(
    hass, webhook_entry, mock_trello
):
    """Creating w3 while w1 can not be deleted would leave w1 at Trello with nothing to delete it."""
    before = webhook_entry.data["webhooks"]["b1"]
    mock_trello.delete(f"{WEBHOOKS_URL}/w1", status=500)
    mock_trello.delete(f"{WEBHOOKS_URL}/w1", payload={})
    mock_trello.post(CREATE_URL, payload={"id": "w3", "active": True})
    await hass.config.async_update(external_url="https://new.example.org")
    manager = webhook_entry.runtime_data.webhooks
    await manager.async_ensure(_coordinator(webhook_entry))
    assert webhook_entry.data["webhooks"]["b1"] == before
    assert _coordinator(webhook_entry).mode == MODE_FEED
    assert manager.failures == {"b1": "old_webhook_not_deleted"}
    await manager.async_ensure(_coordinator(webhook_entry))
    assert webhook_entry.data["webhooks"]["b1"]["trello_webhook_id"] == "w3"
    assert _coordinator(webhook_entry).mode == MODE_WEBHOOK


async def test_lost_public_url_falls_back_to_feed(hass, webhook_entry, mock_trello):
    old = webhook_entry.data["webhooks"]["b1"]["callback_url"]
    mock_trello.get(
        f"{WEBHOOKS_URL}/w1", payload={"id": "w1", "active": True, "callbackURL": old}, repeat=True
    )
    mock_trello.delete(f"{WEBHOOKS_URL}/w1", payload={})
    await hass.config.async_update(external_url=None)
    manager = webhook_entry.runtime_data.webhooks
    for _ in range(2):  # the second check finds nothing left to delete
        await manager.async_ensure(_coordinator(webhook_entry))
    assert len(calls(mock_trello, "DELETE", f"{WEBHOOKS_URL}/w1")) == 1
    assert _coordinator(webhook_entry).mode == MODE_FEED
    assert manager.failures == {"b1": "no_public_url"}


async def test_lapsed_cloud_subscription_drops_the_cloudhook(
    hass, setup_credentials, mock_trello, external_url
):
    entry = make_entry(hass)
    url = "https://hooks.nabu.casa/stored"
    _store(hass, entry, url)
    mock_trello.get(
        f"{WEBHOOKS_URL}/w1", payload={"id": "w1", "active": True, "callbackURL": url}, repeat=True
    )
    mock_trello.delete(f"{WEBHOOKS_URL}/w1", payload={})
    mock_trello.post(CREATE_URL, payload={"id": "w3", "active": True})
    await _setup(hass, entry, mock_trello)
    assert entry.data["webhooks"]["b1"] == {
        "webhook_id": "hid",
        "trello_webhook_id": "w3",
        "callback_url": f"{EXTERNAL}/api/webhook/hid",
    }


async def test_health_check_fires_events_trello_could_not_deliver(hass, webhook_entry, mock_trello):
    """a1 was lost and the later a2 arrived: the check fires a1, and a2 only once."""
    url = webhook_entry.data["webhooks"]["b1"]["callback_url"]
    coordinator = _coordinator(webhook_entry)
    coordinator._feed_newest = "a0"
    lost = action("a1", "commentCard", card=CARD, list=ALEX_LIST, text="lost")
    delivered = action(
        "a2",
        "commentCard",
        card=CARD,
        list=ALEX_LIST,
        text="delivered",
        date="2026-10-13T12:05:00.000Z",
    )
    fired = []
    coordinator.processor.add_listener(lambda _type, attrs: fired.append(attrs["comment"]))
    await coordinator.processor.async_process([delivered])
    mock_trello.clear()
    mock_trello.get(BOARD_URL, payload=board(), repeat=True)
    mock_trello.get(
        f"{WEBHOOKS_URL}/w1", payload={"id": "w1", "active": True, "callbackURL": url}, repeat=True
    )
    mock_trello.get(actions_url("b1"), payload=[delivered, lost], repeat=True)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=16))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert fired == ["delivered", "lost"]
    since = calls(mock_trello, "GET", f"{API}/boards/b1/actions")[-1].kwargs["params"]["since"]
    assert since == "a0"
    assert coordinator.mode == MODE_WEBHOOK
    assert coordinator._feed_newest == "a2"


async def test_webhook_during_the_first_feed_read_does_not_replay_history(hass, webhook_entry):
    """The startup baseline failed, and a delivery arrives while the health check reads the feed."""
    coordinator = _coordinator(webhook_entry)
    coordinator.processor.baselined = False
    fired = []
    coordinator.processor.add_listener(lambda _type, attrs: fired.append(attrs["comment"]))
    old = action("a1", "commentCard", card=CARD, list=ALEX_LIST, text="old")
    live = action("a2", "commentCard", card=CARD, list=ALEX_LIST, text="live")

    async def get_actions(*_args):
        await coordinator.processor.async_process([live])
        return [live, old]

    with patch.object(coordinator.client, "get_actions", get_actions):
        await coordinator.async_poll_feed()
    assert fired == ["live"]


def test_signature_matches_trello_scheme():
    import base64
    import hashlib
    import hmac

    body, url = b'{"a":1}', "https://x/y"
    expected = base64.b64encode(
        hmac.new(b"secret", body + url.encode(), hashlib.sha1).digest()
    ).decode()
    assert signature("secret", body, url) == expected


# --- final-review fixes -------------------------------------------------------------------------

CLOUD = "custom_components.trello_todo.webhooks"


def _store(hass, entry, url, *, webhook_id="hid", trello_id="w1"):
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "webhooks": {
                "b1": {
                    "webhook_id": webhook_id,
                    "trello_webhook_id": trello_id,
                    "callback_url": url,
                }
            },
        },
    )


async def test_restart_with_cloud_not_yet_connected_reuses_cloudhook(
    hass, setup_credentials, mock_trello
):
    """C1: at boot Nabu Casa isn't connected yet; the stored cloudhook webhook must survive."""
    entry = make_entry(hass)
    url = "https://hooks.nabu.casa/stored"
    _store(hass, entry, url)
    mock_trello.get(
        f"{WEBHOOKS_URL}/w1", payload={"id": "w1", "active": True, "callbackURL": url}, repeat=True
    )
    with (
        patch(f"{CLOUD}._cloud_active", return_value=True),
        patch(
            f"{CLOUD}._create_cloudhook", AsyncMock(side_effect=HomeAssistantError("not connected"))
        ),
    ):
        await _setup(hass, entry, mock_trello)
    assert calls(mock_trello, "POST", WEBHOOKS_URL) == []
    assert calls(mock_trello, "DELETE", f"{WEBHOOKS_URL}/w1") == []
    assert entry.data["webhooks"]["b1"] == {
        "webhook_id": "hid",
        "trello_webhook_id": "w1",
        "callback_url": url,
    }
    assert _coordinator(entry).mode == MODE_WEBHOOK


async def test_cloud_not_connected_on_first_creation_waits(
    hass, setup_credentials, mock_trello, external_url
):
    entry = make_entry(hass)
    with (
        patch(f"{CLOUD}._cloud_active", return_value=True),
        patch(
            f"{CLOUD}._create_cloudhook", AsyncMock(side_effect=HomeAssistantError("not connected"))
        ),
    ):
        await _setup(hass, entry, mock_trello)
    assert calls(mock_trello, "POST", WEBHOOKS_URL) == []
    assert entry.runtime_data.webhooks.failures == {"b1": "cloud_not_connected"}
    assert _coordinator(entry).mode == MODE_FEED


async def test_existing_cloudhook_without_url_is_recreated(hass, setup_credentials, mock_trello):
    entry = make_entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "webhooks": {"b1": {"webhook_id": "hid"}}}
    )
    mock_trello.post(CREATE_URL, payload={"id": "w1", "active": True})
    delete = AsyncMock()
    create = AsyncMock(
        side_effect=[ValueError("Hook is already enabled"), "https://hooks.nabu.casa/new"]
    )
    with (
        patch(f"{CLOUD}._cloud_active", return_value=True),
        patch(f"{CLOUD}._create_cloudhook", create),
        patch(f"{CLOUD}._delete_cloudhook", delete),
    ):
        await _setup(hass, entry, mock_trello)
    delete.assert_awaited_once()
    assert entry.data["webhooks"]["b1"]["callback_url"] == "https://hooks.nabu.casa/new"
    assert _coordinator(entry).mode == MODE_WEBHOOK


async def test_lost_webhook_is_retired_with_410(
    hass, hass_client_no_auth, setup_credentials, mock_trello, external_url
):
    """I1: HA answers 200 for unknown webhook ids, so the orphan must be answered 410 explicitly."""
    entry = make_entry(hass)
    mock_trello.post(
        CREATE_URL, status=400, body="A webhook with that callback, model, and token already exists"
    )
    mock_trello.post(CREATE_URL, payload={"id": "w2", "active": True})
    await _setup(hass, entry, mock_trello)
    old_url = calls(mock_trello, "POST", WEBHOOKS_URL)[0].kwargs["params"]["callbackURL"]
    old_id = old_url.rsplit("/", 1)[-1]
    assert old_id in entry.data["retired_webhooks"]
    client = await hass_client_no_auth()
    assert (await client.post(f"/api/webhook/{old_id}", data=b"{}")).status == 410


async def test_failed_delete_on_board_removal_retires(
    hass, hass_client_no_auth, setup_credentials, mock_trello, external_url
):
    entry = make_entry(hass, board_subentry(), board_subentry("b2", "Projects", "archive", None))
    mock_trello.post(CREATE_URL, payload={"id": "w1", "active": True})
    mock_trello.post(CREATE_URL, payload={"id": "w2", "active": True})
    await _setup(hass, entry, mock_trello, boards=("b1", "b2"))
    b1 = entry.data["webhooks"]["b1"]
    b2 = entry.data["webhooks"]["b2"]
    mock_trello.get(
        f"{WEBHOOKS_URL}/{b1['trello_webhook_id']}",
        payload={"id": b1["trello_webhook_id"], "active": True, "callbackURL": b1["callback_url"]},
        repeat=True,
    )
    mock_trello.delete(f"{WEBHOOKS_URL}/{b2['trello_webhook_id']}", status=500)
    hass.config_entries.async_remove_subentry(entry, subentry_id(entry, "b2"))
    await hass.async_block_till_done()
    client = await hass_client_no_auth()
    assert (await client.post(f"/api/webhook/{b2['webhook_id']}", data=b"{}")).status == 410


async def test_transient_health_error_keeps_webhook(
    hass, setup_credentials, mock_trello, external_url
):
    """I2: a Trello blip must not tear down a working webhook."""
    entry = make_entry(hass)
    _store(hass, entry, f"{EXTERNAL}/api/webhook/hid")
    mock_trello.get(f"{WEBHOOKS_URL}/w1", status=500, repeat=True)
    await _setup(hass, entry, mock_trello)
    assert calls(mock_trello, "DELETE", f"{WEBHOOKS_URL}/w1") == []
    assert calls(mock_trello, "POST", WEBHOOKS_URL) == []
    assert _coordinator(entry).mode == MODE_WEBHOOK


async def test_unloaded_manager_does_nothing(hass, webhook_entry, mock_trello):
    """I3: a health check still running after unload must not re-register handlers or touch state."""
    manager = webhook_entry.runtime_data.webhooks
    coordinator = _coordinator(webhook_entry)
    state = dict(webhook_entry.data["webhooks"])
    manager.async_unload()
    before = len(calls(mock_trello, "GET", f"{WEBHOOKS_URL}/w1"))
    await manager.async_ensure(coordinator)
    assert manager._by_webhook == {}
    assert len(calls(mock_trello, "GET", f"{WEBHOOKS_URL}/w1")) == before
    assert dict(webhook_entry.data["webhooks"]) == state


@pytest.mark.parametrize("reloaded", [False, True])
@pytest.mark.parametrize(
    ("create_fails", "delete_fails"), [(True, False), (False, False), (False, True)]
)
async def test_unload_during_webhook_creation(
    hass, webhook_entry, create_fails, delete_fails, reloaded
):
    """No feed poller after a late result; its ids are kept unless a newer manager saved its own."""
    manager = webhook_entry.runtime_data.webhooks
    coordinator = _coordinator(webhook_entry)
    manager._save("b1", None)
    urls = []

    async def create(url, *_args):
        urls.append(url)
        manager.async_unload()
        coordinator.async_stop_feed()  # the other unload callback
        if reloaded:
            manager._save("b1", {"webhook_id": "newer"})
        if create_fails:
            raise HomeAssistantError("late")
        return {"id": "w9"}

    delete = AsyncMock(side_effect=HomeAssistantError("down") if delete_fails else None)
    with (
        patch.object(manager.client, "create_webhook", create),
        patch.object(manager.client, "delete_webhook", delete),
    ):
        await manager.async_ensure(coordinator)

    assert coordinator._feed_unsub is None
    saved = webhook_entry.data["webhooks"]["b1"]
    if reloaded:
        assert saved == {"webhook_id": "newer"}
    else:
        assert urls[0].endswith(saved["webhook_id"])
        assert saved.get("trello_webhook_id") == ("w9" if delete_fails else None)
    assert delete.await_count == (0 if create_fails else 1)


async def test_failure_reason_is_a_code(hass, setup_credentials, mock_trello, external_url, caplog):
    """I4: Trello's error text (which can quote the callback URL) never reaches logs or diagnostics."""
    entry = make_entry(hass)
    mock_trello.post(
        CREATE_URL,
        status=400,
        body=f"URL ({EXTERNAL}/api/webhook/x) did not return 200",
        repeat=True,
    )
    await _setup(hass, entry, mock_trello)
    assert entry.runtime_data.webhooks.failures == {"b1": "rejected"}
    assert not any(
        "ha.example.org" in r.getMessage() for r in caplog.records if r.levelno >= logging.INFO
    )


async def test_signature_mismatch_falls_back_to_feed(hass, hass_client_no_auth, webhook_entry):
    """I5: if signatures never match, the board must not sit in webhook mode with no events."""
    body = b'{"action": {}}'
    for _ in range(5):
        assert (await _post(hass, hass_client_no_auth, webhook_entry, body, "forged")).status == 401
    coordinator = _coordinator(webhook_entry)
    assert coordinator.mode == MODE_FEED
    assert webhook_entry.runtime_data.webhooks.failures["b1"] == "signature_mismatch"
    await webhook_entry.runtime_data.webhooks.async_ensure(
        coordinator
    )  # health check keeps it on the feed
    assert coordinator.mode == MODE_FEED


async def test_empty_client_secret_refuses_webhooks(
    hass, setup_credentials, mock_trello, external_url
):
    entry = make_entry(hass)
    with patch(f"{CLOUD}.get_url", side_effect=NoURLAvailableError):
        await _setup(hass, entry, mock_trello)
    coordinator = _coordinator(entry)
    manager = WebhookManager(hass, make_entry(hass), entry.runtime_data.client, "")
    await manager.async_ensure(coordinator)
    assert manager.failures == {"b1": "no_client_secret"}
    assert coordinator.mode == MODE_FEED
    assert calls(mock_trello, "POST", WEBHOOKS_URL) == []


async def test_entry_removal_refreshes_expired_token(hass, webhook_entry, mock_trello):
    """I7: async_remove_entry runs after the entry is gone, so OAuth2Session can't persist a refresh."""
    hass.config_entries.async_update_entry(
        webhook_entry,
        data={
            **webhook_entry.data,
            "token": {**webhook_entry.data["token"], "expires_at": time.time() - 10},
        },
    )
    mock_trello.post(
        TOKEN_URL,
        payload={
            "access_token": "fresh",
            "refresh_token": "r2",
            "expires_in": 3600,
            "token_type": "Bearer",
        },
        repeat=True,
    )
    mock_trello.delete(f"{WEBHOOKS_URL}/w1", payload={})
    assert await hass.config_entries.async_unload(webhook_entry.entry_id)
    assert await hass.config_entries.async_remove(webhook_entry.entry_id)
    await hass.async_block_till_done()
    (req,) = calls(mock_trello, "DELETE", f"{WEBHOOKS_URL}/w1")
    assert req.kwargs["headers"]["Authorization"] == "Bearer fresh"


async def test_setup_does_not_wait_for_webhooks(hass, setup_credentials, mock_trello):
    """Webhook setup (cloudhook + Trello HEAD check per board) runs after setup returns."""
    import asyncio

    entry = make_entry(hass)
    mock_trello.get(BOARD_URL, payload=board(), repeat=True)
    mock_trello.get(actions_url("b1"), payload=[], repeat=True)
    release = asyncio.Event()

    async def slow_setup(self, coordinators):
        await release.wait()

    with patch(f"{CLOUD}.WebhookManager.async_setup", slow_setup):
        assert await asyncio.wait_for(hass.config_entries.async_setup(entry.entry_id), 5)
        assert entry.state.name == "LOADED"
        release.set()
        await hass.async_block_till_done()


async def test_webhook_api_401_starts_reauth(hass, setup_credentials, mock_trello, external_url):
    entry = make_entry(hass)
    mock_trello.post(CREATE_URL, status=401, body="invalid token", repeat=True)
    await _setup(hass, entry, mock_trello)
    assert [f["context"]["source"] for f in hass.config_entries.flow.async_progress()] == ["reauth"]


async def test_cloudhook_delivery_mock_request(hass, webhook_entry):
    """Nabu Casa delivers cloudhooks as HA's MockRequest (no .read()); non-ASCII bodies must verify too."""
    from homeassistant.util.aiohttp import MockRequest

    body = json.dumps(
        {"action": action("a1", "commentCard", card=CARD, list=ALEX_LIST, text="On it 🚀")},
        ensure_ascii=False,
    ).encode("utf-8")
    state = webhook_entry.data["webhooks"]["b1"]
    sig = signature(CLIENT_SECRET, body, state["callback_url"])
    request = MockRequest(
        content=body, mock_source="cloudhook", method="POST", headers={"X-Trello-Webhook": sig}
    )
    response = await webhook_entry.runtime_data.webhooks._async_handle(
        hass, state["webhook_id"], request
    )
    assert response.status == 200
    await hass.async_block_till_done()
    attrs = hass.states.get("event.household_activity").attributes
    assert attrs["event_type"] == "comment_added"
    assert attrs["comment"] == "On it 🚀"


def _assert_quiet(caplog, webhook_id):
    """No traceback, and the webhook id (a capability) stays out of the log."""
    assert [r.getMessage() for r in caplog.records if r.exc_info] == []
    # HA core logs every request path at DEBUG/INFO; only our own lines and real warnings count here.
    lines = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING or r.name.startswith("custom_components.trello_todo")
    ]
    assert webhook_id not in "\n".join(lines)


async def test_non_ascii_signature_is_401(hass, hass_client_no_auth, webhook_entry, caplog):
    caplog.clear()
    resp = await _post(hass, hass_client_no_auth, webhook_entry, b"{}", "é")
    _assert_quiet(caplog, webhook_entry.data["webhooks"]["b1"]["webhook_id"])
    assert resp.status == 401
    assert webhook_entry.runtime_data.webhooks.bad_signatures == 1


@pytest.mark.parametrize(
    ("body", "content_type"),
    [(b"\xff\xfe", "application/json"), (b"{}", "application/json; charset=no-such-codec")],
)
async def test_undecodable_body_is_400(
    hass, hass_client_no_auth, webhook_entry, caplog, body, content_type
):
    webhook_id = webhook_entry.data["webhooks"]["b1"]["webhook_id"]
    client = await hass_client_no_auth()
    caplog.clear()
    resp = await client.post(
        f"/api/webhook/{webhook_id}", data=body, headers={"Content-Type": content_type}
    )
    _assert_quiet(caplog, webhook_id)
    assert resp.status == 400


@pytest.mark.parametrize(
    ("encoding", "body"), [("gzip", b"notgzip"), ("deflate", b"\xff\xff\xff\xff")]
)
async def test_body_that_does_not_decompress_is_400(
    hass, hass_client_no_auth, webhook_entry, caplog, encoding, body
):
    webhook_id = webhook_entry.data["webhooks"]["b1"]["webhook_id"]
    client = await hass_client_no_auth()
    caplog.clear()
    resp = await client.post(
        f"/api/webhook/{webhook_id}", data=body, headers={"Content-Encoding": encoding}
    )
    assert resp.status == 400
    # aiohttp logs its own traceback, without the id, when it drains such a body after our answer.
    caplog.handler.records = [r for r in caplog.records if r.name != "aiohttp.server"]
    _assert_quiet(caplog, webhook_id)


async def test_signed_body_nested_too_deeply_is_400(
    hass, hass_client_no_auth, webhook_entry, caplog
):
    stored = webhook_entry.data["webhooks"]["b1"]
    body = b"[" * 100_000
    client = await hass_client_no_auth()
    caplog.clear()
    resp = await client.post(
        f"/api/webhook/{stored['webhook_id']}",
        data=body,
        headers={"X-Trello-Webhook": signature(CLIENT_SECRET, body, stored["callback_url"])},
    )
    _assert_quiet(caplog, stored["webhook_id"])
    assert resp.status == 400


async def test_callback_url_not_in_debug_log(
    hass, setup_credentials, mock_trello, external_url, caplog
):
    """Trello's error text can quote the callback URL; debug logs get pasted into public issues."""
    caplog.set_level(logging.DEBUG, logger="custom_components.trello_todo")
    entry = make_entry(hass)
    _store(hass, entry, f"{EXTERNAL}/api/webhook/hid")
    text = f"URL ({EXTERNAL}/api/webhook/hid) did not return 200"
    mock_trello.get(f"{WEBHOOKS_URL}/w1", status=400, body=text)  # health check
    mock_trello.get(f"{WEBHOOKS_URL}/w1", status=404)  # gone: delete it, create a new one
    mock_trello.delete(f"{WEBHOOKS_URL}/w1", status=400, body=text)
    mock_trello.post(CREATE_URL, status=400, body=text)
    await _setup(hass, entry, mock_trello)
    await entry.runtime_data.webhooks.async_ensure(_coordinator(entry))
    assert len(calls(mock_trello, "POST", WEBHOOKS_URL)) == 1
    logged = [
        r.getMessage() for r in caplog.records if r.name.startswith("custom_components.trello_todo")
    ]
    assert "/api/webhook/" not in "\n".join(logged)
    assert sum("rejected" in m and "Trello webhook" in m for m in logged) >= 3


async def test_entry_removal_deletes_retired_cloudhooks(hass, webhook_entry, mock_trello):
    """Once the account is gone nothing answers 410 for a retired id, so its cloudhook must go too."""
    hass.config_entries.async_update_entry(
        webhook_entry, data={**webhook_entry.data, "webhooks": {}, "retired_webhooks": ["old"]}
    )
    with patch(f"{CLOUD}._delete_cloudhook", AsyncMock()) as delete:
        assert await hass.config_entries.async_remove(webhook_entry.entry_id)
        await hass.async_block_till_done()
    assert [c.args[1] for c in delete.await_args_list] == ["old"]


async def test_retired_cloudhook_error_does_not_skip_removal_cleanup(
    hass, webhook_entry, mock_trello
):
    """A closing Nabu Casa connection must not leave the account's Trello webhooks behind."""
    hass.config_entries.async_update_entry(
        webhook_entry, data={**webhook_entry.data, "retired_webhooks": ["old"]}
    )
    mock_trello.delete(f"{WEBHOOKS_URL}/w1", payload={})
    with patch(f"{CLOUD}._delete_cloudhook", AsyncMock(side_effect=ClientConnectionResetError)):
        assert await hass.config_entries.async_remove(webhook_entry.entry_id)
        await hass.async_block_till_done()
    assert calls(mock_trello, "DELETE", f"{WEBHOOKS_URL}/w1")
