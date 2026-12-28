"""Profile-local rewriting of prompt text in generation history."""

from __future__ import annotations

from collections import Counter
from contextvars import ContextVar
from functools import cached_property

from pydantic import BaseModel, ConfigDict, model_validator


class PromptRewriteError(ValueError):
    """No safe history representation exists for this request."""


class PromptRewrite(BaseModel):
    """Literal pairs follow 'rewrite prompts'. Regex pairs run afterwards in order."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    replace: tuple[tuple[str, str], ...] = ()
    regex: tuple[tuple[str, str], ...] = ()
    ignore_case: bool = False
    word_boundary: bool = False

    @cached_property
    def plan(self):
        return _Plan(self)

    @model_validator(mode="after")
    def validate_rules(self):
        # Compile at config load, before publishing a replacement for the live settings.
        # The CLI's diagnostics include the actual search terms. Keep those out of logs.
        try:
            self.plan
        except Exception:
            raise ValueError("Invalid prompt rewrite rules") from None
        return self

    def text(self, value: str) -> str:
        from prompt_history_rewrite import RewriteError, rewrite_structured_text

        try:
            return rewrite_structured_text(value, self.plan)[0]
        except (RewriteError, TimeoutError, RecursionError):
            raise PromptRewriteError("Could not safely rewrite prompt history") from None

    def error(self, message: str) -> str:
        try:
            return self.text(message)
        except ValueError:
            return "Generation failed"

    def record(self, value):
        """Text inside a prompt record, including Fluent draws and earlier rolls."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.record(item) for item in value]
        if not isinstance(value, dict):
            return value
        result = {
            k: v if k in _STRUCTURAL or k.endswith(("_key", "_id", "_path")) else self.record(v)
            for k, v in value.items()
        }
        # The offsets describe the unmodified string. The viewer accepts plain text.
        if "spans" in value and any(result.get(k) != value.get(k) for k in ("text", "prompt", "filled")):
            result["spans"] = []
        return result

    def parameters(self, params: dict, schema: dict | None = None) -> dict:
        """Project a request for storage without modifying the caller's execution inputs."""
        out = dict(params)
        props = (schema or {}).get("properties") or {}
        for key, value in params.items():
            prop = props.get(key) if isinstance(props.get(key), dict) else {}
            control = prop.get("x-control")
            if key in _PROMPT_FIELDS or key.endswith("_prompt") or control in ("prompt", "prompt_editor", "textarea"):
                out[key] = self.record(value)
            elif key == "post_processing_chain" and isinstance(value, list):
                out[key] = [self._step(step) if isinstance(step, dict) else step for step in value]
            elif isinstance(value, dict) and prop.get("properties"):
                out[key] = self.parameters(value, prop)
            elif isinstance(value, list) and isinstance(prop.get("items"), dict):
                out[key] = [self.parameters(row, prop["items"]) if isinstance(row, dict) else row for row in value]
        return out

    def _step(self, step: dict) -> dict:
        from providers import ProviderRegistry

        result = dict(step)
        if isinstance(step.get("settings"), dict):
            tool = ProviderRegistry.get_instance().get_tool(step["tool_id"]) if step.get("tool_id") else None
            result["settings"] = self.parameters(step["settings"], tool[1].parameter_schema if tool else None)
        if isinstance(step.get("promptOptions"), dict):
            # Only instructions are prose. Language codes, model names and scope
            # keys configure the next execution when a chain is remixed.
            options = result["promptOptions"] = dict(step["promptOptions"])
            for name in ("autoImprove", "varyPrompt"):
                option = options.get(name)
                if isinstance(option, dict) and isinstance(option.get("instructions"), str):
                    options[name] = {**option, "instructions": self.text(option["instructions"])}
        return result


_PROMPT_FIELDS = {
    "prompt", "negative_prompt", "prompt_metadata", "prompt_program", "prompt_direct",
    "text", "instructions", "system", "lyrics", "caption", "_batch_output_title",
}
_STRUCTURAL = {"id", "key", "version", "level", "source", "kind", "mode", "spans", "prompt_way", "translate_language"}


class _Plan:
    """Use the CLI's JSON-aware traversal and exact literal replacement semantics."""

    def __init__(self, rules: PromptRewrite):
        import regex
        from prompt_history_rewrite import ReplacementPlan, Rule

        self.literal = ReplacementPlan(
            [Rule(old, new) for old, new in rules.replace],
            ignore_case=rules.ignore_case, word_boundary=rules.word_boundary,
        ) if rules.replace else None
        flags = regex.IGNORECASE if rules.ignore_case else 0
        self.patterns = [(regex.compile(pattern, flags), replacement) for pattern, replacement in rules.regex]
        for pattern, _ in self.patterns:
            if pattern.search("", timeout=0.05):
                raise ValueError("Empty regex match")

    def may_match_text(self, value: str) -> bool:
        return bool(self.patterns or (self.literal and self.literal.may_match_text(value)))

    def replace(self, value: str) -> tuple[str, Counter[str]]:
        value, counts = self.literal.replace(value) if self.literal else (value, Counter())
        for pattern, replacement in self.patterns:
            # Replacement text is literal, including backslashes, as with --replace.
            value, n = pattern.subn(lambda _: replacement, value, timeout=0.05)
            if n:
                counts[pattern.pattern] += n
        return value, counts


# A running postprocessing chain inherits the policy of the original submission.
chain_rules: ContextVar[tuple[str, PromptRewrite] | None] = ContextVar("chain_rules", default=None)


def rules_for(profile_id: str) -> PromptRewrite | None:
    from config import get_settings

    pinned = chain_rules.get()
    if pinned and pinned[0] == profile_id:
        return pinned[1]
    profile = get_settings().get_profile(profile_id)
    return profile.prompt_rewrite if profile else None


class ExecutionPrompts:
    """Only retain changed execution strings. Never restore stale media references."""

    @classmethod
    def prepare(
        cls, rules: PromptRewrite | None, request: dict, schema: dict | None,
    ) -> tuple[dict, ExecutionPrompts | None]:
        """Separate provider inputs from the row to commit, also on manual retry."""
        request.pop("_requires_prompt", None)
        if not rules or not (rules.replace or rules.regex):
            return request, None
        recorded = rules.parameters(request, schema)
        prompts = cls(rules, request, recorded)
        if prompts.originals:
            recorded["_requires_prompt"] = True
        return recorded, prompts

    def __init__(self, rules: PromptRewrite, request: dict, recorded: dict):
        self.rules = rules
        self.originals: dict[tuple, tuple[str, str]] = {}
        for key in request:
            if key not in {"prompt_metadata", "prompt_program", "prompt_direct", "_batch_output_title"}:
                self._remember((key,), request[key], recorded[key])

    def _remember(self, path, value, saved):
        if value is saved or value == saved:
            return
        if isinstance(value, str):
            self.originals[path] = (value, saved)
        elif isinstance(value, list):
            for i, (item, history) in enumerate(zip(value, saved)):
                self._remember((*path, i), item, history)
        elif isinstance(value, dict):
            for key, item in value.items():
                self._remember((*path, key), item, saved[key])

    def restore(self, params: dict, *, chain_only: bool = False):
        # Copy only the modified branches. A delete may have changed the job while queued.
        for path, (original, saved) in self.originals.items():
            if chain_only and path[0] != "post_processing_chain":
                continue
            node = params
            for key in path[:-1]:
                node[key] = node[key].copy()
                node = node[key]
            if node[path[-1]] != saved:
                raise ValueError("Generation inputs changed while queued. Submit a new job.")
            node[path[-1]] = original
