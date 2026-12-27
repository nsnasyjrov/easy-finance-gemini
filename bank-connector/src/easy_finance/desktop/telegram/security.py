"""Pure update identity gates shared by command and callback handlers."""

from __future__ import annotations


def may_claim_pairing(
    *, chat_type: str, chat_id: int | None, user_id: int | None, sender_chat_id: int | None = None,
) -> bool:
    return (
        chat_type == "private"
        and _valid_user_id(chat_id)
        and _valid_user_id(user_id)
        and chat_id == user_id
        and sender_chat_id is None
    )


def owner_is_authorized(
    *,
    chat_type: str,
    chat_id: int | None,
    user_id: int | None,
    owner_id: int | None,
    sender_chat_id: int | None = None,
) -> bool:
    return (
        _valid_user_id(owner_id)
        and may_claim_pairing(
            chat_type=chat_type,
            chat_id=chat_id,
            user_id=user_id,
            sender_chat_id=sender_chat_id,
        )
        and user_id == owner_id
    )


def _valid_user_id(value: int | None) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0
