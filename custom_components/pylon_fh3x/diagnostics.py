"""Diagnostics download for the Pylontech Force H3X integration.

A snapshot of what the integration knows right now plus its last warnings.
Nothing is read from the H3X for this. The host address and every serial
number are left out, also where they appear inside a log message.
"""
from __future__ import annotations

import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from .const import CONF_HOST, CONF_SERIAL, CONF_UNIQUE_ID_BASE, DOMAIN

REDACTED = "**REDACTED**"
# Entry data fields that identify the installation.
REDACT_ENTRY_KEYS = {CONF_HOST, CONF_SERIAL, CONF_UNIQUE_ID_BASE}


def _is_serial_key(key: Any) -> bool:
    return isinstance(key, str) and "serial" in key.lower()


def _secrets(entry: ConfigEntry, coordinator: Any) -> set[str]:
    """Every host address and serial number that must not leave the house."""
    found = {
        entry.data.get(CONF_HOST),
        entry.data.get(CONF_UNIQUE_ID_BASE),
        entry.data.get(CONF_SERIAL),
        getattr(coordinator, "host", None),
    }
    guard = getattr(coordinator, "identity_guard", None)
    if guard is not None:
        found.update({guard.expected, guard.mismatch, getattr(guard, "_candidate", None)})
    for source in (getattr(coordinator, "device_identity", None), getattr(coordinator, "data", None)):
        if isinstance(source, dict):
            found.update(value for key, value in source.items() if _is_serial_key(key))
    return {value for value in found if isinstance(value, str) and len(value) >= 3}


def _redact(value: Any, secrets: set[str]) -> Any:
    """Redact serial number fields and any known secret inside strings."""
    if isinstance(value, dict):
        return {
            key: REDACTED if _is_serial_key(key) and isinstance(item, str) and item
            else _redact(item, secrets)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return [_redact(item, secrets) for item in value]
    if isinstance(value, str):
        for secret in sorted(secrets, key=len, reverse=True):
            value = value.replace(secret, REDACTED)
        return value
    return value


def _optional_blocks(coordinator: Any) -> dict[str, dict[str, Any]]:
    """State of each optional block that has been tried at least once."""
    now = time.monotonic()
    failures = getattr(coordinator, "_optional_failures", {})
    disabled = getattr(coordinator, "_optional_disabled", set())
    paused = getattr(coordinator, "_optional_paused", set())
    next_read = getattr(coordinator, "_optional_next_read", {})
    blocks = {}
    for address in sorted(set(failures) | set(disabled) | set(next_read)):
        due = next_read.get(address)
        if address in disabled:
            state = "switched off (not supported by this firmware)"
        elif address in paused:
            state = "paused (no answer)"
        elif failures.get(address):
            state = "refused, will be tried again"
        else:
            state = "active"
        blocks[f"{address} (0x{address:04X})"] = {
            "state": state,
            "failures_in_a_row": failures.get(address, 0),
            "next_read_in_s": None if due is None else max(0, round(due - now)),
        }
    return blocks


def _identity_check(coordinator: Any) -> dict[str, Any]:
    guard = getattr(coordinator, "identity_guard", None)
    if guard is None:
        return {}
    if guard.mismatch is not None:
        state = "another H3X answers"
    elif guard.expected is None:
        state = "learning the serial number"
    elif getattr(guard, "_candidate", None) is not None:
        state = "one deviating reading, waiting for confirmation"
    else:
        state = "confirmed"
    return {
        "state": state,
        "serial_number_stored": guard.expected is not None,
        "writes_blocked": guard.writes_blocked,
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return the diagnostics for one config entry."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    integration = await async_get_integration(hass, DOMAIN)
    secrets = _secrets(entry, coordinator)

    result: dict[str, Any] = {
        "integration_version": str(integration.version),
        "entry": {
            "title": entry.title,
            "data": {
                key: REDACTED if key in REDACT_ENTRY_KEYS else value
                for key, value in entry.data.items()
            },
            "options": dict(entry.options),
        },
    }
    if coordinator is None:
        result["note"] = "The integration is not loaded."
        return _redact(result, secrets)

    interval = getattr(coordinator, "update_interval", None)
    warnings = getattr(coordinator, "recent_warnings", None)
    result.update(
        {
            "device": dict(getattr(coordinator, "device_identity", {}) or {}),
            "connection": {
                "last_update_success": getattr(coordinator, "last_update_success", None),
                "poll_interval_s": None if interval is None else interval.total_seconds(),
                "failed_polls_in_a_row": getattr(coordinator, "_bad_polls", None),
                "single_block_read": getattr(coordinator, "use_single_block_read", None),
            },
            "serial_number_check": _identity_check(coordinator),
            "optional_blocks": _optional_blocks(coordinator),
            "battery": {
                "extended_statistics": getattr(coordinator, "battery_details", None),
                "modules": getattr(coordinator, "_bms_module_count", None),
                "cells": getattr(coordinator, "_bms_cell_count", None),
            },
            "recent_warnings": {
                "rejected_values": list(getattr(warnings, "rejected_values", [])),
                "other": list(getattr(warnings, "other", [])),
            },
            "data": dict(getattr(coordinator, "data", None) or {}),
        }
    )
    return _redact(result, secrets)
