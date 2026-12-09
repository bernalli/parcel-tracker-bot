from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from parcel_tracker.bot import parcel_commands


@pytest.mark.asyncio
async def test_pending_rename_consumes_next_message() -> None:
    repo = AsyncMock()
    repo.rename.return_value = True
    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=10),
        message=SimpleNamespace(text="My new name", reply_text=reply),
    )
    context = SimpleNamespace(
        args=[],
        bot_data={"parcel_repo": repo},
        user_data={"pending": {"action": "rename", "tn": "TN1"}},
    )
    await parcel_commands.handle_message(update, context)  # type: ignore[arg-type]
    repo.rename.assert_awaited_once_with("TN1", user_id=10, name="My new name")
    assert "pending" not in context.user_data  # state cleared


@pytest.mark.asyncio
async def test_pending_revoke_consumes_and_removes() -> None:
    user_repo = AsyncMock()
    user_repo.remove_user.return_value = True
    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=10),
        message=SimpleNamespace(text="123", reply_text=reply),
    )
    context = SimpleNamespace(
        args=[],
        bot_data={"parcel_repo": AsyncMock(), "user_repo": user_repo},
        user_data={"pending": {"action": "revoke"}},
    )
    await parcel_commands.handle_message(update, context)  # type: ignore[arg-type]
    user_repo.remove_user.assert_awaited_once_with(123)
    assert "pending" not in context.user_data  # state cleared
    reply.assert_awaited()


@pytest.mark.asyncio
async def test_no_pending_falls_through_to_autoadd() -> None:
    repo = AsyncMock()
    repo.create.return_value = object()
    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=10),
        message=SimpleNamespace(text="1Z999AA10123456784", reply_text=reply),
    )
    context = SimpleNamespace(
        args=[], bot_data={"parcel_repo": repo, "detector": None}, user_data={}
    )
    await parcel_commands.handle_message(update, context)  # type: ignore[arg-type]
    repo.create.assert_awaited()  # auto-add path still works


@pytest.mark.asyncio
async def test_pending_name_consumes_next_message_as_name() -> None:
    repo = AsyncMock()
    repo.rename.return_value = True
    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=10),
        message=SimpleNamespace(text="iPhone 15 Pro", reply_text=reply),
    )
    context = SimpleNamespace(
        args=[],
        bot_data={"parcel_repo": repo, "detector": None},
        user_data={"pending": {"action": "name", "tn": "TN1"}},
    )
    await parcel_commands.handle_message(update, context)  # type: ignore[arg-type]
    repo.rename.assert_awaited_once_with("TN1", user_id=10, name="iPhone 15 Pro")
    assert "pending" not in context.user_data


@pytest.mark.asyncio
async def test_pending_name_tracking_like_falls_through_to_autoadd() -> None:
    repo = AsyncMock()
    repo.create.return_value = object()
    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=10),
        message=SimpleNamespace(text="RR123456785IT", reply_text=reply),
    )
    context = SimpleNamespace(
        args=[],
        bot_data={"parcel_repo": repo, "detector": None},
        user_data={"pending": {"action": "name", "tn": "TN1"}},
    )
    await parcel_commands.handle_message(update, context)  # type: ignore[arg-type]
    repo.rename.assert_not_awaited()  # NOT consumed as a name
    repo.create.assert_awaited()  # treated as a new parcel
    # the new auto-add (nameless) replaced the pending action with its own
    assert context.user_data["pending"] | {"at": None} == {
        "at": None,
        "action": "name",
        "tn": "RR123456785IT",
    }


@pytest.mark.asyncio
async def test_pending_name_truncates_to_64() -> None:
    repo = AsyncMock()
    repo.rename.return_value = True
    reply = AsyncMock()
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=10),
        message=SimpleNamespace(text="y" * 200, reply_text=reply),
    )
    context = SimpleNamespace(
        args=[],
        bot_data={"parcel_repo": repo, "detector": None},
        user_data={"pending": {"action": "name", "tn": "TN1"}},
    )
    await parcel_commands.handle_message(update, context)  # type: ignore[arg-type]
    assert len(repo.rename.await_args.kwargs["name"]) == 64


@pytest.mark.asyncio
async def test_pending_scoped_to_chat_id_and_clears_across_chats() -> None:
    from parcel_tracker.bot.pending import pop_pending, set_pending

    repo = AsyncMock()
    repo.rename.return_value = True
    reply = AsyncMock()
    context = SimpleNamespace(
        args=[],
        bot_data={"parcel_repo": repo, "detector": None},
        user_data={},
    )
    set_pending(context, "name", chat_id=111, tn="TN1")
    # Same user sending a message in another chat must not consume the prompt from chat 111
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=10),
        message=SimpleNamespace(text="Gift", chat_id=222, reply_text=reply),
    )
    await parcel_commands.handle_message(update, context)  # type: ignore[arg-type]
    repo.rename.assert_not_awaited()
    assert pop_pending(context, chat_id=111) is None


@pytest.mark.asyncio
async def test_command_clears_pending_state() -> None:
    from parcel_tracker.bot.handlers import _clear_pending_on_command_or_doc
    from parcel_tracker.bot.pending import set_pending

    context = SimpleNamespace(user_data={})
    set_pending(context, "name", chat_id=111, tn="TN1")
    update = SimpleNamespace(message=SimpleNamespace(text="/help"))
    await _clear_pending_on_command_or_doc(update, context)  # type: ignore[arg-type]
    assert "pending" not in context.user_data
    assert "pending_chat_id" not in context.user_data


@pytest.mark.asyncio
async def test_pending_control_char_name_rearms_prompt() -> None:
    repo = AsyncMock()
    repo.rename.return_value = True
    context = SimpleNamespace(
        args=[],
        bot_data={"parcel_repo": repo, "detector": None},
        user_data={"pending": {"action": "rename", "tn": "TN1"}, "pending_chat_id": 111},
    )
    bad = SimpleNamespace(
        effective_user=SimpleNamespace(id=10),
        message=SimpleNamespace(text="\x00\n\x07", chat_id=111, reply_text=AsyncMock()),
    )
    await parcel_commands.handle_message(bad, context)  # type: ignore[arg-type]
    repo.rename.assert_not_awaited()
    assert context.user_data["pending"]["action"] == "rename"

    good = SimpleNamespace(
        effective_user=SimpleNamespace(id=10),
        message=SimpleNamespace(text="Camera", chat_id=111, reply_text=AsyncMock()),
    )
    await parcel_commands.handle_message(good, context)  # type: ignore[arg-type]
    repo.rename.assert_awaited_once_with("TN1", user_id=10, name="Camera")
