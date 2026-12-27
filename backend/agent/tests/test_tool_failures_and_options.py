"""A failed generation reports its own error and never locks a tool, and the agent can
look up the values of a searchable parameter (voices) from code."""

from types import SimpleNamespace

import pytest

import agent.v2.tools.call_tool as ct
from agent.tests.test_input_usage_note import _harness
from agent.v2 import tool_fs
from agent.v2.code_lint import lint_code
from agent.v2.code_runtime import StimmaSDK
from agent.v2.tools.run_code import run_code


@pytest.mark.asyncio
async def test_repeated_failures_never_block_a_tool(session, session_factory, tmp_path, monkeypatch):
    tool_id, chat_id, workspace = await _harness(session_factory, tmp_path, monkeypatch, {})
    succeed = ct.wait_for_jobs

    async def fail(job_ids, _session, status_checker=None, **_kwargs):
        return [], ["voice not found"], 0, {}

    monkeypatch.setattr(ct, "wait_for_jobs", fail)
    code = (
        "from stimma.tools.text_to_image import gen\n"
        "for _ in range(12):\n"
        "    try:\n"
        "        await gen(prompt='a cat')\n"
        "    except Exception as e:\n"
        "        print('FAILED', e)\n"
    )
    printed = await run_code(code=code, session=session, chat_id=chat_id, workspace_dir=workspace)
    assert printed.count("FAILED voice not found\n") == 12, printed
    assert "Refusing" not in printed

    monkeypatch.setattr(ct, "wait_for_jobs", succeed)
    printed = await run_code(
        code="from stimma.tools.text_to_image import gen\nr = await gen(prompt='a cat')\nprint('OK', r.media_id)\n",
        session=session, chat_id=chat_id, workspace_dir=workspace)
    assert "OK " in printed, printed


def _speech_tool():
    return SimpleNamespace(
        id="speech", name="Speech", description="Speaks.", task_types=["text-to-speech"], metadata={},
        parameter_schema={"type": "object", "required": ["prompt"], "properties": {
            "prompt": {"type": "string"},
            "voice": {"type": "string", "default": "v1", "description": "Voice", "x-search-options": True},
        }},
    )


@pytest.mark.asyncio
async def test_search_options_reaches_the_provider(tmp_path, monkeypatch):
    asked = []

    class Provider:
        async def search_options(self, *args):
            asked.append(args)
            return [{"value": "v2", "label": "Sarah", "description": "female"}]

    registry = SimpleNamespace(get_tool=lambda i: (Provider(), _speech_tool()) if i == "cloud:speech" else None)
    monkeypatch.setattr("providers.registry.ProviderRegistry.get_instance", staticmethod(lambda: registry))
    sdk = StimmaSDK(session=None, chat_id=1, workspace_dir=tmp_path,
                    project_workspace_dir=None, interrupt_checker=None)

    found = await sdk.search_options("cloud:speech", "voice", "female")
    assert found[0]["value"] == "v2"
    await sdk.search_options(SimpleNamespace(tool_id="cloud:speech"), "voice", limit=500)
    assert asked == [("speech", "voice", "female", 100), ("speech", "voice", "", 100)]
    with pytest.raises(ValueError, match="Searchable: voice"):
        await sdk.search_options("cloud:speech", "prompt")
    with pytest.raises(ValueError, match="not found"):
        await sdk.search_options("cloud:nope", "voice")


def test_stub_tells_the_agent_how_to_find_voices():
    registry = SimpleNamespace(list_all_tools=lambda: [("cloud:speech", None, _speech_tool())])
    binding = next(iter(tool_fs.build_manifest(registry).iter_bindings()))
    text, _ = tool_fs.render_tool_stub(binding)
    compile(text, "stub", "exec")
    assert 'await stimma.search_options("cloud:speech", "voice", "<words>")' in text
    assert "not a recommendation" in text
    assert not lint_code('print(await stimma.search_options("cloud:speech", "voice", "female"))')
