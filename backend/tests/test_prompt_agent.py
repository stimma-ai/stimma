"""The tool screen's assistant: its tool schemas, its kind and what its messages carry."""
import json
from unittest.mock import patch

from prompt_agent_tools import TOOL_SCHEMAS, TOOL_NAMES


# --- Tool schema shape ------------------------------------------------------

def test_tool_schemas_are_wellformed():
    assert len(TOOL_SCHEMAS) == len(TOOL_NAMES)  # no duplicate names
    for schema in TOOL_SCHEMAS:
        assert schema["type"] == "function"
        fn = schema["function"]
        assert fn["name"] and isinstance(fn["name"], str)
        assert fn["description"]
        params = fn["parameters"]
        assert params["type"] == "object"
        assert isinstance(params["properties"], dict)
        # every required key must be a declared property
        for req in params.get("required", []):
            assert req in params["properties"], f"{fn['name']}: required '{req}' not in properties"
        # Strict function-calling endpoints reject array-valued or missing types.
        # Every property must declare a single string "type".
        for pname, p in params["properties"].items():
            assert "type" in p, f"{fn['name']}.{pname} has no type"
            assert isinstance(p["type"], str), f"{fn['name']}.{pname} type must be a string, got {p['type']!r}"
            if "enum" in p:
                assert p["type"] == "string", f"{fn['name']}.{pname} enum must be typed string"


def test_core_tools_present():
    for name in ("set_prompt", "edit_prompt", "set_parameter", "search_loras",
                 "set_auto_markers", "flip_image", "generate"):
        assert name in TOOL_NAMES


def test_notes_tools_present():
    # Per-tool Instructions write tools (TOOLVIEW_INTELLIGENCE #1). Memory was
    # folded into Instructions for this feature — those tools must NOT exist here.
    for name in ("set_instructions", "edit_instructions"):
        assert name in TOOL_NAMES
    for name in ("set_memory", "edit_memory"):
        assert name not in TOOL_NAMES


def test_prompting_tools_mirror_the_prompt_menu():
    # The person's controls: how the prompt is read, Detail level, choice ticks,
    # slot configuration, and variant removal. No schema names the brand.
    assert {"set_prompting", "set_choice", "set_slot", "remove_slot_variant"} <= TOOL_NAMES
    assert "set_prompt_option" not in TOOL_NAMES
    by_name = {t["function"]["name"]: t["function"] for t in TOOL_SCHEMAS}
    props = by_name["set_prompting"]["parameters"]["properties"]
    assert props["mode"]["enum"] == ["vary", "direct", "raw"]
    assert props["detail"]["enum"] == ["off", "medium", "high"]
    assert props["variety"]["type"] == "number"
    assert props["variety"]["minimum"] == 0.0
    assert props["variety"]["maximum"] == 1.0
    assert "fluent" not in json.dumps(TOOL_SCHEMAS).lower()
    from prompts import get_prompt
    sp = get_prompt("prompt_enhancement", "agent_system_prompt")
    assert "{{name}}" not in sp
    assert "set_choice" in sp and "set_slot" in sp and "remove_slot_variant" in sp
    assert "prompt_choices" in sp


def test_agent_knows_fluent_slot_rules_and_worked_examples():
    """The system prompt teaches <slot> semantics, proactive slot use, structural edits, and worked examples."""
    from prompt_agent_tools import TOOL_SCHEMAS
    from prompt_programs.slots import parse as parse_slots
    from prompts import get_prompt
    sp = get_prompt("prompt_enhancement", "agent_system_prompt")
    assert "<young woman>" in sp and "a <dog>" in sp
    assert "prompt_options.mode" in sp
    assert "open choice" not in sp
    assert "{{name}}" not in sp
    # Slot semantics: repeated independent slots, never pluralizing a single slot, trailing # notes
    assert 'two <person>' in sp
    assert "# " in sp
    # Verify Example 1's rewritten prompt actually parses into 4 slots with the current slot parser
    ex1 = "A candid photo of a <person> and a <person> in a <cafe>, <pose>\n# natural interaction between the two"
    assert ex1.replace("\n", "\\n") in sp
    parsed = parse_slots(ex1)
    assert [s.words for s in parsed.slots()] == ["person", "person", "cafe", "pose"]
    # Structural vs low-touch edit rule
    assert "edit_prompt" in sp and "set_prompt" in sp and "topology" in sp
    # Worked examples covering all 4 core scenarios
    assert "make it two people interacting" in sp
    assert "a sleeping corgi" in sp
    assert 'set_slot(slot="person", gender=["woman"], age="30-39")' in sp
    assert 'remove_slot_variant(slot="outfit", variants=["neon suit"])' in sp
    # All prompt/slot tools mention <angle-bracketed> and stay brand-neutral
    by_name = {t["function"]["name"]: t["function"] for t in TOOL_SCHEMAS}
    for name in ("set_prompt", "edit_prompt", "set_prompting", "set_choice", "set_slot", "remove_slot_variant"):
        assert "<angle-bracketed>" in by_name[name]["description"], name
    assert "fluent" not in json.dumps(TOOL_SCHEMAS).lower()


def test_slot_control_tool_schemas():
    by_name = {t["function"]["name"]: t["function"] for t in TOOL_SCHEMAS}

    set_slot = by_name["set_slot"]["parameters"]
    assert set_slot["required"] == ["slot"]
    sprops = set_slot["properties"]
    assert sprops["slot"]["type"] == "string"
    assert sprops["mode"]["enum"] == ["one", "kind"]
    assert sprops["gender"]["type"] == "array"
    assert sprops["gender"]["items"]["type"] == "string"
    assert sprops["age"]["type"] == "string"
    assert sprops["descent"]["type"] == "array"
    assert sprops["descent"]["items"]["type"] == "string"

    remove_var = by_name["remove_slot_variant"]["parameters"]
    assert remove_var["required"] == ["slot", "variants"]
    rprops = remove_var["properties"]
    assert rprops["slot"]["type"] == "string"
    assert rprops["variants"]["type"] == "array"
    assert rprops["variants"]["items"]["type"] == "string"


def test_agent_system_prompt_has_notes_principle():
    from prompts import get_prompt
    sp = get_prompt("prompt_enhancement", "agent_system_prompt")
    assert sp, "agent_system_prompt must be configured"
    assert "INSTRUCTIONS" in sp
    assert "set_instructions" in sp


# --- The tool screen's chat: what goes to the model ---------------------------

def test_tool_screen_kind_runs_on_the_fast_slot_with_its_own_tools():
    from agent_runtime import scoped
    from prompt_agent_tools import READ_ONLY_TOOLS

    kind = scoped.kind("tool_screen")
    assert kind.role == "tool_assistant" and kind.thinking is False
    assert {t["function"]["name"] for t in kind.client_tools} == TOOL_NAMES
    assert kind.read_only == READ_ONLY_TOOLS == {"search_loras", "read_editor"}
    assert kind.system_prompt() and kind.needs_owner


def test_model_facing_text_names_no_internal_fields():
    from prompts import get_prompt

    texts = [get_prompt("prompt_enhancement", "agent_system_prompt"), json.dumps(TOOL_SCHEMAS)]
    for text in texts:
        for internal in ("state_context", "STP ", "/api/", "agent/step"):
            assert internal not in text, internal


def test_editor_state_goes_out_with_its_guidance_taken_apart():
    from prompt_assistant import editor_context

    text = editor_context({
        "parameters": {"guidance": 3.5},
        "notes": {"instructions": "keep it warm", "skill_guidance": "Always use film grain."},
        "active_elements": {"elements": [{"name": "Red hat", "instructions": "Put a red hat on them."}]},
    })
    assert '"guidance": 3.5' in text and "keep it warm" in text
    # Guidance reads as instructions, not as data in the state.
    assert "Skill guidance for this tool" in text and "Always use film grain." in text
    state = text.split("```json\n", 1)[1].split("\n```", 1)[0]
    assert "skill_guidance" not in state and "Put a red hat on them." not in state
    assert "read_editor" in text


def test_hand_edit_is_written_before_the_message():
    from prompt_assistant import render_screen_edits

    text = render_screen_edits("make it dramatic", [{"field": "prompt", "before": "a lighthouse", "after": "a cat"}])
    assert 'Before: "a lighthouse"' in text and 'Now: "a cat"' in text
    assert text.endswith("make it dramatic")
    assert render_screen_edits("plain", []) == "plain"
    assert render_screen_edits("plain", [{"field": "mystery", "before": "a", "after": "b"}]) == "plain"


def test_clearing_the_prompt_tells_the_model_not_to_restore_it():
    from prompt_assistant import render_screen_edits

    note = render_screen_edits("use soft morning light", [{"field": "prompt", "before": "a lighthouse", "after": ""}])
    assert "emptied the prompt" in note
    assert "Write only what this message asks for" in note
    # Quoting the old text back would hand the model what it must not restore.
    assert "a lighthouse" not in note


def test_instructions_edits_are_named_for_the_user():
    from prompt_assistant import render_screen_edits

    note = render_screen_edits("second", [{"field": "instructions", "before": "warm", "after": "cold"}])
    assert 'Now: "cold"' in note and "the Instructions" in note


def test_tool_schemas_match_frontend_command_surface():
    """Every tool the prompt agent advertises must have a frontend handler.

    The prompt-editor mini-agent's tool calls are executed by ToolView.vue's
    command dispatcher (and mirrored by the eval harness's simulated screen).
    A schema without a handler silently no-ops for users; a renamed handler
    silently orphans the schema. Pin the contract.
    """
    import re
    from pathlib import Path

    from prompt_agent_tools import TOOL_SCHEMAS

    vue = Path(__file__).resolve().parents[2] / "frontend" / "src" / "views" / "ToolView.vue"
    source = vue.read_text()
    handler_names = set(re.findall(r"case '([a-z_]+)':", source))

    schema_names = {t["function"]["name"] for t in TOOL_SCHEMAS}
    missing_handlers = schema_names - handler_names
    assert not missing_handlers, (
        f"prompt_agent_tools.py advertises tools with no ToolView.vue handler: {sorted(missing_handlers)}"
    )


def test_pool_view_exposes_removed_count(tmp_path):
    from prompt_programs.fluent import pool_view
    from prompt_programs.variant_pools import VariantStore

    pool_key = "a" * 32
    store = VariantStore(tmp_path)
    store.append(pool_key, [{"text": "neon suit"}, {"text": "linen blazer"}, {"text": "wool coat"}])
    entry = {
        "key": "b" * 32,
        "slots": [{
            "id": "outfit",
            "n": 1,
            "kind": "free",
            "label": "Outfit",
            "words": "outfit",
            "state": "ready",
            "pool": pool_key,
        }],
        "choices": [{"id": "outfit", "slot": "outfit", "kind": "variants", "label": "Outfit"}],
        "picks": [],
    }
    with patch("prompt_programs.fluent._store", return_value=store), \
         patch("prompt_programs.fluent._writer", return_value=None), \
         patch("prompt_programs.fluent.start_pools", return_value=None):
        before = pool_view(entry)
        assert "removed_count" not in before["choices"]["outfit"]

        store.remove(pool_key, ["neon suit"])
        after = pool_view(entry)
        assert after["choices"]["outfit"]["removed_count"] == 1
        assert "neon suit" not in after["choices"]["outfit"]["options"]

    with patch("prompt_programs.fluent._store", return_value=None), \
         patch("prompt_programs.fluent._writer", return_value=None), \
         patch("prompt_programs.fluent.start_pools", return_value=None):
        no_store = pool_view(entry)
        assert "removed_count" not in no_store["choices"]["outfit"]


def test_pool_view_marks_provisional_person_filters_pending():
    """pool_view flags person_pending while seed narrowing is still provisional."""
    from prompt_programs.fluent import pool_view

    base_slot = {
        "id": "person",
        "n": 1,
        "kind": "person",
        "label": "Person",
        "words": "woman",
        "state": "ready",
        "pool": "c" * 32,
    }
    entry_reading = {
        "key": "d" * 32,
        "reading": True,
        "slots": [base_slot],
        "choices": [{"id": "person", "slot": "person", "kind": "variants", "label": "Person"}],
        "picks": [],
        "seeds": {},
        "seeds_pending": ["person"],
    }
    entry_opening = {
        **entry_reading,
        "seeds": {"person": {"opening": True, "banks": []}},
        "seeds_pending": ["person"],
    }
    entry_settled = {
        **entry_reading,
        "reading": False,
        "seeds": {"person": {"banks": []}},
        "seeds_pending": [],
    }
    with patch("prompt_programs.fluent._store", return_value=None), \
         patch("prompt_programs.fluent._writer", return_value=None), \
         patch("prompt_programs.fluent.start_pools", return_value=None):
        assert pool_view(entry_reading)["choices"]["person"].get("person_pending") is True
        assert "person_pending" not in pool_view(entry_opening)["choices"]["person"]
        assert "person_pending" not in pool_view(entry_settled)["choices"]["person"]
