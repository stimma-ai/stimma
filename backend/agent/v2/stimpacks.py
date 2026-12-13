"""Stimpack index, loading, and saving.

A **stimpack** is the installable PACKAGE / marketplace unit. A **skill** is
one targeted agent capability inside it — the unit the agent discovers and
invokes, flat across packs. A stimpack holds one or more skills:

    stimpacks/
        my-stimpack/
            stimpack.json       # manifest: PACK identity (name, version, ...)
            skills/
                <skill-slug>/
                    SKILL.md    # frontmatter (incl. `environments`) + body
                    lib/        # optional Python modules for run_code
            .marketplace.json   # optional — tracks marketplace origin

Skills are **discovered** by scanning ``skills/*/SKILL.md``; targeting lives in
each skill's frontmatter (`environments:`), not the manifest. A pack
with a root ``SKILL.md`` (with or without a manifest) loads as a
single-skill stimpack — that's the format ``save_stimpack`` (user/agent
authoring) writes.

Resource types (manifest ``resources[].type``):
    skill            -> root SKILL.md declaration. FULLY WIRED.
    tool | flow | asset | model | flow_guidance
                     -> manifest schema + a lander interface are defined, but
                        the landers are stubs that log "recognized, not yet
                        loaded" until they are wired up.

Stimpacks come from two sources:
- **Local**: created by the user or agent directly on disk
- **Marketplace**: installed from stimma.ai/stimpacks, tracked via .marketplace.json
"""

import json
import os
import re
import shutil
import tempfile
import threading
import unicodedata
import uuid
import zipfile
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

from app_dirs import get_data_dir, get_profile_dir
from core.logging import get_logger
from core.profile_context import get_current_profile

log = get_logger(__name__)

SKILL_FILENAME = "SKILL.md"  # the `skill` resource document (resource type name, not the package)
SKILLS_DIRNAME = "skills"  # multi-skill layout: <pack>/skills/<slug>/SKILL.md
STIMPACK_MANIFEST = "stimpack.json"

# Container-format version this loader understands (`format` in stimpack.json;
# absent = 1). Bump when the on-disk contract changes incompatibly; newer packs
# still best-effort load with a warning so an old app degrades, not breaks.
STIMPACK_FORMAT_VERSION = 1
MARKETPLACE_SIDECAR = ".marketplace.json"
# Folders set aside (legacy installs, reset overrides) live beside stimpacks/,
# never inside it, so the loader cannot pick them up again.
ARCHIVE_DIRNAME = "archived-stimpacks"
AUTO_INSTALL_STATE_FILE = ".marketplace-auto-install-state.json"

# Resource types a stimpack manifest may declare. Only `skill` is fully wired;
# the rest have a manifest schema + a (stub) lander so the framework is in place.
RESOURCE_TYPE_SKILL = "skill"
RESOURCE_TYPE_RECIPE = "recipe"  # a Python module declaring package recipes (see packages/recipes.py)
RECIPES_DIRNAME = "recipes"  # discovered layout: <pack>/recipes/<name>.py
PALETTES_DIRNAME = "palettes"  # discovered layout: <pack>/palettes/<name>.json
KNOWN_RESOURCE_TYPES = (
    RESOURCE_TYPE_SKILL,
    RESOURCE_TYPE_RECIPE,
    "tool",
    "flow",
    "asset",
    "model",
    "flow_guidance",
)


def _title_case_from_slug(slug: str) -> str:
    """Convert a slug like 'batch-variations' to 'Batch Variations'."""
    return slug.replace("-", " ").replace("_", " ").title()


# ---------------------------------------------------------------------------
# Manifest model
# ---------------------------------------------------------------------------

@dataclass
class StimpackResource:
    """One typed resource declared by a stimpack manifest.

    ``spec`` carries the raw, type-specific manifest entry (e.g. ``path`` for a
    skill, an ``id`` for a tool/model, etc.) so landers can read whatever fields
    their type defines without the dataclass having to know them all.
    """
    type: str
    spec: dict = field(default_factory=dict)

    @property
    def path(self) -> Optional[str]:
        """Relative path within the stimpack dir for file-backed resources."""
        return self.spec.get("path")


@dataclass
class StimpackManifest:
    """Parsed ``stimpack.json`` (or a manifest derived from a bare SKILL.md)."""
    name: str
    display_name: str
    description: str
    version: str
    author: str
    tags: list[str]
    format: int = STIMPACK_FORMAT_VERSION  # container-format version
    resources: list[StimpackResource] = field(default_factory=list)

    def resources_of_type(self, resource_type: str) -> list[StimpackResource]:
        return [r for r in self.resources if r.type == resource_type]

    @property
    def resource_types(self) -> list[str]:
        return [r.type for r in self.resources]


@dataclass
class SkillEnvironments:
    """Per-skill eligibility (`environments:` frontmatter block).

    Opt-in: an absent key means the skill is not offered in that environment.
    An absent block entirely defaults to chat-only, so a skill never silently
    does nothing; flow/tool stay strict opt-in.

    ``tool`` is ``True`` (every tool) or scoped via ``tool_task_types``
    (``tool: { task_types: [...] }`` in frontmatter).
    """
    chat: bool = False
    flow: bool = False
    tool: bool = False
    tool_task_types: Optional[list[str]] = None  # None = all task types (when tool=True)

    def eligible_for_tool(self, task_types: list[str] | None) -> bool:
        """True if this skill applies to a tool with the given task types."""
        if not self.tool:
            return False
        if self.tool_task_types is None:
            return True
        return bool(set(self.tool_task_types) & set(task_types or []))

    def to_dict(self) -> dict:
        tool: bool | dict = self.tool
        if self.tool and self.tool_task_types is not None:
            tool = {"task_types": list(self.tool_task_types)}
        return {"chat": self.chat, "flow": self.flow, "tool": tool}


def _parse_environments(fm: dict) -> SkillEnvironments:
    """Parse the `environments:` frontmatter block (absent block => chat only)."""
    env = fm.get("environments")
    if not isinstance(env, dict):
        return SkillEnvironments(chat=True)
    tool_raw = env.get("tool", False)
    tool = False
    tool_task_types: Optional[list[str]] = None
    if isinstance(tool_raw, dict):
        raw_types = tool_raw.get("task_types")
        if isinstance(raw_types, list) and raw_types:
            tool = True
            tool_task_types = [str(t) for t in raw_types]
    elif tool_raw:
        tool = True
    return SkillEnvironments(
        chat=bool(env.get("chat", False)),
        flow=bool(env.get("flow", False)),
        tool=tool,
        tool_task_types=tool_task_types,
    )


@dataclass
class SkillInfo:
    """One skill inside a stimpack — the flat unit the agent discovers/invokes."""
    slug: str  # skill directory name (or frontmatter name for root skills)
    display_name: str
    description: str
    environments: SkillEnvironments
    provides: list[str]  # importable lib/ modules advertised in frontmatter
    skill_md: Path  # absolute path to this skill's SKILL.md
    dir_path: Path  # this skill's directory (contains SKILL.md + optional lib/)
    pack_name: str
    pack_display_name: str
    pack_is_marketplace: bool = False  # pack carries a marketplace sidecar (read-only to the agent)
    pack_is_dev: bool = False  # pack comes from the dev stimpacks repo
    overrides: Optional[str] = None  # qualified name of the marketplace skill this local skill shadows
    # Pack has a .marketplace.json the loader cannot read. It is still an
    # install (read-only, never a fork), so it must not shadow anything.
    pack_sidecar_unreadable: bool = False

    @property
    def is_local(self) -> bool:
        """User- or agent-authored (not a marketplace install, not the dev repo)."""
        return not self.pack_is_marketplace and not self.pack_is_dev and not self.pack_sidecar_unreadable

    @property
    def qualified_name(self) -> str:
        """Pack-qualified identity (collision-safe across packs).

        Collapses to the bare slug when the skill is named after its pack.
        """
        if self.slug == self.pack_name:
            return self.slug
        return f"{self.pack_name}/{self.slug}"


@dataclass
class MarketplaceMeta:
    """Metadata from .marketplace.json sidecar file."""
    stimpack_id: str
    name: str
    version: int
    version_id: str
    installed_at: str
    author: str
    author_avatar_key: str = ""


@dataclass
class StimpackInfo:
    name: str
    display_name: str
    description: str
    author: str  # "user" | "agent" | "marketplace"
    tags: list[str]
    path: Path  # the stimpack's primary file (stimpack.json if present, else SKILL.md)
    dir_path: Path  # the stimpack's directory
    tier: str  # "local" | "marketplace"
    manifest: StimpackManifest
    skills: list[SkillInfo] = field(default_factory=list)
    provides: list[str] = field(default_factory=list)  # union of skills' provides
    marketplace: Optional[MarketplaceMeta] = None
    is_dev: bool = False  # Loaded from the dev_stimpacks_dir override (shadows profile copy)
    # .marketplace.json present but unreadable; its raw JSON when it parsed at all.
    sidecar_unreadable: bool = False
    raw_sidecar: Optional[dict] = None

    @property
    def dir(self) -> Path:
        """The stimpack's directory."""
        return self.dir_path

    @property
    def is_marketplace(self) -> bool:
        """True if installed from marketplace and not locally modified."""
        return self.marketplace is not None

    @property
    def skill_md_path(self) -> Optional[Path]:
        """Absolute path to the first skill's SKILL.md, if any (legacy convenience)."""
        return self.skills[0].skill_md if self.skills else None


@dataclass
class StimpackContent:
    info: StimpackInfo
    content: str  # the first skill's markdown body (without frontmatter)


@dataclass
class SkillContent:
    """A loaded skill: its info, owning pack, and markdown body."""
    skill: SkillInfo
    pack: StimpackInfo
    content: str  # markdown body (without frontmatter)

    def injection_text(self) -> str:
        """Context shared by agent and manual activation, including companion file access."""
        from .tools._workspace_files import SKILL_RESOURCES

        header = f"## Skill: {self.skill.display_name}"
        if self.skill.overrides:
            header += f" (your version, overrides {self.skill.overrides})"
        relative_dir = self.skill.dir_path.relative_to(self.pack.dir_path).as_posix()
        resource_dir = f"{SKILL_RESOURCES}/{self.pack.name}"
        if relative_dir != ".":
            resource_dir += f"/{relative_dir}"
        modules = sorted(_skill_lib_modules(self.skill.dir_path))
        module_help = ("\n\nPython modules available directly in run_code/run_file: "
                       + ", ".join(f"`{name}`" for name in modules)
                       + ". Import them there; shell Python does not load skill modules. "
                       + "Read their API source under the resource directory’s lib/ folder.") if modules else ""
        return (
            f"{header}\n\nSkill resource directory: `{resource_dir}/` (read-only). "
            "Resolve relative paths in this skill from that directory. "
            "Use read_file to read files and glob with this directory as path to find them."
            f"{module_help}\n\n{self.content}"
        )


# ---------------------------------------------------------------------------
# Resource landers
#
# A lander knows how to "land" (activate) one resource type when a stimpack is
# invoked. Only the skill lander is fully wired; the others are stubs so the
# framework + registry exist and new resource types can be added incrementally.
# ---------------------------------------------------------------------------

@dataclass
class LanderResult:
    """What a lander contributes when its resource is activated."""
    injection: Optional[str] = None  # markdown to inject into the conversation (skill)
    lib_modules: dict[str, Path] = field(default_factory=dict)  # {module: lib_dir} (skill)
    note: Optional[str] = None  # human-readable status (stub landers)


class ResourceLander(ABC):
    """Interface for activating a stimpack resource of a given type."""

    type: str = ""

    @abstractmethod
    def load(self, info: "StimpackInfo", resource: "StimpackResource") -> LanderResult:
        ...


def _skill_lib_modules(skill_dir: Path) -> dict[str, Path]:
    """Importable modules from a skill's lib/ directory.

    Each top-level package (dir with __init__.py) or module (.py file)
    directly inside lib/ becomes importable in run_code.
    """
    lib_dir = skill_dir / "lib"
    if not lib_dir.is_dir():
        return {}
    module_paths: dict[str, Path] = {}
    for child in lib_dir.iterdir():
        if child.is_dir() and (child / "__init__.py").exists():
            module_paths[child.name] = lib_dir
        elif child.is_file() and child.suffix == ".py" and child.stem != "__init__":
            module_paths[child.stem] = lib_dir
    return module_paths


def _read_skill_body(skill_md: Path) -> Optional[str]:
    """Read a SKILL.md and return its markdown body (frontmatter stripped)."""
    if not skill_md.is_file():
        return None
    try:
        text = skill_md.read_text(encoding="utf-8")
        _, body = _parse_frontmatter(text, skill_md)
        return body
    except Exception as e:  # pragma: no cover - defensive
        log.warning(f"Failed to read skill {skill_md}: {e}")
        return None


class SkillLander(ResourceLander):
    """Fully-wired lander for the `skill` resource: inject SKILL.md + lib/ modules."""

    type = RESOURCE_TYPE_SKILL

    def load(self, info: "StimpackInfo", resource: "StimpackResource") -> LanderResult:
        skill_md = info.dir_path / (resource.path or SKILL_FILENAME)
        injection = _read_skill_body(skill_md)
        return LanderResult(
            injection=injection, lib_modules=_skill_lib_modules(skill_md.parent)
        )

    def load_skill(self, skill: "SkillInfo") -> LanderResult:
        """Land one skill: its SKILL.md body + its lib/ modules."""
        return LanderResult(
            injection=_read_skill_body(skill.skill_md),
            lib_modules=_skill_lib_modules(skill.dir_path),
        )


class _StubLander(ResourceLander):
    """Placeholder lander: recognizes a resource type but does not load it yet."""

    def __init__(self, resource_type: str):
        self.type = resource_type

    def load(self, info: "StimpackInfo", resource: "StimpackResource") -> LanderResult:
        note = f"'{self.type}' resource in stimpack '{info.name}' recognized, not yet loaded"
        log.info(note)
        return LanderResult(note=note)


_LANDERS: dict[str, ResourceLander] = {}


def register_lander(lander: ResourceLander) -> None:
    _LANDERS[lander.type] = lander


def get_lander(resource_type: str) -> Optional[ResourceLander]:
    return _LANDERS.get(resource_type)


class RecipeLander(ResourceLander):
    """Lander for the `recipe` resource: a Python module declaring package recipes.

    Recipes are discovered from ``recipes/*.py`` without a declaration, the way
    skills are discovered from ``skills/``; a declared resource only adds a
    module outside that directory. Loading is done by ``packages.recipes`` on
    demand, so landing just checks that the file exists.
    """

    type = RESOURCE_TYPE_RECIPE

    def load(self, info: "StimpackInfo", resource: "StimpackResource") -> LanderResult:
        path = info.dir_path / (resource.path or "")
        if not resource.path or not path.is_file():
            return LanderResult(note=f"recipe resource in stimpack '{info.name}' has no file at {resource.path!r}")
        return LanderResult(note=f"recipe module {resource.path} available")


# Register the skill and recipe landers (wired) + stubs for the remaining known types.
register_lander(SkillLander())
register_lander(RecipeLander())
for _t in KNOWN_RESOURCE_TYPES:
    if _t not in (RESOURCE_TYPE_SKILL, RESOURCE_TYPE_RECIPE):
        register_lander(_StubLander(_t))


# Module-level cache keyed by profile_id
_cache: dict[str, list[StimpackInfo]] = {}


def _invalidate_cache(profile_id: Optional[str] = None) -> None:
    global _cache
    if profile_id:
        _cache.pop(profile_id, None)
    else:
        _cache.clear()
    try:
        # Fluent's vocabulary comes from stimma-essentials: re-choose it with the packs.
        from prompt_programs.vocab_source import invalidate
        invalidate(profile_id)
    except Exception:
        pass


def get_user_stimpacks_dir(profile_id: Optional[str] = None) -> Path:
    if not profile_id:
        profile_id = get_current_profile()
    d = get_profile_dir(profile_id=profile_id) / "stimpacks"
    d.mkdir(parents=True, exist_ok=True)
    # One-time migration: move contents from the old per-profile skills/ dir
    _maybe_migrate_from_skills_dir(d)
    return d


def get_stimpack_assets_dir(name: str, profile_id: Optional[str] = None) -> Path:
    """Return the assets directory for a stimpack (its own directory)."""
    if not profile_id:
        profile_id = get_current_profile()
    # Assets live alongside the manifest/SKILL.md in the stimpack's directory
    d = get_user_stimpacks_dir(profile_id) / _slugify(name)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _iter_stimpack_dirs(base_dir: Path):
    """Yield stimpack directories (dirs containing a manifest or a SKILL.md)."""
    if not base_dir.is_dir():
        return
    for child in sorted(base_dir.iterdir()):
        # Dot folders are in-flight install staging/backup copies, never packs.
        if child.name.startswith("."):
            continue
        if child.is_dir() and (
            (child / STIMPACK_MANIFEST).is_file() or (child / SKILL_FILENAME).is_file()
        ):
            yield child


_dev_dir_logged: Optional[str] = None


def _dev_stimpacks_dir() -> Optional[Path]:
    """Return the configured dev stimpacks override directory, if set and present.

    When configured (`dev_stimpacks_dir`), stimpacks here are the authority for
    built-in stimpacks: they shadow same-named stimpacks in the profile dir, so
    editing the stimma-skills repo is picked up live with no publish/install
    round trip.
    """
    global _dev_dir_logged
    try:
        from config import get_settings
        raw = get_settings().dev_stimpacks_dir
    except Exception:
        return None
    if not raw:
        return None
    p = Path(os.path.expanduser(raw))
    if not p.is_dir():
        if _dev_dir_logged != str(p):
            log.warning(f"dev_stimpacks_dir is set but not a directory: {p}")
            _dev_dir_logged = str(p)
        return None
    if _dev_dir_logged != str(p):
        log.info(f"dev stimpacks override active: {p} (shadows profile stimpacks by name)")
        _dev_dir_logged = str(p)
        _track_dev_stimpacks_enabled(p)
    return p


def _track_dev_stimpacks_enabled(dev_dir: Path) -> None:
    """Emit dev_stimpacks_enabled {stimpackCount} on the configuration *transition*.

    A state file remembers the last-seen dev dir so per-launch re-detection
    doesn't re-fire (per-launch state is session_started.stimpackCounts.dev).
    Count only — nothing identifying.
    """
    try:
        import app_dirs
        state_path = app_dirs.get_data_dir() / "dev_stimpacks_state"
        previous = state_path.read_text(encoding="utf-8").strip() if state_path.exists() else ""
        current = str(dev_dir)
        if previous == current:
            return
        state_path.write_text(current, encoding="utf-8")
        stimpack_count = sum(1 for _ in _iter_stimpack_dirs(dev_dir))
        from telemetry import get_telemetry_client
        get_telemetry_client().track(
            "dev_stimpacks_enabled", {"stimpackCount": stimpack_count}, category="stimpacks"
        )
    except Exception:
        pass


def _iter_effective_stimpack_dirs(profile_id: str):
    """Yield (stimpack_dir, is_dev) for all stimpack dirs, dev override first.

    Dev stimpacks are yielded before profile stimpacks, so callers that resolve
    by name (load_stimpack, package_stimpack_as_zip) naturally prefer the dev
    copy. Shadowing is by stimpack *name* rather than directory name —
    list_installed_stimpacks dedupes by name, keeping the dev copy — because a
    stimpack's directory name may differ from its manifest name.
    """
    dev_dir = _dev_stimpacks_dir()
    if dev_dir:
        for p in _iter_stimpack_dirs(dev_dir):
            yield p, True
    for p in _iter_stimpack_dirs(get_user_stimpacks_dir(profile_id)):
        yield p, False


def _maybe_migrate_from_skills_dir(profile_stimpacks_dir: Path) -> None:
    """One-time migration: move an old per-profile skills/ dir into stimpacks/.

    Earlier builds stored installable packages under <profile>/skills/. If the
    new stimpacks/ dir is empty and a populated skills/ dir exists alongside it,
    move the package directories over so installs survive the rename.
    """
    try:
        if any(_iter_stimpack_dirs(profile_stimpacks_dir)):
            return  # already has stimpacks
        legacy = profile_stimpacks_dir.parent / "skills"
        if not legacy.is_dir():
            return
        moved = 0
        for child in legacy.iterdir():
            dest = profile_stimpacks_dir / child.name
            if dest.exists():
                continue
            shutil.move(str(child), str(dest))
            moved += 1
        if moved:
            log.info(f"Migrated {moved} package(s) from {legacy} to {profile_stimpacks_dir}")
    except Exception as e:  # pragma: no cover - defensive
        log.warning(f"Stimpack dir migration skipped: {e}")


def _slugify(name: str) -> str:
    """Convert a stimpack name to a safe filename slug."""
    # Normalize unicode, lowercase, replace non-alphanum with hyphens
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^\w\s-]", "", s).strip().lower()
    s = re.sub(r"[-\s]+", "-", s)
    return s or "stimpack"


def _parse_frontmatter(text: str, path: Path) -> tuple[dict, str]:
    """Parse YAML frontmatter from markdown text.

    Returns (metadata_dict, body_without_frontmatter).
    Falls back to directory-name-based metadata if malformed.
    """
    # Use parent dir name as fallback (since the file is typically SKILL.md)
    fallback_name = path.parent.name if path.name == SKILL_FILENAME else path.stem

    if not text.startswith("---"):
        return {"name": fallback_name}, text

    parts = text.split("---", 2)
    if len(parts) < 3:
        return {"name": fallback_name}, text

    try:
        meta = yaml.safe_load(parts[1])
        if not isinstance(meta, dict):
            meta = {"name": fallback_name}
    except yaml.YAMLError:
        meta = {"name": fallback_name}

    body = parts[2].lstrip("\n")
    return meta, body


# ---------------------------------------------------------------------------
# Manifest loading / derivation
# ---------------------------------------------------------------------------

def _build_resources(raw_resources: list) -> list[StimpackResource]:
    resources: list[StimpackResource] = []
    for entry in raw_resources or []:
        if not isinstance(entry, dict):
            continue
        rtype = entry.get("type")
        if not rtype:
            continue
        if rtype not in KNOWN_RESOURCE_TYPES:
            log.warning(f"Unknown stimpack resource type '{rtype}' — ignoring")
            continue
        resources.append(StimpackResource(type=rtype, spec=entry))
    return resources


def _parse_manifest(manifest_path: Path, stimpack_dir: Path) -> Optional[StimpackManifest]:
    """Parse a stimpack.json manifest, filling defaults from a skill resource."""
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning(f"Failed to read stimpack manifest {manifest_path}: {e}")
        return None
    if not isinstance(data, dict):
        log.warning(f"Stimpack manifest {manifest_path} is not an object")
        return None

    resources = _build_resources(data.get("resources", []))
    # A manifest with no declared resources but a SKILL.md present still gets a
    # skill resource so the pack is usable.
    if not resources and (stimpack_dir / SKILL_FILENAME).is_file():
        resources = [StimpackResource(type=RESOURCE_TYPE_SKILL, spec={"type": RESOURCE_TYPE_SKILL, "path": SKILL_FILENAME})]

    try:
        pack_format = int(data.get("format", STIMPACK_FORMAT_VERSION))
    except (TypeError, ValueError):
        pack_format = STIMPACK_FORMAT_VERSION
    if pack_format > STIMPACK_FORMAT_VERSION:
        log.warning(
            f"Stimpack {manifest_path} declares format {pack_format}, newer than the "
            f"supported {STIMPACK_FORMAT_VERSION} — loading best-effort; consider updating Stimma"
        )

    name = data.get("name") or stimpack_dir.name
    # Fall back to skill-resource frontmatter for human-facing metadata.
    fm: dict = {}
    skill_res = next((r for r in resources if r.type == RESOURCE_TYPE_SKILL), None)
    if skill_res is not None:
        skill_md = stimpack_dir / (skill_res.path or SKILL_FILENAME)
        if skill_md.is_file():
            try:
                fm, _ = _parse_frontmatter(skill_md.read_text(encoding="utf-8"), skill_md)
            except Exception:
                fm = {}

    return StimpackManifest(
        name=name,
        display_name=data.get("display_name") or fm.get("display_name") or _title_case_from_slug(name),
        description=data.get("description") or fm.get("description", ""),
        version=str(data.get("version", "1")),
        author=data.get("author") or fm.get("author", ""),
        tags=data.get("tags") or fm.get("tags", []) or [],
        format=pack_format,
        resources=resources,
    )


def _derive_manifest_from_skill_md(skill_md: Path, stimpack_dir: Path) -> StimpackManifest:
    """Derive a default single-`skill` manifest from a bare SKILL.md."""
    try:
        fm, _ = _parse_frontmatter(skill_md.read_text(encoding="utf-8"), skill_md)
    except Exception:
        fm = {}
    name = fm.get("name", stimpack_dir.name)
    return StimpackManifest(
        name=name,
        display_name=fm.get("display_name", _title_case_from_slug(name)),
        description=fm.get("description", ""),
        version=str(fm.get("version", "1")),
        author=fm.get("author", ""),
        tags=fm.get("tags", []) or [],
        resources=[StimpackResource(type=RESOURCE_TYPE_SKILL, spec={"type": RESOURCE_TYPE_SKILL, "path": SKILL_FILENAME})],
    )


def _load_or_derive_manifest(stimpack_dir: Path) -> Optional[StimpackManifest]:
    manifest_path = stimpack_dir / STIMPACK_MANIFEST
    if manifest_path.is_file():
        return _parse_manifest(manifest_path, stimpack_dir)
    skill_md = stimpack_dir / SKILL_FILENAME
    if skill_md.is_file():
        return _derive_manifest_from_skill_md(skill_md, stimpack_dir)
    return None


_unreadable_sidecars_logged: set[str] = set()


def _read_sidecar(stimpack_dir: Path) -> tuple[Optional[MarketplaceMeta], bool, Optional[dict]]:
    """Read .marketplace.json: (meta, present_but_unreadable, raw_json).

    An unreadable sidecar still marks the folder as an install. Callers must
    never fall back to treating it as the user's own pack, or a stale install
    would silently override the current one.
    """
    sidecar_path = stimpack_dir / MARKETPLACE_SIDECAR
    if not sidecar_path.is_file():
        return None, False, None
    raw: Optional[dict] = None
    try:
        data = json.loads(sidecar_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            raw = data
        meta = MarketplaceMeta(
            stimpack_id=data["stimpackId"],
            name=data["name"],
            version=data["version"],
            version_id=data["versionId"],
            installed_at=data.get("installedAt", ""),
            author=data.get("author", ""),
            author_avatar_key=data.get("authorAvatarKey", ""),
        )
        return meta, False, raw
    except Exception as e:
        key = str(sidecar_path)
        if key not in _unreadable_sidecars_logged:
            _unreadable_sidecars_logged.add(key)
            log.warning(
                f"Stimpack folder '{stimpack_dir.name}' has an unreadable marketplace record "
                f"({sidecar_path}: {type(e).__name__}: {e}); keeping it read-only and not letting "
                "it override any other skill"
            )
        return None, True, raw


def write_marketplace_sidecar(
    stimpack_dir: Path,
    stimpack_id: str,
    name: str,
    version: int,
    version_id: str,
    author: str,
    author_avatar_key: str = "",
) -> None:
    """Write .marketplace.json sidecar to a stimpack directory."""
    from datetime import datetime, timezone
    sidecar_path = stimpack_dir / MARKETPLACE_SIDECAR
    data = {
        "stimpackId": stimpack_id,
        "name": name,
        "version": version,
        "versionId": version_id,
        "installedAt": datetime.now(timezone.utc).isoformat(),
        "author": author,
        "authorAvatarKey": author_avatar_key,
    }
    sidecar_path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _get_auto_install_state_path(profile_id: Optional[str] = None) -> Path:
    """Return the per-profile state file for marketplace auto-installs."""
    if not profile_id:
        profile_id = get_current_profile()
    return get_profile_dir(profile_id=profile_id) / AUTO_INSTALL_STATE_FILE


def _load_auto_install_state(profile_id: Optional[str] = None) -> dict[str, list[str]]:
    """Load per-profile auto-install state."""
    state_path = _get_auto_install_state_path(profile_id)
    if not state_path.is_file():
        return {"installed": [], "removed": []}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning(f"Failed to read auto-install state {state_path}: {e}")
        return {"installed": [], "removed": []}

    installed = data.get("installed", [])
    removed = data.get("removed", [])
    if not isinstance(installed, list):
        installed = []
    if not isinstance(removed, list):
        removed = []
    return {
        "installed": [str(name) for name in installed],
        "removed": [str(name) for name in removed],
    }


def _write_auto_install_state(state: dict[str, list[str]], profile_id: Optional[str] = None) -> None:
    """Persist per-profile auto-install state."""
    state_path = _get_auto_install_state_path(profile_id)
    normalized = {
        "installed": sorted({str(name) for name in state.get("installed", []) if str(name).strip()}),
        "removed": sorted({str(name) for name in state.get("removed", []) if str(name).strip()}),
    }
    state_path.write_text(json.dumps(normalized, indent=2), encoding="utf-8")


def should_auto_install_stimpack(name: str, profile_id: Optional[str] = None) -> bool:
    """Return True if this profile should still receive the named auto-install stimpack."""
    installed_stimpacks = {s.name for s in list_installed_stimpacks(profile_id=profile_id)}
    if name in installed_stimpacks:
        return False

    state = _load_auto_install_state(profile_id=profile_id)
    if name in state["removed"]:
        return False
    if name in state["installed"]:
        return False
    return True


def record_auto_installed_stimpack(name: str, profile_id: Optional[str] = None) -> None:
    """Record that a marketplace stimpack was auto-installed for this profile."""
    state = _load_auto_install_state(profile_id=profile_id)
    state["installed"] = [n for n in state["installed"] if n != name]
    state["removed"] = [n for n in state["removed"] if n != name]
    state["installed"].append(name)
    _write_auto_install_state(state, profile_id=profile_id)


def record_removed_auto_installed_stimpack(name: str, profile_id: Optional[str] = None) -> None:
    """Record that the user removed a marketplace stimpack that should not be reinstalled."""
    state = _load_auto_install_state(profile_id=profile_id)
    state["removed"] = [n for n in state["removed"] if n != name]
    state["removed"].append(name)
    _write_auto_install_state(state, profile_id=profile_id)


def _parse_skill_dir(
    skill_dir: Path,
    skill_md: Path,
    pack_name: str,
    pack_display_name: str,
    slug: Optional[str] = None,
) -> Optional[SkillInfo]:
    """Parse one skill's SKILL.md into a SkillInfo."""
    try:
        fm, _ = _parse_frontmatter(skill_md.read_text(encoding="utf-8"), skill_md)
    except Exception as e:
        log.warning(f"Failed to parse skill frontmatter {skill_md}: {e}")
        return None
    resolved_slug = slug or fm.get("name") or skill_dir.name
    return SkillInfo(
        slug=str(resolved_slug),
        display_name=fm.get("display_name") or _title_case_from_slug(str(resolved_slug)),
        description=fm.get("description", "") or "",
        environments=_parse_environments(fm),
        provides=fm.get("provides", []) or [],
        skill_md=skill_md,
        dir_path=skill_dir,
        pack_name=pack_name,
        pack_display_name=pack_display_name,
    )


def _discover_skills(stimpack_dir: Path, manifest: StimpackManifest) -> list[SkillInfo]:
    """Discover a pack's skills.

    Primary layout: ``skills/<slug>/SKILL.md`` — one skill per subfolder, slug
    from the folder name. Root layout: manifest-declared `skill` resources
    (typically a root SKILL.md), slug from frontmatter name (falling back to
    the pack name).
    """
    skills: list[SkillInfo] = []
    skills_root = stimpack_dir / SKILLS_DIRNAME
    if skills_root.is_dir():
        for child in sorted(skills_root.iterdir()):
            skill_md = child / SKILL_FILENAME
            if child.is_dir() and skill_md.is_file():
                skill = _parse_skill_dir(
                    child, skill_md, manifest.name, manifest.display_name, slug=child.name
                )
                if skill:
                    skills.append(skill)
    if skills:
        return skills

    # Manifest-declared skill resources rooted in the pack dir.
    for resource in manifest.resources_of_type(RESOURCE_TYPE_SKILL):
        skill_md = stimpack_dir / (resource.path or SKILL_FILENAME)
        if not skill_md.is_file():
            continue
        skill = _parse_skill_dir(
            skill_md.parent, skill_md, manifest.name, manifest.display_name
        )
        if skill:
            skills.append(skill)
    return skills


def _parse_stimpack_dir(stimpack_dir: Path, is_dev: bool = False) -> Optional[StimpackInfo]:
    """Parse a stimpack directory into StimpackInfo via its (loaded/derived) manifest."""
    manifest = _load_or_derive_manifest(stimpack_dir)
    if manifest is None:
        return None

    marketplace, sidecar_unreadable, raw_sidecar = _read_sidecar(stimpack_dir)
    tier = "marketplace" if (marketplace or sidecar_unreadable) else "local"
    author = manifest.author or ("marketplace" if (marketplace or sidecar_unreadable) else "user")

    skills = _discover_skills(stimpack_dir, manifest)

    # `provides` (advertised importable lib modules) is the union across skills.
    provides: list[str] = []
    for skill in skills:
        skill.pack_is_marketplace = marketplace is not None
        skill.pack_is_dev = is_dev
        skill.pack_sidecar_unreadable = sidecar_unreadable
        for module in skill.provides:
            if module not in provides:
                provides.append(module)

    manifest_path = stimpack_dir / STIMPACK_MANIFEST
    primary = manifest_path if manifest_path.is_file() else (stimpack_dir / SKILL_FILENAME)

    return StimpackInfo(
        name=manifest.name,
        display_name=manifest.display_name,
        description=manifest.description,
        author=author,
        tags=manifest.tags,
        path=primary,
        dir_path=stimpack_dir,
        tier=tier,
        manifest=manifest,
        skills=skills,
        provides=provides,
        marketplace=marketplace,
        is_dev=is_dev,
        sidecar_unreadable=sidecar_unreadable,
        raw_sidecar=raw_sidecar,
    )


# ---------------------------------------------------------------------------
# Stimpack listing and loading
# ---------------------------------------------------------------------------

def list_installed_stimpacks(profile_id: Optional[str] = None) -> list[StimpackInfo]:
    """Return all stimpacks visible in the user's profile (dev override shadows profile)."""
    if not profile_id:
        profile_id = get_current_profile()

    if profile_id not in _legacy_migration_checked:
        _legacy_migration_checked.add(profile_id)
        try:
            migrate_legacy_marketplace_installs(profile_id)
        except Exception as e:  # pragma: no cover - defensive; never block listing
            log.warning(f"Legacy stimpack migration skipped for profile {profile_id}: {e}")

    result = []
    seen: set[str] = set()
    for stimpack_dir, is_dev in _iter_effective_stimpack_dirs(profile_id):
        info = _parse_stimpack_dir(stimpack_dir, is_dev=is_dev)
        if not info or info.name in seen:
            continue
        seen.add(info.name)
        result.append(info)
    return result


def list_stimpacks(profile_id: Optional[str] = None) -> list[StimpackInfo]:
    """List all installed stimpacks. Alias for list_installed_stimpacks."""
    return list_installed_stimpacks(profile_id=profile_id)


def telemetry_stimpack_source(info: Optional[StimpackInfo]) -> str:
    """Closed telemetry enum ``marketplace | dev | builtin`` for a stimpack.

    ``dev`` covers both the dev_stimpacks_dir override and user/agent-authored
    stimpacks (the "people building their own" signal). Stimpack names pass to
    telemetry only when the source is ``marketplace`` (D17 — dev/user stimpack
    names are user content).
    """
    if info is None:
        return "dev"
    if info.is_dev:
        return "dev"
    if info.is_marketplace:
        return "marketplace"
    if info.author in ("user", "agent"):
        return "dev"
    return "builtin"


def load_stimpack(name: str, profile_id: Optional[str] = None) -> Optional[StimpackContent]:
    """Load a stimpack by name and return its first skill's content.

    Pack-level convenience for management surfaces (settings CRUD). Runtime
    activation goes through ``load_skill`` — the agent invokes skills, flat.
    Stimpacks without skills return empty content.
    """
    if not profile_id:
        profile_id = get_current_profile()

    for stimpack_dir, is_dev in _iter_effective_stimpack_dirs(profile_id):
        info = _parse_stimpack_dir(stimpack_dir, is_dev=is_dev)
        if info and info.name == name:
            content = ""
            lander = get_lander(RESOURCE_TYPE_SKILL)
            if info.skills and isinstance(lander, SkillLander):
                result = lander.load_skill(info.skills[0])
                content = result.injection or ""
            # Run stub landers for non-skill resources so they are logged.
            for resource in info.manifest.resources:
                if resource.type == RESOURCE_TYPE_SKILL:
                    continue
                stub = get_lander(resource.type)
                if stub is not None:
                    stub.load(info, resource)
            return StimpackContent(info=info, content=content)
    return None


# ---------------------------------------------------------------------------
# Flat skill listing and loading (the agent-facing surface)
# ---------------------------------------------------------------------------

def _split_shadowed(
    packs: list[StimpackInfo], profile_id: Optional[str] = None,
) -> tuple[list[SkillInfo], list[tuple[SkillInfo, SkillInfo]]]:
    """Apply skill-level precedence: local (user/agent) beats marketplace by slug.

    Dev-repo packs already shadow profile packs by *pack* name upstream; this
    is the finer rule that lets a fork at ``skills/<slug>/`` take over a
    marketplace skill of the same slug everywhere (reminders, menus, tool
    surfaces, invoke by either name). Returns (visible_skills, hidden) where
    hidden pairs each shadowed marketplace skill with the fork that hides it.
    Two *local* skills with one slug are not a fork — both stay visible and
    bare-name lookup stays ambiguous.
    """
    from skill_workspace import settings
    disabled = set(settings(profile_id or get_current_profile()).get("disabled", []))
    all_skills = [skill for pack in packs for skill in pack.skills
                  if skill.qualified_name not in disabled]
    # A pack with an unreadable sidecar is an install, not a fork: it never
    # shadows, and it yields to any readable install or dev skill of its slug.
    installed_slugs = {
        skill.slug for skill in all_skills
        if (skill.pack_is_marketplace or skill.pack_is_dev) and not skill.pack_sidecar_unreadable
    }
    all_skills = [
        skill for skill in all_skills
        if not (skill.pack_sidecar_unreadable and skill.slug in installed_slugs)
    ]
    forks_by_slug: dict[str, list[SkillInfo]] = {}
    for skill in all_skills:
        if skill.is_local:
            forks_by_slug.setdefault(skill.slug, []).append(skill)
    visible: list[SkillInfo] = []
    hidden: list[tuple[SkillInfo, SkillInfo]] = []
    for skill in all_skills:
        forks = forks_by_slug.get(skill.slug) if skill.pack_is_marketplace or skill.pack_is_dev else None
        if forks:
            fork = forks[0]
            if fork.overrides is None:
                fork.overrides = skill.qualified_name
            hidden.append((skill, fork))
        else:
            visible.append(skill)
    return visible, hidden


def list_skills(profile_id: Optional[str] = None) -> list[SkillInfo]:
    """Return all skills across installed stimpacks, flat, with precedence applied.

    A local skill shadows a marketplace skill of the same slug (see
    ``_split_shadowed``); the shadowed one is omitted here.
    """
    visible, _ = _split_shadowed(list_installed_stimpacks(profile_id=profile_id), profile_id)
    return visible


def shadowed_skills(profile_id: Optional[str] = None) -> list[tuple[SkillInfo, SkillInfo]]:
    """(marketplace skill, local fork) pairs where the fork hides the original."""
    _, hidden = _split_shadowed(list_installed_stimpacks(profile_id=profile_id), profile_id)
    return hidden


def find_skill(
    name: str, profile_id: Optional[str] = None
) -> Optional[tuple[StimpackInfo, SkillInfo]]:
    """Resolve a skill by pack-qualified name, or by bare slug when unique.

    Precedence applies: a local fork answers to both its own name and the
    qualified name of the marketplace skill it shadows. Pack names are not
    aliases for differently named skills.
    """
    if not name:
        return None
    packs = list_installed_stimpacks(profile_id=profile_id)
    packs_by_name = {pack.name: pack for pack in packs}
    visible, hidden = _split_shadowed(packs, profile_id)

    def _pair(skill: SkillInfo) -> tuple[StimpackInfo, SkillInfo]:
        return packs_by_name[skill.pack_name], skill

    for skill in visible:
        if skill.qualified_name == name:
            return _pair(skill)
    for original, fork in hidden:
        if original.qualified_name == name:
            return _pair(fork)
    bare_matches = [skill for skill in visible if skill.slug == name]
    if len(bare_matches) == 1:
        return _pair(bare_matches[0])
    if len(bare_matches) > 1:
        log.warning(f"Skill name '{name}' is ambiguous across packs — use the qualified name")
        return None
    return None


def marketplace_pack_dir_names(profile_id: Optional[str] = None) -> set[str]:
    """Directory names under the profile stimpacks dir that are marketplace installs.

    Judged by the folder's own sidecar file, readable or not, so an install
    hidden from listing (same pack name as another) is still read-only.
    """
    if not profile_id:
        profile_id = get_current_profile()
    root = get_user_stimpacks_dir(profile_id)
    return {d.name for d in root.iterdir() if d.is_dir() and (d / MARKETPLACE_SIDECAR).is_file()}


# ---------------------------------------------------------------------------
# Legacy installs, overrides and reset
# ---------------------------------------------------------------------------

_legacy_migration_checked: set[str] = set()


def _archive_root(profile_id: str) -> Path:
    return get_user_stimpacks_dir(profile_id).parent / ARCHIVE_DIRNAME


def _archive_path(src: Path, profile_id: str, reason: str) -> Path:
    """Move ``src`` into the profile's archive folder; return where it went."""
    from datetime import datetime, timezone
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest_parent = _archive_root(profile_id) / f"{reason}-{stamp}"
    dest_parent.mkdir(parents=True, exist_ok=True)
    dest = dest_parent / src.name
    n = 1
    while dest.exists():
        n += 1
        dest = dest_parent / f"{src.name}-{n}"
    shutil.move(str(src), str(dest))
    return dest


def _is_legacy_sidecar(raw: Optional[dict]) -> bool:
    """The pre-stimpack per-skill marketplace record: skillId, no stimpackId, our author."""
    return (
        isinstance(raw, dict)
        and "skillId" in raw
        and "stimpackId" not in raw
        and raw.get("author") == "stimma-team"
    )


def migrate_legacy_marketplace_installs(profile_id: Optional[str] = None) -> list[Path]:
    """Archive old per-skill marketplace installs that a current pack now provides.

    Early builds installed each built-in skill as its own pack with a
    ``skillId`` sidecar. Once the same skill ships inside a current pack
    (e.g. stimma-essentials), the old copy is stale; it is moved to the
    profile's archive folder, never deleted. Idempotent: archived folders
    are gone from stimpacks/, so a rerun finds nothing.
    """
    if not profile_id:
        profile_id = get_current_profile()
    parsed: list[StimpackInfo] = []
    for stimpack_dir, is_dev in _iter_effective_stimpack_dirs(profile_id):
        info = _parse_stimpack_dir(stimpack_dir, is_dev=is_dev)
        if info:
            parsed.append(info)
    current = [p for p in parsed if (p.marketplace is not None or p.is_dev)]
    current_names = {p.name for p in current}
    current_slugs = {s.slug for p in current for s in p.skills}
    archived: list[Path] = []
    for info in parsed:
        if info.is_dev or not info.sidecar_unreadable or not _is_legacy_sidecar(info.raw_sidecar):
            continue
        raw = info.raw_sidecar or {}
        names = {info.name, info.dir_path.name, str(raw.get("name", ""))}
        slugs = {s.slug for s in info.skills}
        if not (names & current_names or (names | slugs) & current_slugs):
            continue
        dest = _archive_path(info.dir_path, profile_id, "legacy")
        log.info(
            f"Archived legacy marketplace install '{info.dir_path.name}' (profile {profile_id}): "
            f"a current stimpack provides it now; moved to {dest}"
        )
        archived.append(dest)
    if archived:
        _invalidate_cache(profile_id)
    return archived


def list_overrides(profile_id: Optional[str] = None) -> list[dict]:
    """Local skills that replace a built-in (marketplace) skill, for Settings and logs."""
    packs = list_installed_stimpacks(profile_id=profile_id)
    packs_by_name = {pack.name: pack for pack in packs}
    _, hidden = _split_shadowed(packs, profile_id)
    out = []
    for original, fork in hidden:
        fork_pack = packs_by_name.get(fork.pack_name)
        if fork_pack is None or fork_pack.is_dev:
            continue
        out.append({
            "name": fork.qualified_name,
            "display_name": fork.display_name,
            "overrides": original.qualified_name,
            "original_display_name": original.display_name,
            "original_pack_display_name": original.pack_display_name,
        })
    return out


def log_active_overrides(profile_id: Optional[str] = None) -> list[dict]:
    """One warning per profile listing local skills that hide a built-in one."""
    if not profile_id:
        profile_id = get_current_profile()
    overrides = list_overrides(profile_id=profile_id)
    if overrides:
        joined = ", ".join(f"{o['name']} (overrides {o['overrides']})" for o in overrides)
        log.warning(
            f"Profile {profile_id}: {len(overrides)} local skill(s) override built-in skills "
            f"and do not receive updates: {joined}"
        )
    return overrides


def reset_override(name: str, profile_id: Optional[str] = None) -> Optional[Path]:
    """Archive the local skill that overrides a built-in one, restoring the original.

    ``name`` is the override's qualified name or the qualified name of the
    built-in skill it hides. Archives the whole pack when the override is its
    only skill, otherwise just the skill's folder. Returns the archive path,
    or None when ``name`` is not an active override.
    """
    if not profile_id:
        profile_id = get_current_profile()
    packs = list_installed_stimpacks(profile_id=profile_id)
    packs_by_name = {pack.name: pack for pack in packs}
    _, hidden = _split_shadowed(packs, profile_id)
    for original, fork in hidden:
        if name not in (fork.qualified_name, original.qualified_name):
            continue
        pack = packs_by_name.get(fork.pack_name)
        if pack is None or pack.is_dev:
            return None
        fork_dir = fork.dir_path.resolve()
        shares_dir = any(
            s is not fork and (s.dir_path.resolve() == fork_dir or fork_dir in s.dir_path.resolve().parents)
            for s in pack.skills
        )
        if len(pack.skills) <= 1:
            target = pack.dir_path
        elif shares_dir:
            target = fork.skill_md  # other skills live in this folder; set aside just this one
        else:
            target = fork.dir_path
        root = get_user_stimpacks_dir(profile_id).resolve()
        if not target.resolve().is_relative_to(root) or target.resolve() == root:
            return None
        dest = _archive_path(target, profile_id, "reset")
        log.info(f"Reset override '{fork.qualified_name}' of '{original.qualified_name}'; moved to {dest}")
        _invalidate_cache(profile_id)
        return dest
    return None


def load_skill(name: str, profile_id: Optional[str] = None) -> Optional[SkillContent]:
    """Load one skill by (qualified or unique bare) name for injection."""
    found = find_skill(name, profile_id=profile_id)
    if not found:
        return None
    pack, skill = found
    lander = get_lander(RESOURCE_TYPE_SKILL)
    content = ""
    if isinstance(lander, SkillLander):
        content = lander.load_skill(skill).injection or ""
    return SkillContent(skill=skill, pack=pack, content=content)


def list_stimpack_recipe_files(profile_id: Optional[str] = None) -> list[tuple[str, Path]]:
    """``(pack_name, module_path)`` for every recipe module installed stimpacks ship.

    ``recipes/*.py`` (non-underscore) in the pack root, plus any declared
    ``recipe`` resources. Dev packs shadow profile copies by name, same as skills.
    """
    found: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    for pack in list_installed_stimpacks(profile_id=profile_id):
        candidates: list[Path] = []
        recipes_dir = pack.dir_path / RECIPES_DIRNAME
        if recipes_dir.is_dir():
            candidates.extend(sorted(p for p in recipes_dir.glob("*.py") if not p.name.startswith("_")))
        for resource in pack.manifest.resources_of_type(RESOURCE_TYPE_RECIPE):
            if resource.path:
                candidates.append(pack.dir_path / resource.path)
        for path in candidates:
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved in seen or not path.is_file():
                continue
            seen.add(resolved)
            found.append((pack.name, path))
    return found


def list_stimpack_palette_files(profile_id: Optional[str] = None) -> list[tuple[str, Path]]:
    """``(pack_name, json_path)`` for every ``palettes/*.json`` installed stimpacks ship.

    Dev packs shadow profile copies by name, same as recipes and skills.
    """
    found: list[tuple[str, Path]] = []
    for pack in list_installed_stimpacks(profile_id=profile_id):
        palettes_dir = pack.dir_path / PALETTES_DIRNAME
        if not palettes_dir.is_dir():
            continue
        for path in sorted(palettes_dir.glob("*.json")):
            if path.is_file() and not path.name.startswith("_"):
                found.append((pack.name, path))
    return found


def get_stimpack_lib_modules(enabled_skills: list[str] | None) -> dict[str, Path]:
    """Build {module_name: lib_dir_path} for invoked skills' lib/ directories.

    Each top-level package (directory with __init__.py) or module (.py file)
    directly inside a skill's lib/ directory becomes an importable module in
    run_code. Names are skill names (qualified or bare); on module-name
    collision across skills the first wins.
    """
    if not enabled_skills:
        return {}
    module_paths: dict[str, Path] = {}
    for name in enabled_skills:
        found = find_skill(name)
        if not found:
            continue
        _, skill = found
        for module, lib_dir in _skill_lib_modules(skill.dir_path).items():
            if module in module_paths and module_paths[module] != lib_dir:
                log.warning(
                    f"Skill lib module '{module}' from '{skill.qualified_name}' "
                    f"collides with an already-loaded module — keeping the first"
                )
                continue
            module_paths[module] = lib_dir
    return module_paths


# ---------------------------------------------------------------------------
# Stimpack installation
# ---------------------------------------------------------------------------

# Serializes marketplace unpack-and-swap. Callers' asyncio locks can release
# while a cancelled caller's worker thread is still installing.
_install_lock = threading.Lock()


def install_stimpack_from_file(file_path: Path, profile_id: Optional[str] = None) -> Optional[StimpackInfo]:
    """Install a stimpack from a .md or .zip file."""
    if not profile_id:
        profile_id = get_current_profile()

    if file_path.suffix == ".zip":
        return _install_from_zip(file_path, profile_id)
    elif file_path.suffix == ".md":
        return _install_from_md(file_path, profile_id)
    else:
        raise ValueError(f"Unsupported file type: {file_path.suffix}. Use .md or .zip")


def install_stimpack_from_zip_bytes(
    zip_bytes: bytes,
    profile_id: Optional[str] = None,
    marketplace_meta: Optional[dict] = None,
) -> Optional[StimpackInfo]:
    """Install a stimpack from zip bytes (used by marketplace install flow).

    Args:
        zip_bytes: Raw zip file content
        profile_id: Profile to install to
        marketplace_meta: If provided, write .marketplace.json sidecar with this data
    """
    if not profile_id:
        profile_id = get_current_profile()

    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
        tmp.write(zip_bytes)
        tmp_path = Path(tmp.name)

    try:
        info = _install_from_zip(tmp_path, profile_id, marketplace_meta=marketplace_meta)
        if info and marketplace_meta:
            # A newly installed pack may now cover legacy per-skill installs.
            _legacy_migration_checked.discard(profile_id)
        return info
    finally:
        tmp_path.unlink(missing_ok=True)
        _invalidate_cache(profile_id)


def _install_from_md(file_path: Path, profile_id: str) -> Optional[StimpackInfo]:
    """Install a single bare SKILL.md as a single-`skill` stimpack."""
    text = file_path.read_text(encoding="utf-8")
    meta, body = _parse_frontmatter(text, file_path)
    name = meta.get("name", file_path.stem)
    display_name = meta.get("display_name", _title_case_from_slug(name))

    slug = _slugify(name)
    dest_dir = get_user_stimpacks_dir(profile_id) / slug
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / SKILL_FILENAME

    # Ensure display_name is in frontmatter
    if "display_name" not in meta:
        meta["display_name"] = display_name
        text = "---\n" + yaml.dump(meta, default_flow_style=False).strip() + "\n---\n\n" + body

    dest.write_text(text, encoding="utf-8")
    _write_default_manifest(dest_dir, name, display_name, meta.get("description", ""), meta.get("tags", []) or [])
    _invalidate_cache(profile_id)
    return _parse_stimpack_dir(dest_dir)


def _install_from_zip(
    file_path: Path, profile_id: str, marketplace_meta: Optional[dict] = None
) -> Optional[StimpackInfo]:
    """Install a stimpack from a .zip archive (stimpack.json/SKILL.md + companions).

    With ``marketplace_meta`` the archive must be the listing it was downloaded
    for, and it only replaces a folder that is already that marketplace pack.
    """
    if not marketplace_meta:
        # Local uploads run on the request path; never make them wait.
        return _install_from_zip_locked(file_path, profile_id, marketplace_meta)
    with _install_lock:
        return _install_from_zip_locked(file_path, profile_id, marketplace_meta)


def _install_from_zip_locked(
    file_path: Path, profile_id: str, marketplace_meta: Optional[dict]
) -> Optional[StimpackInfo]:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        with zipfile.ZipFile(file_path, "r") as zf:
            # Security: check for path traversal
            for member in zf.namelist():
                if ".." in member or member.startswith("/"):
                    raise ValueError(f"Unsafe path in zip: {member}")
            zf.extractall(tmp_path)

        # Find the stimpack root: dir containing stimpack.json or SKILL.md, at
        # the top level or one directory deep.
        pack_root = _find_pack_root(tmp_path)
        if pack_root is None:
            raise ValueError("No stimpack.json or SKILL.md found in zip archive")

        manifest = _load_or_derive_manifest(pack_root)
        if manifest is None:
            raise ValueError("Could not load stimpack manifest from zip archive")

        slug = _slugify(manifest.name)
        stimpacks_root = get_user_stimpacks_dir(profile_id)
        dest_dir = stimpacks_root / slug
        if marketplace_meta:
            expected = marketplace_meta["name"]
            if manifest.name != expected:
                raise ValueError(
                    f"Downloaded archive is stimpack '{manifest.name}', not '{expected}'"
                )
            if dest_dir.exists() and not _is_same_marketplace_pack(dest_dir, marketplace_meta):
                raise ValueError(
                    f"A different stimpack already occupies '{slug}'; not replacing it"
                )

        stimpacks_root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{slug}.staging-", dir=stimpacks_root))
        try:
            # Copy the whole pack directory (manifest, SKILL.md, lib/, assets).
            for f in pack_root.rglob("*"):
                if f.is_file():
                    rel = f.relative_to(pack_root)
                    out = staging / rel
                    out.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, out)
            if marketplace_meta:
                write_marketplace_sidecar(
                    stimpack_dir=staging,
                    stimpack_id=marketplace_meta["stimpackId"],
                    name=marketplace_meta["name"],
                    version=marketplace_meta["version"],
                    version_id=marketplace_meta["versionId"],
                    author=marketplace_meta.get("author", ""),
                    author_avatar_key=marketplace_meta.get("authorAvatarKey", ""),
                )
            if _parse_stimpack_dir(staging) is None:
                raise ValueError("Could not load the staged stimpack")
            if (
                marketplace_meta
                and dest_dir.exists()
                and not _is_same_marketplace_pack(dest_dir, marketplace_meta)
            ):
                # Recheck at the swap: a local pack may have appeared meanwhile.
                raise ValueError(f"A different stimpack already occupies '{slug}'; not replacing it")
            _swap_into_place(staging, dest_dir)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

        _invalidate_cache(profile_id)
        return _parse_stimpack_dir(dest_dir)


def _is_same_marketplace_pack(stimpack_dir: Path, marketplace_meta: dict) -> bool:
    """True when the folder's sidecar names the same marketplace pack (readable or not)."""
    _, _, raw = _read_sidecar(stimpack_dir)
    if not raw:
        return False
    if raw.get("stimpackId"):
        # The listing id is authoritative: a reused name is a different pack.
        return raw["stimpackId"] == marketplace_meta.get("stimpackId")
    return raw.get("name") == marketplace_meta["name"]


def _swap_into_place(staging: Path, dest_dir: Path) -> None:
    """Move a fully staged pack to ``dest_dir``, restoring the old copy on failure."""
    backup: Optional[Path] = None
    if dest_dir.exists():
        backup = dest_dir.with_name(f".{dest_dir.name}.old-{uuid.uuid4().hex[:8]}")
        os.rename(dest_dir, backup)
    try:
        os.rename(staging, dest_dir)
    except BaseException:
        if backup is not None:
            os.rename(backup, dest_dir)
        raise
    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)


def _find_pack_root(root: Path) -> Optional[Path]:
    """Locate the stimpack root dir within an extracted archive."""
    # Prefer a manifest, then a SKILL.md, at depth <= 2.
    for marker in (STIMPACK_MANIFEST, SKILL_FILENAME):
        for candidate in sorted(root.rglob(marker)):
            depth = len(candidate.relative_to(root).parts)
            if depth <= 2:
                return candidate.parent
    return None


def _write_default_manifest(
    stimpack_dir: Path,
    name: str,
    display_name: str,
    description: str,
    tags: list[str],
    author: str = "user",
) -> None:
    """Write a minimal stimpack.json declaring a single `skill` resource."""
    manifest = {
        "name": name,
        "display_name": display_name,
        "description": description,
        "version": "1",
        "format": STIMPACK_FORMAT_VERSION,
        "author": author,
        "tags": tags or [],
        "resources": [{"type": RESOURCE_TYPE_SKILL, "path": SKILL_FILENAME}],
    }
    (stimpack_dir / STIMPACK_MANIFEST).write_text(json.dumps(manifest, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Stimpack save / delete
# ---------------------------------------------------------------------------

def save_stimpack(
    name: str,
    content: str,
    description: str = "",
    display_name: str = "",
    tags: Optional[list[str]] = None,
    profile_id: Optional[str] = None,
    author: str = "user",
    environments: Optional[dict] = None,
    provides: Optional[list[str]] = None,
) -> Path:
    """Save a stimpack (a single `skill` resource + manifest) to the profile dir.

    ``environments`` / ``provides`` are written to the SKILL.md frontmatter
    verbatim when given (see STIMPACK_AUTHORING.md for the shapes); omitted
    keys are left out, so an absent ``environments`` means chat-only.
    """
    if not profile_id:
        profile_id = get_current_profile()

    slug = _slugify(name)
    # Prevent path traversal
    if ".." in slug or "/" in slug or "\\" in slug:
        raise ValueError(f"Invalid stimpack name: {name}")

    stimpack_dir = get_user_stimpacks_dir(profile_id) / slug
    if (stimpack_dir / SKILLS_DIRNAME).is_dir():
        # This editor writes the root-SKILL.md layout; overwriting a
        # multi-skill pack with it would orphan the pack's other skills.
        raise ValueError(
            f"Stimpack '{name}' contains multiple skills and cannot be edited here"
        )
    stimpack_dir.mkdir(parents=True, exist_ok=True)
    path = stimpack_dir / SKILL_FILENAME

    resolved_display = display_name or _title_case_from_slug(name)
    resolved_tags = tags or []

    frontmatter: dict = {
        "name": name,
        "display_name": resolved_display,
        "description": description,
        "author": author,
        "tags": resolved_tags,
    }
    if isinstance(environments, dict) and environments:
        frontmatter["environments"] = environments
    if provides:
        frontmatter["provides"] = list(provides)
    text = "---\n" + yaml.dump(frontmatter, default_flow_style=False, sort_keys=False).strip() + "\n---\n\n" + content
    path.write_text(text, encoding="utf-8")
    _write_default_manifest(stimpack_dir, name, resolved_display, description, resolved_tags, author)
    _invalidate_cache(profile_id)
    return path


def delete_stimpack(name: str, profile_id: Optional[str] = None) -> bool:
    """Delete a stimpack by name."""
    if not profile_id:
        profile_id = get_current_profile()

    user_dir = get_user_stimpacks_dir(profile_id)
    if not user_dir.is_dir():
        return False

    for stimpack_dir in _iter_stimpack_dirs(user_dir):
        info = _parse_stimpack_dir(stimpack_dir)
        if info and info.name == name:
            if info.marketplace is not None:
                record_removed_auto_installed_stimpack(info.name, profile_id=profile_id)
            shutil.rmtree(stimpack_dir)
            _invalidate_cache(profile_id)
            return True
    return False


def uninstall_stimpack(name: str, profile_id: Optional[str] = None) -> bool:
    """Remove a stimpack from the user's profile dir. Alias for delete_stimpack."""
    return delete_stimpack(name, profile_id=profile_id)


# ---------------------------------------------------------------------------
# Marketplace helpers
# ---------------------------------------------------------------------------

def get_marketplace_installed_stimpacks(profile_id: Optional[str] = None) -> list[StimpackInfo]:
    """Return only marketplace-installed stimpacks (those with .marketplace.json)."""
    return [s for s in list_installed_stimpacks(profile_id) if s.marketplace is not None]


def package_stimpack_as_zip(name: str, profile_id: Optional[str] = None) -> Optional[bytes]:
    """Package a stimpack directory as a zip file for publishing."""
    if not profile_id:
        profile_id = get_current_profile()

    for stimpack_dir, is_dev in _iter_effective_stimpack_dirs(profile_id):
        info = _parse_stimpack_dir(stimpack_dir, is_dev=is_dev)
        if info and info.name == name:
            buf = tempfile.SpooledTemporaryFile(max_size=10 * 1024 * 1024)
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for f in stimpack_dir.rglob("*"):
                    if f.is_file() and f.name != MARKETPLACE_SIDECAR:
                        arcname = f.relative_to(stimpack_dir)
                        zf.write(f, arcname)
            buf.seek(0)
            return buf.read()
    return None


def has_auto_installed(profile_id: Optional[str] = None) -> bool:
    """Backwards-compatible helper: true when any auto-install state exists."""
    state = _load_auto_install_state(profile_id=profile_id)
    return bool(state["installed"] or state["removed"])


def mark_auto_installed(profile_id: Optional[str] = None) -> None:
    """Backwards-compatible no-op retained for older callers."""
    _write_auto_install_state(_load_auto_install_state(profile_id=profile_id), profile_id=profile_id)
