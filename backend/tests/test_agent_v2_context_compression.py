import json

import pytest

from agent.v2.conversation import (
    MAX_ACTIVE_VIEW_IMAGES,
    STALE_TURN_THRESHOLD,
    TRUNCATION_MIN_CHARS,
    _apply_token_budget,
    _compress_stale_items,
    _find_user_turn_boundaries,
    _item_to_message,
)
from database import ChatItem


class _NoopSession:
    """Stand-in for AsyncSession — _compress_stale_items only awaits commit()."""

    async def commit(self):
        pass


def _user_turn():
    return ChatItem(item_type="user_message", message_text="go")


def _view_image_result(tool_call_id: str):
    marker = {"__view_image__": True, "path": "/tmp/whatever.png", "detail": "low"}
    return ChatItem(
        item_type="tool_result",
        tool_call_id=tool_call_id,
        tool_result=json.dumps(marker),
    )


def _big_text_result(tool_call_id: str, tool_name: str = "some_tool"):
    return ChatItem(
        item_type="tool_call",
        tool_call_id=tool_call_id,
        tool_name=tool_name,
    ), ChatItem(
        item_type="tool_result",
        tool_call_id=tool_call_id,
        tool_result="x" * (TRUNCATION_MIN_CHARS + 1),
    )


@pytest.mark.asyncio
async def test_stale_view_image_result_gets_placeholdered():
    tool_call, tool_result = _big_text_result("t1")
    view_image_result = _view_image_result("t2")

    items = [tool_call, tool_result, view_image_result]
    # Push both results older than STALE_TURN_THRESHOLD user turns.
    items += [_user_turn() for _ in range(STALE_TURN_THRESHOLD + 1)]

    await _compress_stale_items(items, _NoopSession())

    assert tool_result.tool_result.startswith("[some_tool result:")
    assert view_image_result.tool_result == (
        "[Image shown earlier in this conversation — call view_image again if you need to see it]"
    )


@pytest.mark.asyncio
async def test_only_view_image_results_older_than_the_threshold_are_compressed():
    old_view_image = _view_image_result("old")
    recent_view_image = _view_image_result("recent")

    # STALE_TURN_THRESHOLD + 2 user turns: old_view_image sits before the
    # cutoff (compressed), recent_view_image sits after it (left alone).
    items = (
        [_user_turn(), old_view_image]
        + [_user_turn() for _ in range(STALE_TURN_THRESHOLD)]
        + [recent_view_image]
    )

    await _compress_stale_items(items, _NoopSession())

    assert old_view_image.tool_result == (
        "[Image shown earlier in this conversation — call view_image again if you need to see it]"
    )
    parsed = json.loads(recent_view_image.tool_result)
    assert parsed["__view_image__"] is True


@pytest.mark.asyncio
async def test_view_image_budget_applies_within_one_user_turn():
    images = [_view_image_result(f"image-{i}") for i in range(MAX_ACTIVE_VIEW_IMAGES + 2)]
    items = [_user_turn(), *images]

    await _compress_stale_items(items, _NoopSession())

    for image in images[:-MAX_ACTIVE_VIEW_IMAGES]:
        assert image.tool_result == (
            "[Image shown earlier in this conversation — call view_image again if you need to see it]"
        )
    for image in images[-MAX_ACTIVE_VIEW_IMAGES:]:
        assert json.loads(image.tool_result)["__view_image__"] is True


async def test_background_receipts_do_not_age_the_users_work():
    call, result = _big_text_result("beat", "run_code")
    notices = [
        ChatItem(item_type="user_message", item_metadata=json.dumps({"background_task": None}),
                 message_text="A job completed") for _ in range(8)
    ]
    items = [_user_turn(), call, result, *notices, _user_turn()]
    assert not await _compress_stale_items(items, _NoopSession())
    assert result.tool_result.startswith("xxx")
    assert _find_user_turn_boundaries([_item_to_message(i) for i in items]) == [0, len(items) - 1]


async def test_compressed_batch_keeps_an_exact_recovery_call_and_stops_shrinking():
    call, result = _big_text_result("c", "run_file")
    call.item_metadata = json.dumps({"runtime_job": 1234})
    result.tool_result = "\n".join(f"media_id={i}" for i in range(1023456789, 1023456889))
    items = [call, result] + [_user_turn() for _ in range(STALE_TURN_THRESHOLD + 1)]
    assert await _compress_stale_items(items, _NoopSession())
    saved = result.tool_result
    assert "await stimma.recall(1234)" in saved and "media_id 1023456789" in saved
    assert " more)" in saved and len(saved) <= TRUNCATION_MIN_CHARS
    assert not await _compress_stale_items(items, _NoopSession())
    assert result.tool_result == saved


def test_middle_turns_preserve_corrections_with_media_without_replaying_context():
    messages = [{"role": "system", "content": "system"}, {"role": "user", "content": "Edit a video"}]
    messages.extend([
        _item_to_message(ChatItem(item_type="user_message", message_text="Drop this take.",
                                  item_metadata=json.dumps({"workspace_files": [
                                      {"filename": "a.mp4", "media_id": 41},
                                      {"filename": "b.mp4", "media_id": 42, "deleted": True},
                                  ]}))),
        {"role": "assistant", "content": "redundant output " * 4000},
        {"role": "user", "content": "<stimma-context v=4>Old setup</stimma-context>\nKeep shot 7."
                                    "\n<system-reminder>From a steer</system-reminder>"},
        {"role": "user", "name": "_stimma_context", "content": "Skill contents"},
        {"role": "user", "_stimma_notice": True, "content": "Background receipt"},
        {"role": "user", "content": "Oversized " * 2000},
        *[{"role": "user", "content": f"Next {i}"} for i in range(5)],
    ])
    trimmed = _apply_token_budget(messages, budget=4000)
    text = json.dumps(trimmed)
    assert "Drop this take. [media_id=41]" in text and "42" not in text
    assert text.index("Drop this") < text.index("Keep shot 7") < text.index("Next 0")
    for excluded in ("Old setup", "From a steer", "Background receipt", "Skill contents", "redundant", "Oversized"):
        assert excluded not in text


class TestToolCallArgsSanitized:
    def test_malformed_tool_args_replaced_with_valid_json(self):
        import json
        from types import SimpleNamespace
        from agent.v2.conversation import _item_to_message

        item = SimpleNamespace(
            item_type="tool_call", tool_call_id="abc", tool_name="write_file",
            tool_args='{"file_path": "x.html", "content": "<div>',  # truncated
            message_text=None, item_metadata=None,
        )
        msg = _item_to_message(item)
        args = msg["tool_calls"][0]["function"]["arguments"]
        parsed = json.loads(args)  # must not raise
        assert "_malformed_arguments" in parsed

    def test_valid_tool_args_pass_through(self):
        import json
        from types import SimpleNamespace
        from agent.v2.conversation import _item_to_message

        item = SimpleNamespace(
            item_type="tool_call", tool_call_id="abc", tool_name="write_file",
            tool_args='{"file_path": "x.html"}',
            message_text=None, item_metadata=None,
        )
        msg = _item_to_message(item)
        assert json.loads(msg["tool_calls"][0]["function"]["arguments"]) == {"file_path": "x.html"}


class TestSynthesizeMissingToolResults:
    @staticmethod
    def _assistant_batch(*call_ids):
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": "run_code", "arguments": "{}"}}
                for cid in call_ids
            ],
        }

    @staticmethod
    def _tool_result(call_id):
        return {"role": "tool", "tool_call_id": call_id, "content": "ok"}

    def test_dangling_tool_use_gets_synthetic_result(self):
        from agent.v2.conversation import (
            INTERRUPTED_TOOL_RESULT,
            _synthesize_missing_tool_results,
        )

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "go"},
            self._assistant_batch("t1"),
            {"role": "user", "content": "The user interrupted the current operation."},
        ]
        _synthesize_missing_tool_results(messages)

        assert messages[3] == {
            "role": "tool",
            "tool_call_id": "t1",
            "content": INTERRUPTED_TOOL_RESULT,
        }
        assert messages[4]["role"] == "user"

    def test_partial_batch_fills_only_missing_ids(self):
        from agent.v2.conversation import (
            INTERRUPTED_TOOL_RESULT,
            _synthesize_missing_tool_results,
        )

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "go"},
            self._assistant_batch("t1", "t2", "t3"),
            self._tool_result("t1"),
            {"role": "user", "content": "next"},
        ]
        _synthesize_missing_tool_results(messages)

        synthetic = [m for m in messages if m.get("content") == INTERRUPTED_TOOL_RESULT]
        assert [m["tool_call_id"] for m in synthetic] == ["t2", "t3"]
        # Inserted after the real result, before the next user message.
        assert [m.get("role") for m in messages] == ["system", "user", "assistant", "tool", "tool", "tool", "user"]

    def test_fully_answered_batch_untouched(self):
        from agent.v2.conversation import _synthesize_missing_tool_results

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "go"},
            self._assistant_batch("t1"),
            self._tool_result("t1"),
            {"role": "assistant", "content": "done"},
        ]
        before = [dict(m) for m in messages]
        _synthesize_missing_tool_results(messages)
        assert messages == before

    def test_dangling_batch_at_end_of_conversation(self):
        from agent.v2.conversation import (
            INTERRUPTED_TOOL_RESULT,
            _synthesize_missing_tool_results,
        )

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "go"},
            self._assistant_batch("t1"),
        ]
        _synthesize_missing_tool_results(messages)
        assert messages[-1]["content"] == INTERRUPTED_TOOL_RESULT


class TestOrphanedToolResults:
    """
    A server restart can persist a tool result LATE — after the user has already
    sent the next message. Nothing is missing, so a synthesize-only pass sees a
    valid history, but the stray result matches no preceding call and the
    provider 400s the whole conversation on every subsequent turn.
    """

    _assistant_batch = staticmethod(TestSynthesizeMissingToolResults._assistant_batch)
    _tool_result = staticmethod(TestSynthesizeMissingToolResults._tool_result)

    def test_late_result_after_user_message_is_dropped(self):
        from agent.v2.conversation import (
            INTERRUPTED_TOOL_RESULT,
            _repair_tool_call_pairing,
        )

        # The shape observed in the field: ask_user is called, the user answers
        # in a plain message instead, work continues, and the interrupted tool's
        # result lands much later.
        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "build the grid"},
            self._assistant_batch("ask1"),
            {"role": "user", "content": "it's a mixed model grid"},
            self._assistant_batch("bash1"),
            self._tool_result("bash1"),
            {"role": "assistant", "content": "verified"},
            self._tool_result("ask1"),          # <- lands late, orphaned
            {"role": "user", "content": "looks right"},
        ]
        _repair_tool_call_pairing(messages)

        roles = [m["role"] for m in messages]
        assert roles == [
            "system", "user", "assistant", "tool", "user",
            "assistant", "tool", "assistant", "user",
        ]
        # The orphan is gone...
        assert not any(
            m["role"] == "tool" and m["tool_call_id"] == "ask1" and m["content"] == "ok"
            for m in messages
        )
        # ...and its call is answered in place instead.
        assert messages[3] == {
            "role": "tool",
            "tool_call_id": "ask1",
            "content": INTERRUPTED_TOOL_RESULT,
        }

    def test_every_call_is_answered_and_every_result_is_claimed(self):
        """The invariant the provider actually enforces."""
        from agent.v2.conversation import _repair_tool_call_pairing

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "go"},
            self._assistant_batch("a", "b"),
            self._tool_result("a"),
            {"role": "user", "content": "interrupted"},
            self._tool_result("b"),
            self._tool_result("ghost"),
            {"role": "assistant", "content": "done"},
        ]
        _repair_tool_call_pairing(messages)

        pending = set()
        for msg in messages:
            if msg["role"] == "tool":
                assert msg["tool_call_id"] in pending, "unclaimed tool result"
                pending.discard(msg["tool_call_id"])
                continue
            assert not pending, f"unanswered tool calls: {pending}"
            if msg["role"] == "assistant" and msg.get("tool_calls"):
                pending = {c["id"] for c in msg["tool_calls"]}
        assert not pending

    def test_result_before_any_call_is_dropped(self):
        from agent.v2.conversation import _repair_tool_call_pairing

        messages = [
            {"role": "system", "content": "s"},
            self._tool_result("t1"),
            {"role": "user", "content": "go"},
        ]
        _repair_tool_call_pairing(messages)
        assert [m["role"] for m in messages] == ["system", "user"]

    def test_wellformed_history_is_untouched(self):
        from agent.v2.conversation import _repair_tool_call_pairing

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "go"},
            self._assistant_batch("t1", "t2"),
            self._tool_result("t1"),
            self._tool_result("t2"),
            {"role": "assistant", "content": "done"},
        ]
        before = [dict(m) for m in messages]
        _repair_tool_call_pairing(messages)
        assert messages == before

    def test_repair_is_idempotent(self):
        from agent.v2.conversation import _repair_tool_call_pairing

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "go"},
            self._assistant_batch("t1"),
            {"role": "user", "content": "interrupted"},
            self._tool_result("t1"),
        ]
        _repair_tool_call_pairing(messages)
        once = [dict(m) for m in messages]
        _repair_tool_call_pairing(messages)
        assert messages == once


def test_skill_injections_do_not_destroy_parallel_tool_results():
    from agent.v2.conversation import _repair_tool_call_pairing, INTERRUPTED_TOOL_RESULT

    calls = [{"id": name, "type": "function", "function": {"name": name, "arguments": "{}"}}
             for name in ("view", "packaging", "isolation")]
    batch = {"role": "assistant", "content": None, "tool_calls": calls,
             "_stimma_provider_state": {"kind": "openai_chat_tool_batch", "tool_calls": calls}}
    packaging = {"role": "user", "name": "_stimma_context", "content": "Packaging skill"}
    isolation = {"role": "user", "name": "_stimma_context", "content": "Isolation skill"}
    messages = [
        {"role": "user", "content": "Package this"}, batch,
        {"role": "tool", "tool_call_id": "view", "content": "Image pixels"},
        {"role": "tool", "tool_call_id": "packaging", "content": "Loaded Packaging"},
        packaging,
        {"role": "tool", "tool_call_id": "isolation", "content": "Loaded Isolation"},
        isolation,
    ]
    _repair_tool_call_pairing(messages)
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "tool", "tool", "user", "user"]
    assert messages[4]["content"] == "Loaded Isolation"
    assert messages[-2:] == [packaging, isolation]
    assert not any(m.get("content") == INTERRUPTED_TOOL_RESULT for m in messages)
    original = json.dumps(messages)
    _repair_tool_call_pairing(messages)
    assert json.dumps(messages) == original
