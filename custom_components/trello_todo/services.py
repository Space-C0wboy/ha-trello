"""Trello actions for automations: create, copy, move, archive/restore, due, comments, labels, members, checklists."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from functools import wraps
from typing import Any

import voluptuous as vol
from aiohttp import ClientError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .api import (
    TrelloAccessError,
    TrelloAuthError,
    TrelloBoard,
    TrelloClient,
    TrelloError,
    reason_code,
)
from .const import DOMAIN
from .coordinator import TrelloBoardCoordinator
from .resolve import (
    ResolveError,
    find_card_in_list,
    parse_card_ref,
    resolve_board,
    resolve_label,
    resolve_list,
    resolve_member,
)
from .todo import due_to_trello

POSITIONS = ["top", "bottom"]
KEEP = ["all", "checklists", "labels", "members", "due", "none"]

# One entity, also accepted as a one-item list (what YAML `target: {entity_id: ...}` becomes).
SINGLE_ENTITY = vol.All(cv.entity_ids, vol.Length(min=1, max=1), lambda ids: ids[0])

CARD_REF = {
    vol.Optional("card"): cv.string,
    vol.Optional("entity_id"): SINGLE_ENTITY,
    vol.Optional("card_name"): cv.string,
}


def _one_card_ref(data: dict[str, Any]) -> dict[str, Any]:
    by_card = bool(data.get("card"))
    by_entity = bool(data.get("entity_id")) or bool(data.get("card_name"))
    if by_card == by_entity:
        raise vol.Invalid("Give either `card`, or `entity_id` together with `card_name`")
    if by_entity and not (data.get("entity_id") and data.get("card_name")):
        raise vol.Invalid("`entity_id` and `card_name` go together")
    return data


def _card_schema(extra: dict[Any, Any]) -> vol.Schema:
    return vol.Schema(vol.All({**CARD_REF, **extra}, _one_card_ref))


@dataclass
class CardTarget:
    coordinator: TrelloBoardCoordinator
    card_id: str
    list_id: str
    name: str
    url: str


# -- lookups -----------------------------------------------------------------------------------------
def _boards(hass: HomeAssistant) -> dict[str, TrelloBoardCoordinator]:
    boards: dict[str, TrelloBoardCoordinator] = {}
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        for coordinator in entry.runtime_data.boards.values():
            boards[coordinator.board_id] = coordinator
    return boards


def _with_data(coordinator: TrelloBoardCoordinator) -> TrelloBoardCoordinator:
    if coordinator.data is None:
        raise ResolveError("board_unavailable", board=coordinator.board_title)
    return coordinator


def _board_target(
    hass: HomeAssistant, value: str | None, default: TrelloBoardCoordinator | None
) -> TrelloBoardCoordinator:
    boards = _boards(hass)
    if value:
        board_id = resolve_board({bid: c.board_title for bid, c in boards.items()}, value)
        return _with_data(boards[board_id])
    if default is not None:
        return _with_data(default)
    if len(boards) == 1:
        return _with_data(next(iter(boards.values())))
    raise ResolveError("board_required")


def _todo_list(hass: HomeAssistant, entity_id: str) -> tuple[TrelloBoardCoordinator, str]:
    """A Trello to-do entity → (its board's coordinator, its list id)."""
    reg = er.async_get(hass).async_get(entity_id)
    if reg is None or reg.platform != DOMAIN or reg.domain != "todo":
        raise ResolveError("not_a_trello_list", entity_id=entity_id)
    entry = hass.config_entries.async_get_entry(reg.config_entry_id or "")
    if entry is None or entry.state is not ConfigEntryState.LOADED:
        raise ResolveError("not_a_trello_list", entity_id=entity_id)
    coordinator = entry.runtime_data.boards.get(reg.config_subentry_id)
    if coordinator is None:
        raise ResolveError("not_a_trello_list", entity_id=entity_id)
    return _with_data(coordinator), reg.unique_id


async def _resolve_card(hass: HomeAssistant, data: dict[str, Any]) -> CardTarget:
    if data.get("card"):
        ref = parse_card_ref(data["card"])
        boards = _boards(hass)
        accounts = {id(c.client): c for c in boards.values()}  # one client per Trello account
        failed: tuple[TrelloBoardCoordinator, Exception] | None = None
        for coordinator in accounts.values():
            try:
                raw = await coordinator.client.get_card(ref)
            except TrelloAccessError:
                continue
            except (TrelloError, ClientError, HomeAssistantError) as err:
                # 400 is Trello's "invalid id" (a typo). Anything else must not hide another account's card.
                if not (isinstance(err, TrelloError) and err.status == 400):
                    failed = failed or (coordinator, err)
                continue
            target = boards.get(raw.get("idBoard", ""))
            if target is None:
                raise ResolveError("card_board_not_configured", card=data["card"])
            return CardTarget(
                _with_data(target),
                raw["id"],
                raw.get("idList", ""),
                raw.get("name") or "",
                raw.get("shortUrl") or "",
            )
        if failed:
            _raise_api(hass, *failed)
        raise ResolveError("card_not_found", card=data["card"])
    coordinator, list_id = _todo_list(hass, data["entity_id"])
    try:
        card = find_card_in_list(coordinator.data.cards.get(list_id, []), data["card_name"])
    except ResolveError as err:
        if err.key != "card_not_found":
            raise
        # A card created or moved moments ago may not be cached yet (refreshes are debounced): look once more.
        await coordinator.async_refresh()
        card = find_card_in_list(
            _with_data(coordinator).data.cards.get(list_id, []), data["card_name"]
        )
    return CardTarget(coordinator, card.id, card.list_id, card.name, card.url)


# -- calls, errors, responses -------------------------------------------------------------------------
def _raise_api(hass: HomeAssistant, coordinator: TrelloBoardCoordinator, err: Exception) -> None:
    if isinstance(err, TrelloAuthError):
        coordinator.config_entry.async_start_reauth(hass)
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="auth_failed") from err
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="api_error",
        translation_placeholders={"error": reason_code(err)},
    ) from err


async def _api(
    hass: HomeAssistant,
    coordinator: TrelloBoardCoordinator,
    call: Callable[[TrelloClient], Awaitable[Any]],
    *,
    card: str = "",
) -> Any:
    """Run one Trello call and map its errors."""
    try:
        return await call(coordinator.client)
    except TrelloError as err:
        if isinstance(err, TrelloAccessError):
            # The card, or the list/label/member/board the call refers to, is gone or not visible.
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="trello_not_found",
                translation_placeholders={"card": card},
            ) from err
        _raise_api(hass, coordinator, err)
    except (ClientError, HomeAssistantError) as err:  # a failed token refresh
        _raise_api(hass, coordinator, err)


def _info(coordinator: TrelloBoardCoordinator, raw: dict[str, Any], **extra: Any) -> dict[str, Any]:
    board = coordinator.data
    list_id = raw.get("idList") or ""
    return {
        "card_id": raw.get("id"),
        "card_url": raw.get("shortUrl") or raw.get("url"),
        "card_name": raw.get("name"),
        "list_id": list_id,
        "list_name": board.lists.get(list_id) if board else None,
        "board_id": coordinator.board_id,
        "board_name": coordinator.board_title,
        **extra,
    }


def _target_info(target: CardTarget, **extra: Any) -> dict[str, Any]:
    return _info(
        target.coordinator,
        {
            "id": target.card_id,
            "shortUrl": target.url,
            "name": target.name,
            "idList": target.list_id,
        },
        **extra,
    )


Result = tuple[dict[str, Any], list[TrelloBoardCoordinator]]


def _handler(
    fn: Callable[[ServiceCall], Awaitable[Result]],
) -> Callable[[ServiceCall], Awaitable[ServiceResponse]]:
    @wraps(fn)
    async def wrapper(call: ServiceCall) -> ServiceResponse:
        try:
            info, touched = await fn(call)
        except ResolveError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key=err.key,
                translation_placeholders=err.placeholders,
            ) from err
        for coordinator in dict.fromkeys(touched):  # dedupe, keep order
            await coordinator.async_request_refresh()
        return info if call.return_response else None

    return wrapper


def _resolve_names(
    resolve: Callable[[TrelloBoard, str], str], board: TrelloBoard, values: list[str]
) -> list[str]:
    """Label/member inputs: a list, comma-separated text, or both; blank rows from the UI are ignored.

    An entry is split on commas only if it isn't a name itself ("Food, drink").
    """
    ids: list[str] = []
    for value in (v.strip() for v in values):
        if not value:
            continue
        try:
            ids.append(resolve(board, value))
        except ResolveError as err:
            if "," not in value or not err.key.endswith("_not_found"):
                raise
            ids.extend(resolve(board, part.strip()) for part in value.split(",") if part.strip())
    return ids


def _due(value: Any) -> str | None:
    """Date → local midnight; naive datetime → local time; empty → clear."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        return due_to_trello(value)
    else:
        text = str(value).strip()
        if len(text) == 10 and (day := dt_util.parse_date(text)) is not None:
            return due_to_trello(day)
        try:
            parsed = dt_util.parse_datetime(text)
        except ValueError:  # well formed, but no such date: "2026-02-30 09:15"
            parsed = None
        if parsed is None:
            raise ResolveError("invalid_due", value=text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.get_default_time_zone())
    return due_to_trello(parsed)


# -- card actions -------------------------------------------------------------------------------------
CREATE_SCHEMA = vol.Schema(
    {
        vol.Optional("entity_id"): SINGLE_ENTITY,
        vol.Optional("board"): cv.string,
        vol.Optional("list"): cv.string,
        vol.Required("name"): cv.string,
        vol.Optional("description"): cv.string,
        vol.Optional("due"): vol.Any(None, cv.string),
        vol.Optional("labels"): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("members"): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("position", default="bottom"): vol.In(POSITIONS),
    }
)


@_handler
async def _create_card(call: ServiceCall) -> Result:
    hass, data = call.hass, call.data
    if data.get("entity_id"):
        if data.get("list") or data.get("board"):
            raise ResolveError("create_target_conflict")
        coordinator, list_id = _todo_list(hass, data["entity_id"])
    else:
        if not data.get("list"):
            raise ResolveError("list_required")
        coordinator = _board_target(hass, data.get("board"), None)
        list_id = resolve_list(coordinator.data, data["list"])
    board = coordinator.data
    fields: dict[str, Any] = {"idList": list_id, "name": data["name"], "pos": data["position"]}
    if data.get("description"):
        fields["desc"] = data["description"]
    if (due := _due(data.get("due"))) is not None:
        fields["due"] = due
    if labels := _resolve_names(resolve_label, board, data.get("labels") or []):
        fields["idLabels"] = ",".join(labels)
    if members := _resolve_names(resolve_member, board, data.get("members") or []):
        fields["idMembers"] = ",".join(members)
    raw = await _api(hass, coordinator, lambda client: client.create_card(fields))
    return _info(coordinator, raw), [coordinator]


COPY_SCHEMA = _card_schema(
    {
        vol.Required("list"): cv.string,
        vol.Optional("board"): cv.string,
        vol.Optional("name"): cv.string,
        vol.Optional("keep", default="all"): vol.In(KEEP),
        vol.Optional("position", default="bottom"): vol.In(POSITIONS),
    }
)


@_handler
async def _copy_card(call: ServiceCall) -> Result:
    hass, data = call.hass, call.data
    target = await _resolve_card(hass, data)
    dest = _board_target(hass, data.get("board"), target.coordinator)
    fields: dict[str, Any] = {
        "idList": resolve_list(dest.data, data["list"]),
        "idCardSource": target.card_id,
        "keepFromSource": {"all": "all", "none": ""}.get(data["keep"], data["keep"]),
        "pos": data["position"],
    }
    if data.get("name"):
        fields["name"] = data["name"]
    raw = await _api(hass, dest, lambda client: client.create_card(fields), card=target.card_id)
    return _info(dest, raw), [dest]


MOVE_SCHEMA = _card_schema(
    {
        vol.Required("list"): cv.string,
        vol.Optional("board"): cv.string,
        vol.Optional("position", default="top"): vol.In(POSITIONS),
    }
)


@_handler
async def _move_card(call: ServiceCall) -> Result:
    hass, data = call.hass, call.data
    target = await _resolve_card(hass, data)
    dest = _board_target(hass, data.get("board"), target.coordinator)
    fields: dict[str, Any] = {
        "idList": resolve_list(dest.data, data["list"]),
        "pos": data["position"],
    }
    if dest.board_id != target.coordinator.board_id:
        fields["idBoard"] = dest.board_id
    raw = await _api(
        hass,
        target.coordinator,
        lambda client: client.update_card(target.card_id, fields),
        card=target.card_id,
    )
    return _info(dest, raw), [target.coordinator, dest]


CARD_ONLY_SCHEMA = _card_schema({})
RESTORE_SCHEMA = vol.Schema({vol.Required("card"): cv.string})


def _closed_handler(closed: bool) -> Callable[[ServiceCall], Awaitable[ServiceResponse]]:
    @_handler
    async def handle(call: ServiceCall) -> Result:
        target = await _resolve_card(call.hass, call.data)
        raw = await _api(
            call.hass,
            target.coordinator,
            lambda client: client.update_card(target.card_id, {"closed": closed}),
            card=target.card_id,
        )
        return _info(target.coordinator, raw), [target.coordinator]

    return handle


SET_DUE_SCHEMA = _card_schema(
    {vol.Optional("due"): vol.Any(None, cv.string), vol.Optional("due_complete"): cv.boolean}
)


@_handler
async def _set_due(call: ServiceCall) -> Result:
    hass, data = call.hass, call.data
    if "due" not in data and "due_complete" not in data:
        raise ResolveError("due_required")
    target = await _resolve_card(hass, data)
    fields: dict[str, Any] = {}
    if "due" in data:
        fields["due"] = _due(data["due"])
    if "due_complete" in data:
        fields["dueComplete"] = data["due_complete"]
    raw = await _api(
        hass,
        target.coordinator,
        lambda client: client.update_card(target.card_id, fields),
        card=target.card_id,
    )
    return _info(target.coordinator, raw), [target.coordinator]


COMMENT_SCHEMA = _card_schema({vol.Required("text"): cv.string})


@_handler
async def _add_comment(call: ServiceCall) -> Result:
    target = await _resolve_card(call.hass, call.data)
    raw = await _api(
        call.hass,
        target.coordinator,
        lambda client: client.add_comment(target.card_id, call.data["text"]),
        card=target.card_id,
    )
    return _target_info(target, comment_id=(raw or {}).get("id")), [target.coordinator]


LABEL_SCHEMA = _card_schema({vol.Required("label"): cv.string})
MEMBER_SCHEMA = _card_schema({vol.Required("member"): cv.string})


def _membership_handler(
    field: str, add: bool
) -> Callable[[ServiceCall], Awaitable[ServiceResponse]]:
    """Labels and members. Already as asked (on the card for add, off it for remove) is a success with no write."""

    @_handler
    async def handle(call: ServiceCall) -> Result:
        target = await _resolve_card(call.hass, call.data)
        board = target.coordinator.data
        if field == "label":
            value_id = resolve_label(board, call.data["label"])
            method = "add_label" if add else "remove_label"
        else:
            value_id = resolve_member(board, call.data["member"])
            method = "add_member" if add else "remove_member"
        current = await _api(
            call.hass,
            target.coordinator,
            lambda client: client.get_card(target.card_id, "idLabels,idMembers"),
            card=target.card_id,
        )
        on_card = value_id in (
            (current or {}).get("idLabels" if field == "label" else "idMembers") or []
        )
        if on_card == add:
            return _target_info(target), []
        await _api(
            call.hass,
            target.coordinator,
            lambda client: getattr(client, method)(target.card_id, value_id),
            card=target.card_id,
        )
        return _target_info(target), [target.coordinator]

    return handle


ADD_ITEM_SCHEMA = _card_schema(
    {vol.Required("item"): cv.string, vol.Optional("checklist", default="Checklist"): cv.string}
)
SET_ITEM_SCHEMA = _card_schema(
    {
        vol.Required("item"): cv.string,
        vol.Required("checked"): cv.boolean,
        vol.Optional("checklist"): cv.string,
    }
)


def _named(items: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    wanted = name.strip().casefold()
    return [i for i in items if (i.get("name") or "").casefold() == wanted]


@_handler
async def _add_checklist_item(call: ServiceCall) -> Result:
    hass, data = call.hass, call.data
    target = await _resolve_card(hass, data)
    card_id = target.card_id
    checklists = await _api(
        hass, target.coordinator, lambda client: client.get_checklists(card_id), card=card_id
    )
    found = _named(checklists or [], data["checklist"])
    if len(found) > 1:
        raise ResolveError("checklist_ambiguous", value=data["checklist"])
    checklist = (
        found[0]
        if found
        else await _api(
            hass,
            target.coordinator,
            lambda client: client.create_checklist(card_id, data["checklist"]),
            card=card_id,
        )
    )
    item = await _api(
        hass,
        target.coordinator,
        lambda client: client.add_check_item(checklist["id"], data["item"]),
        card=card_id,
    )
    return _target_info(target, checklist_id=checklist["id"], item_id=(item or {}).get("id")), [
        target.coordinator
    ]


@_handler
async def _set_checklist_item(call: ServiceCall) -> Result:
    hass, data = call.hass, call.data
    target = await _resolve_card(hass, data)
    card_id = target.card_id
    checklists = (
        await _api(
            hass, target.coordinator, lambda client: client.get_checklists(card_id), card=card_id
        )
        or []
    )
    if data.get("checklist"):
        checklists = _named(checklists, data["checklist"])
        if not checklists:
            raise ResolveError("checklist_not_found", value=data["checklist"])
    items = [item for checklist in checklists for item in checklist.get("checkItems") or []]
    matches = [item for item in items if item.get("id") == data["item"]] or _named(
        items, data["item"]
    )
    if not matches:
        raise ResolveError("checklist_item_not_found", value=data["item"])
    if len(matches) > 1:
        raise ResolveError("checklist_item_ambiguous", value=data["item"])
    state = "complete" if data["checked"] else "incomplete"
    await _api(
        hass,
        target.coordinator,
        lambda client: client.set_check_item(card_id, matches[0]["id"], state),
        card=card_id,
    )
    return _target_info(target), [target.coordinator]


# -- registration -------------------------------------------------------------------------------------
SERVICES: dict[str, tuple[Callable[[ServiceCall], Awaitable[ServiceResponse]], vol.Schema]] = {
    "create_card": (_create_card, CREATE_SCHEMA),
    "copy_card": (_copy_card, COPY_SCHEMA),
    "move_card": (_move_card, MOVE_SCHEMA),
    "archive_card": (_closed_handler(True), CARD_ONLY_SCHEMA),
    "restore_card": (_closed_handler(False), RESTORE_SCHEMA),
    "set_due": (_set_due, SET_DUE_SCHEMA),
    "add_comment": (_add_comment, COMMENT_SCHEMA),
    "add_label": (_membership_handler("label", True), LABEL_SCHEMA),
    "remove_label": (_membership_handler("label", False), LABEL_SCHEMA),
    "assign_member": (_membership_handler("member", True), MEMBER_SCHEMA),
    "unassign_member": (_membership_handler("member", False), MEMBER_SCHEMA),
    "add_checklist_item": (_add_checklist_item, ADD_ITEM_SCHEMA),
    "set_checklist_item": (_set_checklist_item, SET_ITEM_SCHEMA),
}


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    for name, (handler, schema) in SERVICES.items():
        hass.services.async_register(
            DOMAIN, name, handler, schema=schema, supports_response=SupportsResponse.OPTIONAL
        )
