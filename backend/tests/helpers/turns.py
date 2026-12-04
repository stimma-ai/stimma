"""Spying on turn starts without running a turn."""


def record_turn_starts(monkeypatch, record) -> None:
    """Chats start turns by signaling their actor: call ``record(chat_id)`` instead of running one."""
    monkeypatch.setattr("agent_runtime.actor.ChatActor.signal", lambda self: record(self.chat_id))
