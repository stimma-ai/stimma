# Agent V2 Principles

This document defines the design philosophy and operating principles for the Stimma agent v2. It is the authoritative reference for anyone working on agent prompts, tools, stimpacks, or bug fixes.

**Read this before changing the system prompt or fixing agent behavior bugs.**

## Core Philosophy

The v1 agent was a pattern-matching machine with a 20k token system prompt. It could only do what was explicitly encoded as examples. V2 is a Claude Code-style agentic loop where the model's intelligence does the work, tools provide capabilities, and stimpacks load on demand.

### The Six Principles

1. **Progressive disclosure over massive system prompts.** Don't front-load information. Let the agent discover what it needs through the `.stimma/tools` generated catalog, focused runtime APIs, and stimpacks.

2. **The model explores rather than following rigid patterns.** The agent should understand *why* to do something, not memorize *how*. Teach principles, not procedures.

3. **~10 core tools, not 50 specialized ones.** Compose behavior from general-purpose tools. A new capability should be a stimpack or a tool parameter, not a new tool.

4. **Code execution for batch/complex workflows instead of a DAG planner.** `run_code` with the `stimma` SDK replaces the v1 plan-and-execute model for anything beyond single tool calls.

5. **Stimpacks for reusable domain knowledge, not hardcoded examples.** Domain-specific workflows belong in stimpack documents that load on demand, not in the system prompt.

6. **Start minimal, grow reactively.** Add to the system prompt only when the agent repeatedly gets something wrong *and* there's no better place for the fix.

## Anti-Patterns

These are the failure modes that erode the agent over time. Recognizing them is as important as knowing the principles.

### "DO NOT" / "CRITICAL" / "IMPORTANT" accumulation

**The problem:** A bug is found — the agent does X wrong. The fix: add `CRITICAL: NEVER do X` to the prompt. Next bug: add another. The prompt grows, each directive competes for attention, and the agent becomes *worse* at general reasoning because its context is full of negative constraints.

**Why it fails:** LLMs don't reliably follow negative instructions. A list of 20 things not to do is harder to follow than a clear explanation of what *to* do and why. Negative rules also don't compose — "NEVER use view_image before controlnet" and "ALWAYS view_image to understand user intent" create contradictions that the model resolves arbitrarily.

**What to do instead:**
- Ask *why* the agent made the mistake. Usually it lacks context, not rules.
- If it's a tool misuse: improve the tool description or schema, or add a guard in the tool implementation itself.
- If it's a domain knowledge gap: write or update a stimpack.
- If it's a general reasoning failure: write a short *positive* principle that explains the right mental model ("ControlNet strips everything except structure — prompt for the *target* image, not the reference").
- If it truly must be in the system prompt: state it as a positive principle with a *why*, not a bare prohibition.

### Example overload

**The problem:** The prompt includes detailed code examples for how to handle various scenarios. The agent learns to pattern-match against examples instead of reasoning from principles. When it encounters a case that doesn't match an example, it either forces the closest example or fails.

**Why it fails:** Examples teach *what*, not *why*. An agent that has memorized "for 5+ images use `asyncio.gather()`" will use `gather` for 5 sequential-dependency steps because it matched on count, not on the actual criterion (independence). Examples also bloat the prompt — each one costs tokens that could be spent on the actual conversation.

**What to do instead:**
- State the principle: "Use parallel execution (`asyncio.gather`) when items are independent; use sequential loops when each step depends on the previous."
- Put code examples in `.stimma/tools` generated stubs or in stimpacks, not in the system prompt.
- If an example is truly needed for clarity, use *one* minimal example, not several variations.

### Prompt-level fixes for code-level problems

**The problem:** The agent passes wrong parameters to a tool. Fix: add a prompt rule "always pass X as Y." But this should be enforced in code — validate in the tool, raise a clear error, or fix the schema.

**Why it fails:** The model might not attend to that prompt line on every call. Code-level validation is 100% reliable; prompt-level is probabilistic.

**What to do instead:**
- Fix the tool schema to make the right usage obvious.
- Add input validation that raises clear errors.
- Use type coercion in the tool implementation where safe.

### Context pollution

**The problem:** The system prompt grows to thousands of tokens of behavioral rules, tool documentation, edge cases, and examples. The model spends its attention budget parsing instructions instead of thinking about the user's actual request.

**Why it fails:** Attention is finite. A 600-token prompt with clear principles outperforms a 3000-token prompt with exhaustive rules, because the model can hold the principles in working memory while reasoning about the task.

**What to do instead:**
- Audit the system prompt regularly. If a section hasn't prevented a bug in weeks, consider removing it.
- Move domain knowledge to stimpacks (loaded on demand).
- Move tool documentation to `.stimma/tools` generated stubs, and SDK detail to `.stimma/help/` topics (`agent/v2/sdk_help.py`).
- There is no token limit. Each sentence has to be worth reading in most chats; what only some work needs goes in a skill, a stub or a help topic.

### Saying it more than once

**The problem:** A rule didn't stick, so it gets repeated in the tool description, the skill and the error text. The copies drift apart, and the one incident they came from crowds out everything else.

**What to do instead:** Give each rule one home: the system prompt if most chats need it, the tool's description if it is about one tool, the skill if it is about one craft. If a rule isn't followed where it lives, reword it there or enforce it in code.

### Prescribing taste

**The problem:** Guidance written as taste ("headlines should be enormous", "one accent color", "add atmosphere such as dust motes") shows up in every piece the agent makes, whatever the brief.

**What to do instead:** Teach craft that holds for any look: hierarchy, legibility, measuring type, checking the render. The look comes from the brief, the brand and the content. Examples name the range, never one house style.

### Routing the model

**The problem:** Keyword lists and decision trees that tell the agent which tool to use were written for weaker models. Current ones choose well when each tool says plainly what it is for.

**What to do instead:** Say what each tool is good at and let the agent and the user decide.

## Diagnosis Checklist

When the agent misbehaves, work through this before touching the system prompt:

1. **Is it a tool/schema problem?** Can the tool validate its inputs better? Is the schema misleading?
2. **Is it a missing stimpack?** Would a stimpack document give the agent the domain knowledge it needs?
3. **Is it a coverage gap?** Add a regression test so the fix is verifiable and stays fixed.
4. **Is it a one-off?** Some failures are stochastic. If the agent gets it right 9/10 times, adding a prompt rule for the 1/10 case may hurt the 9/10.
5. **Is it truly a prompt problem?** If yes — write a short positive principle with a *why*. No bare "DO NOT" lines.

## Architecture

### Workspace Model

Claude Code-style filesystem access. The agent operates on the real filesystem with permission prompts for sensitive operations.

- **Session workspace**: temp directory per chat, created on agent start, serves as cwd
- **Workspace files are just files** — Python can glob, PIL can open, the agent can view them
- **Library save is explicit** — nothing auto-saves to the user's media library
- **Bash access** — permission-gated shell for ImageMagick, ffmpeg, etc.

### Shell Confinement

Approval decides which commands run. Separately, the operating system keeps every
command, and everything it starts, away from Stimma's own files: the data and
cache folders of every channel and sandbox, and on a server its backups. The
chat's workspace, its project folder, skills and memory are given back. The
user's other files are not restricted. Nothing depends on reading paths out of
command text. The code is in `backend/agent/v2/shell_confinement.py`.

| System | How | Notes |
|---|---|---|
| Linux | A private view of the filesystem (user and mount namespaces) | Desktop default |
| Linux without those: containers, Ubuntu 23.10+ | Landlock, Linux 5.13+ | Can't list, or create entries directly in, the folders that lead to Stimma's data, such as `~` |
| macOS | Seatbelt through `/usr/bin/sandbox-exec` | |
| Windows | **Not confined** | Only the environment is cleaned |

If a Linux or macOS computer supports none of these, shell commands are refused
with a short message. `stimma.ffmpeg` and `stimma.ffprobe` use the same
confinement but still run there, because their arguments are already checked.

Commands also can't:

- see environment variables that are named `STIMMA_*` or look like secrets;
- connect to the backend's port, whose API has no login (on Linux this needs 6.7+);
- use UNIX sockets, which lead to the system keyring, service managers and
  container daemons. This also rules out the Docker CLI, SSH agents and, on
  macOS, `open` and the keychain.

What this doesn't cover:

- `run_code` and `run_file` run inside the backend process, so only the Python
  sandbox restricts them.
- Coding agents connected with their own shell.
- Under Landlock, file names, sizes and permissions of a known path stay visible
  and permissions can be changed; contents can't be read or written.
- On macOS, the environment that other programs were started with is readable.
- A command the user approves can still change files outside Stimma that run
  later on their own, such as a shell profile.

### Core Tool Surface

The schemas the model sees come from `agent/v2/tools/` through `get_tools_schema()`. The main ones:

| Tool | Purpose |
|------|---------|
| **run_code**, **run_file** | Python with the `stimma` SDK: generation tools, the library, prints, batches. |
| **read_file**, **write_file**, **edit_file**, **glob**, **grep** | Workspace files, including `.stimma/`, `skills/` and `memory/`. |
| **view_image** | Image pixels into the agent's context. |
| **show** | Display media in chat; `role="final"` also commits it as an Asset. |
| **ask_user** | A decision the agent can't continue without, with a picture or full text where that's the question. |
| **create_layout**, **create_svg** | HTML/CSS pages and vector marks. |
| **library**, **media_info**, **element** | Find, organize and inspect saved work. |
| **skill** | Load a skill's instructions. |
| **delegate** | Run an isolated, one-shot subtask on the current provider. |
| **agent_capabilities**, **delegate_task**, **task_status**, **task_cancel** | Choose a model, start a persistent child chat, check progress and stop an assignment. |
| **chat_launch**, **chat_list**, **chat_read**, **chat_send**, **chat_wait**, **chat_transfer** | Start independent chats, work with peers and explicitly fork or hand back context. |
| **bash**, **browse_web** | Shell commands (permission-gated) and the web. |
| **mcp** | Tools on the MCP servers the user connected (see [MCP servers the agent can use](MCP_CLIENT.md)). |

Several results are presented in a contact sheet (`stimma.contact_sheets`), not one panel at a time.

### Working with other chats

Ask for a second opinion or type `@` in the composer to choose a model for a task. For example,
“Have @opus check the composition while you try two color palettes.” The current chat keeps its
model. Each child gets a brief, its own workspace, the shared project context and any attached
media or asset revisions. Use a fork when the new chat needs the transcript.

Expand **Agents** above the composer to see progress. Open a child to ask for a revision, answer
a question, review a permission request or stop work. On phones, use the parent link to return.
The requesting chat gets a report and the IDs of media explicitly shown as final results. Sending
another message to a finished child starts a new assignment with its existing history. Only a
person can grant permission.

Independent chats appear in the regular chat list and run without reporting back. Chats can find
and message peers in the same project. Unfiled chats can find other unfiled chats. For a chat in a
different project, choose **Copy chat reference** in its menu and paste the reference into your
message. A reference forwarded by another agent cannot grant access.

### Progressive Disclosure for STP Tools

The agent drills down as needed:

1. **Task categories** in the system prompt: "text-to-image, image-to-image, ..."
2. **Browse `.stimma/tools/<task_type>/`** -> generated modules with tool names and one-line descriptions
3. **Open a generated tool module** -> typed async function, parameter docs, and enum discovery hints
4. **Use the helper named by the generated stub** -> search large enum values such as loras, checkpoints, and samplers

Large enum parameters are NOT inlined in generated stubs. The stub points to the focused helper for finding values.

### Progressive Disclosure for the SDK

The SDK's manual is in the workspace as `.stimma/help/<topic>.md`, next to the tool stubs, because every model reads files reliably. `stimma.help("<topic>")` gives the same text inside `run_code`. It is generated from `agent/v2/sdk_help.py`. Two topics are guides rather than methods: `long-work` (loops, streams, changing course) and `writing-skills`. A new SDK feature gets an entry there; it needs a line in the system prompt only if the agent would otherwise not know to look.

### Code Execution (run_code)

The agent writes Python, we `exec()` it with a `stimma` API object injected.

**The `stimma` API:**
```python
# STP tool calls
from stimma.tools.text_to_image import turbo_gen

result = await turbo_gen(prompt="a cat")
# result is a ToolResult with path, dimensions, seed, parameters, etc.
result.open()  # -> PIL.Image.Image

# Library
items = await stimma.library.search("cats", limit=10)
await stimma.library.save(result)
await stimma.library.save("composite.png", tags=["composite"])
media = await stimma.library.get(media_id=42)

# Display to user
stimma.show(result, role="final")
stimma.show(["a.png", "b.png"], role="intermediate")
```

**ToolResult:**
```python
@dataclass
class ToolResult:
    path: Path
    width: int | None
    height: int | None
    seed: int | None
    tool_name: str
    parameters: dict
    duration_ms: int

    def open(self) -> PIL.Image.Image: ...
```

**Sandbox constraints:**
- Restricted globals: only stimma API, standard lib, PIL, numpy
- Async execution on separate task
- Timeout
- Session workspace as cwd

**Whitelisted imports:** PIL/Pillow, numpy, pathlib, json, math, random, itertools, collections, re, os.path (not full os), aiohttp, urllib/urllib.parse/urllib.request

### Multimodal Vision

Use `view_image` tool to see image pixels directly in the agent's context. Downscales to ~512px by default, or use `detail="high"` for 1024px.
- **view_image** (context cost) -> when agent needs to reason visually

**Bulk review:** Delegate to a subagent. Don't view 50 images in the main context.

### Lineage / Provenance

Tracked automatically at the `stimma` API layer:
- Generated `.stimma.tools` calls record "output X was produced from input Y using tool Z with params W"
- `library.save()` carries provenance chain from ToolResult
- Files made in code follow their data: an image opened with PIL carries where it came from through PIL and numpy, and `stimma.ffmpeg` / `join_video` outputs remember the library media that went in. Showing or saving the file records exactly those (see `docs/LINEAGE.md`). One source is an edit of it; several are a new thing made of them
- Nothing is guessed from what else the run touched. A file whose sources could not be seen has none, the run's output says so, and the code declares them with `sources=[media ids]` or `stimma.record_sources`
- `library.save()` accepts optional `inspired_by` for looser remix links
- `library(action="lineage", media_id=42)` returns the full derivation tree

The agent and user code don't have to bookkeep lineage — it's automatic.

### Stimpacks System

Stimpacks are markdown instruction documents that load into context on demand. Stimpacks can optionally bundle a `lib/` directory with Python modules that become importable in `run_code` when the stimpack is enabled.

**See `docs/STIMPACK_AUTHORING.md` for the full authoring guide.**

**Three tiers:**
- **Dev** — sibling checkout for built-in stimpacks during development (`../stimma-skills`, enabled with `stimma stimpacks dev`), read-only in the app
- **User-created** — in app data directory, read-write
- **Agent-created** — same location, written by the agent to capture learned workflows

**Lifecycle:** Discovery (name + description index) -> Invocation (full content loads) -> Execution (agent uses normal tools) -> Creation (agent writes new stimpack file)

**Key properties:**
- Instruction templates that make the agent smarter
- Can include Python code via `lib/` directory (declared with `provides:` in frontmatter)
- Not required for basic operation
- Agent can create/fork/modify its own stimpacks
- Frontmatter is advisory (e.g., "requires comfyui provider"), not enforced structurally

### System Prompt

What most chats need, in this order: who the agent is and how its workspace works, choosing a medium, making and presenting work, long-running work, the tool catalog, skills, memory.

**What stays OUT:** Workflow examples, tool parameter details, lora/model lists, prompt engineering advice, edge case handling. All of that belongs in skills, stubs or help topics.


## The Flow Agent

The flow agent should adhere to the above principles with one exception: It's system prompt includes an embedded "stimpack" for working on flow programs. So the length limit does not apply, and it's OK for it to explain "how" a little bit more. It should still avoid pitfalls like lots of negative instructions, etc. Just keep this in mind when working over there.
