"""Autentikasi pemilik userbot (filter OWNER_ID)."""

from __future__ import annotations


def resolve_owner_id(configured_owner_id: int | None, self_id: int) -> int:
    """Tentukan ID pemilik: OWNER_ID dari config atau ID akun yang login."""
    if configured_owner_id is not None:
        return configured_owner_id
    return self_id


def is_owner(sender_id: int | None, owner_id: int) -> bool:
    """Pastikan pesan berasal dari pemilik akun."""
    return sender_id is not None and sender_id == owner_id
