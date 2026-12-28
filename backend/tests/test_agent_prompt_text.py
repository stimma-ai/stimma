"""What the chat agent reads points only at things it has."""
import re

import pytest

import agent.v2.tools  # noqa: F401 - registers the tools
from agent.v2.prompts import get_system_prompt
from agent.v2.sdk_help import _GUIDES, SDK_HELP, get_sdk_method_help, get_sdk_overview, get_sdk_quick_ref, help_pages
from agent.v2.tools.delegate import _EXCLUDED_TOOLS, _get_delegate_tools_schema
from agent.v2.tools_registry import get_tools_schema

GONE = re.compile(r"\b(call_tool|list_task_types|list_tools|get_schema|sdk_help)\b")


def _names(schemas):
    return {t["function"]["name"] for t in schemas}


def _agent_text():
    yield "system prompt", get_system_prompt()
    yield "help", get_sdk_overview()
    yield "quick reference", get_sdk_quick_ref()
    for name in SDK_HELP:
        yield f"help: {name}", get_sdk_method_help(name)
    for schema in get_tools_schema("agent"):
        yield schema["function"]["name"], str(schema)


def test_agent_text_names_no_retired_tools():
    found = {where: GONE.findall(text) for where, text in _agent_text() if GONE.search(text)}
    assert found == {}
    assert "preprocess_controlnet" not in _names(get_tools_schema("agent"))


def test_help_files_named_in_the_text_exist():
    named = {f for _, text in _agent_text() for f in re.findall(r"\.stimma/help/([\w-]+\.md)", text)}
    assert {f"{g}.md" for g in _GUIDES} <= named <= set(help_pages())


def test_every_method_is_in_the_help_files():
    text = "\n".join(help_pages().values())
    assert [n for n in SDK_HELP if SDK_HELP[n].details not in text] == []


def test_help_topics_named_in_the_text_exist():
    topics = {t for _, text in _agent_text() for t in re.findall(r'stimma\.help\("([^"<]+)"\)', text)}
    for topic in topics:
        assert not get_sdk_method_help(topic).startswith("Unknown"), topic


@pytest.mark.parametrize("spelling", ["long-work", "long_work", "library.save", "stimma.library.save", "stimma.show()", "Draw"])
def test_help_accepts_the_ways_a_topic_is_written(spelling):
    assert not get_sdk_method_help(spelling).startswith("Unknown")


def test_help_in_run_code_is_the_manual():
    from agent.v2.code_lint import lint_code
    from agent.v2.code_runtime import StimmaSDK

    assert StimmaSDK.help(None) == get_sdk_overview()
    assert "stimma.stream" in StimmaSDK.help(None, "long-work")
    assert lint_code('print(stimma.help("long-work"))') == []


def test_subagents_get_the_chat_tools_minus_the_main_agents_own():
    assert _names(_get_delegate_tools_schema()) == _names(get_tools_schema("agent")) - _EXCLUDED_TOOLS


def test_prompt_has_no_stray_line_continuations():
    assert "\\\n" not in get_system_prompt()


def test_manual_is_written_for_chats_and_left_out_of_flows(tmp_path):
    from types import SimpleNamespace

    from agent.v2 import tool_fs

    registry = SimpleNamespace(list_all_tools=lambda: [])
    chat = tool_fs.materialize_tool_fs(registry, tmp_path / "chat")
    assert {p.name for p in (chat / "help").iterdir()} == set(help_pages())
    flow = tool_fs.materialize_tool_fs(registry, tmp_path / "flow", sdk_help=False)
    assert not (flow / "help").exists() and "help/" not in (flow / "README.md").read_text()
