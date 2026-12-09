"""Userbot owner authentication using the OWNER_ID filter."""

from __future__ import annotations


def resolve_owner_id(configured_owner_id: int | None, self_id: int) -> int:
    """Use the configured OWNER_ID or the signed-in account's ID."""
    if configured_owner_id is not None:
        return configured_owner_id
    return self_id


def is_owner(sender_id: int | None, owner_id: int) -> bool:
    """Check whether the message came from the account owner."""
    return sender_id is not None and sender_id == owner_id
