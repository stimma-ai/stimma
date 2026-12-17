"""The unit of editing is a discovered skill folder. Only the loader supplies roots."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import stat
import tempfile
import threading
import uuid
from pathlib import Path

import yaml
from fastapi import HTTPException

import app_dirs
from config_writer import atomic_write

ROOT = "SKILL.md"
MAX_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 2048
LOCK = threading.RLock()


class FileBytes(bytes):
    """Carry file permissions with contents through tree edits and cached undo."""

    def __new__(cls, data, mode):
        value = super().__new__(cls, data)
        value.mode = mode & 0o777
        return value


def require(ok, message, status=400):
    if not ok:
        raise HTTPException(status, message)


def preferences(profile):
    return app_dirs.get_profile_dir(profile) / "skill-editor.json"


def settings(profile):
    try:
        return json.loads(preferences(profile).read_text("utf-8"))
    except FileNotFoundError:
        return {}


def update(profile, change):
    with LOCK:
        data = settings(profile)
        change(data)
        preferences(profile).parent.mkdir(parents=True, exist_ok=True)
        with atomic_write(preferences(profile)) as stream:
            json.dump(data, stream)


def catalog(profile):
    from agent.v2 import stimpacks as sp

    return [s for p in sp.list_installed_stimpacks(profile) for s in p.skills]


def lookup(profile, key, writable=False):
    from agent.v2 import stimpacks as sp

    found = [s for s in catalog(profile) if s.qualified_name == key]
    require(len(found) == 1, "Skill missing or ambiguous", 404)
    skill = found[0]
    require(not writable or skill.is_local, "Copy this skill to Personal first", 403)
    base = (
        sp._dev_stimpacks_dir()
        if skill.pack_is_dev
        else sp.get_user_stimpacks_dir(profile)
    )
    path = skill.dir_path
    require(
        base
        and path.is_relative_to(base)
        and path != base
        and skill.skill_md == path / ROOT,
        "Unsupported skill layout",
    )
    relative = path.relative_to(base)
    require(
        ".." not in relative.parts and path.resolve() == base.resolve() / relative,
        "Linked folders cannot be edited",
    )
    return skill


def valid(path):
    require(
        isinstance(path, str)
        and path
        and len(path) <= 500
        and not re.search(r"[\\:\x00-\x1f]", path)
        and all(
            p
            and p != "__pycache__"
            and not p.startswith(".")
            and not p.endswith((" ", "."))
            for p in path.split("/")
        ),
        "Choose a relative path without hidden files or parent folders",
    )
    require(
        path.lower() != "stimpack.json" and path.split("/")[0].lower() != "skills",
        "Reserved pack path",
    )
    return path


def scan(root):
    tree = {}
    size = 0

    # Path.rglob can silently skip unreadable subtrees. A partial snapshot
    # must never become the basis for a replacement.
    def walk(folder):
        for path in folder.iterdir():
            if (
                path.name == "__pycache__"
                and stat.S_ISDIR(path.lstat().st_mode)
                and all(
                    f.suffix == ".pyc" and stat.S_ISREG(f.lstat().st_mode)
                    for f in path.iterdir()
                )
            ):
                continue
            yield path
            if stat.S_ISDIR(path.lstat().st_mode):
                yield from walk(path)

    for path in walk(root):
        mode = path.lstat().st_mode
        require(
            stat.S_ISDIR(mode) or stat.S_ISREG(mode),
            "Linked or special files cannot be edited",
        )
        name = path.relative_to(root).as_posix()
        if stat.S_ISDIR(mode):
            tree[name] = None
        else:
            size += path.stat().st_size
            require(size <= MAX_BYTES, "Skill exceeds 64 MiB")
            tree[name] = FileBytes(path.read_bytes(), mode)
        require(len(tree) <= MAX_ENTRIES, "Too many files in this skill")
    return tree


def editable(name):
    try:
        valid(name)
        return True
    except HTTPException:
        return False


def change(tree, op, path, dest="", content=None):
    valid(path)
    require(op in ("write", "mkdir", "move", "remove", "add"), "Unknown operation")
    require(path == ROOT or path.lower() != ROOT.lower(), "Reserved filename")
    if op in ("move", "remove"):
        require(
            path in tree and path != ROOT,
            "Select an existing supporting file or folder",
        )
        children = [p for p in tree if p == path or p.startswith(path + "/")]
        require(all(editable(p) for p in children), "Folder contains protected files")
        if op == "move":
            valid(dest)
            require(
                dest not in tree and not dest.startswith(path + "/"),
                "Invalid destination or name in use",
            )
        for p in children:
            value = tree.pop(p)
            if op == "move":
                tree[dest + p[len(path) :]] = value
        if op == "remove":
            return
        path = dest
    else:
        require(
            path not in tree or (op == "write" and tree[path] is not None),
            "Name already in use",
        )
        require(op == "mkdir" or isinstance(content, bytes), "Missing content")
        if isinstance(tree.get(path), FileBytes):
            content = FileBytes(content, tree[path].mode)
        tree[path] = None if op == "mkdir" else content
    for parent in Path(path).parents:
        if parent != Path("."):
            require(
                tree.setdefault(parent.as_posix(), None) is None, "Parent is a file"
            )
    require(
        len(tree) <= MAX_ENTRIES
        and sum(len(v or b"") for v in tree.values()) <= MAX_BYTES,
        "Skill exceeds file or size limit",
    )


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_id(value):
    return (
        f"{value.mode:03o}-{digest(value)}"
        if isinstance(value, FileBytes)
        else digest(value)
    )


def version(tree):
    return digest(
        json.dumps(
            {p: file_id(v) if v is not None else None for p, v in tree.items()},
            sort_keys=True,
        ).encode()
    )


def cache(profile, key):
    return app_dirs.get_cache_dir() / "skill-undo" / digest(f"{profile}:{key}".encode())


def history(profile, key, token):
    store = cache(profile, key)
    try:
        data = json.loads((store / "index.json").read_text("utf-8"))
        if data["current"] == token:
            return data
    except (OSError, ValueError, KeyError):
        pass
    return {"past": [], "future": [], "current": token}


def snapshot(store, tree):
    result = {}
    for name, value in tree.items():
        if value is None:
            result[name] = None
            continue
        blob = file_id(value)
        if not (store / blob).exists():
            with atomic_write(store / blob, "wb") as stream:
                stream.write(value)
        result[name] = blob
    return result


def restore(store, manifest):
    result = {}
    for name, blob in manifest.items():
        require(
            not Path(name).is_absolute() and ".." not in Path(name).parts,
            "Invalid undo path",
        )
        require(
            blob is None or re.fullmatch("[0-7]{3}-[0-9a-f]{64}", blob),
            "Invalid undo cache",
        )
        try:
            value = None if blob is None else (store / blob).read_bytes()
        except FileNotFoundError:
            raise HTTPException(409, "Undo history expired")
        if value is not None:
            value = FileBytes(value, int(blob[:3], 8))
        require(value is None or file_id(value) == blob, "Undo cache is incomplete")
        result[name] = value
    return result


def validate(tree, before):
    require(ROOT in tree and tree[ROOT] is not None, "Keep SKILL.md in the skill")
    if tree[ROOT] == before.get(ROOT):
        return
    try:
        text = tree[ROOT].decode()
        parts = text.split("---", 2)
        if text.startswith("---"):
            require(len(parts) == 3, "Close the SKILL.md header with ---")
        fm = yaml.safe_load(parts[1]) if text.startswith("---") else {}
        require(
            isinstance(fm, dict)
            and all(
                isinstance(fm.get(k, ""), str)
                for k in ("name", "display_name", "description")
            )
            and isinstance(fm.get("provides", []), list)
            and all(isinstance(x, str) for x in fm.get("provides", [])),
            "Invalid SKILL.md header",
        )
        if before:
            from agent.v2.stimpacks import _parse_frontmatter

            old = _parse_frontmatter(before[ROOT].decode(), Path("skill/SKILL.md"))[0]
            require(
                fm.get("name", "skill") == old.get("name", "skill"),
                "Rename with display_name. Keep name unchanged.",
            )
    except (UnicodeError, yaml.YAMLError, IndexError):
        raise HTTPException(400, "Invalid SKILL.md header")


def materialize(root, tree):
    for name, value in tree.items():
        path = root / name
        if value is None:
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as stream:
                stream.write(value)
            if isinstance(value, FileBytes):
                path.chmod(value.mode)


def commit(profile, key, token, tree, direction=None, group=None):
    from agent.v2 import stimpacks as sp

    with LOCK, sp._install_lock:
        skill = lookup(profile, key, True)
        root = skill.dir_path
        current = scan(root)
        require(
            version(current) == token,
            "Skill changed elsewhere. Reload before saving.",
            409,
        )
        data = history(profile, key, token)
        store = cache(profile, key)
        store.mkdir(parents=True, exist_ok=True)
        if direction:
            stack = data[direction]
            require(stack, "History is empty", 409)
            tree = restore(store, stack.pop())
        else:
            data["future"] = []
        if version(tree) == token:
            return
        validate(tree, current)
        dest = data["future" if direction == "past" else "past"]
        if not group or group != data.get("group"):
            dest.append(snapshot(store, current))
        data["group"] = group
        del dest[:-30]
        with tempfile.TemporaryDirectory(dir=root.parent, prefix=".skill-") as temp:
            stage = Path(temp) / "new"
            stage.mkdir()
            materialize(stage, tree)
            data["current"] = version(scan(stage))
            require(
                version(scan(root)) == token,
                "Skill changed elsewhere. Reload before saving.",
                409,
            )
            sp._swap_into_place(stage, root)
        sp._invalidate_cache(profile)
        with atomic_write(store / "index.json") as stream:
            json.dump(data, stream)
        used = {
            blob for step in data["past"] + data["future"] for blob in step.values()
        }
        for path in store.iterdir():
            if path.name not in used and re.fullmatch(
                "[0-7]{3}-[0-9a-f]{64}", path.name
            ):
                path.unlink(missing_ok=True)


def create(profile, source=None):
    from agent.v2 import stimpacks as sp

    with LOCK, sp._install_lock:
        packs = sp.get_user_stimpacks_dir(profile)
        name = "personal-" + uuid.uuid4().hex[:10]
        if source:
            original = lookup(profile, source)
            require(not original.is_local, "Already personal")
            slug = valid(original.slug)
            require(
                "/" not in slug
                and not any(s.slug == slug and s.is_local for s in catalog(profile)),
                "A personal skill with this name already exists",
            )
            full = scan(original.dir_path)
            tree = {p: v for p, v in full.items() if editable(p)}
        else:
            slug = name
            tree = {
                ROOT: f"---\nname: {name}\ndisplay_name: Untitled\ndescription: Describe when to use this skill\n---\n\n## Instructions\n".encode()
            }
        require(ROOT in tree, "Missing skill instructions")
        with tempfile.TemporaryDirectory(dir=packs, prefix=".create-") as tmp:
            staged = Path(tmp) / name
            folder = staged / "skills" / slug if source else staged
            folder.mkdir(parents=True)
            if source:
                (staged / "stimpack.json").write_text(
                    json.dumps({"name": name, "display_name": "Personal"}), "utf-8"
                )
            materialize(folder, tree)
            staged.rename(packs / name)
        sp._invalidate_cache(profile)
        key = name + "/" + slug if source else name
        if source:
            stamp = {"source": source, "version": version(full)}
            update(profile, lambda data: data.setdefault("copies", {}).__setitem__(key, stamp))
        return key


def original_updated(stamp, skills):
    """The shipped skill this personal copy came from has changed since the copy."""
    original = next(
        (s for s in skills if stamp and s.qualified_name == stamp["source"]), None
    )
    if original is None:
        return False
    try:
        return version(scan(original.dir_path)) != stamp["version"]
    except (HTTPException, OSError):
        return False


def keep_copy(profile, key):
    """The user has seen the updated original and keeps their copy."""
    lookup(profile, key, True)
    stamp = settings(profile).get("copies", {}).get(key)
    require(stamp is not None, "This skill has no original")
    current = version(scan(lookup(profile, stamp["source"]).dir_path))
    update(
        profile,
        lambda data: data.setdefault("copies", {}).__setitem__(
            key, dict(stamp, version=current)
        ),
    )


def toggle(profile, key, enabled):
    with LOCK:
        skill = lookup(profile, key)

        def apply(data):
            disabled = set(data.get("disabled", []))
            if enabled:
                disabled.discard(key)
                if not skill.is_local:
                    disabled.update(
                        s.qualified_name
                        for s in catalog(profile)
                        if s.slug == skill.slug and s.is_local
                    )
            else:
                disabled.add(key)
                # Turning off the active copy should leave both versions off.
                if skill.is_local:
                    disabled.update(
                        s.qualified_name
                        for s in catalog(profile)
                        if s.slug == skill.slug and not s.is_local
                    )
            data["disabled"] = sorted(disabled)

        update(profile, apply)


def archive(profile, key, token):
    from agent.v2 import stimpacks as sp

    with LOCK, sp._install_lock:
        skill = lookup(profile, key, True)
        require(version(scan(skill.dir_path)) == token, "Reload before deleting", 409)
        folder = skill.dir_path
        require(
            not (folder / "stimpack.json").exists() or folder.parent.name == "skills",
            "Remove this multi-resource pack in Settings",
        )
        folder = single_skill_folder(folder.parent.parent, folder) or folder
        packs = sp.get_user_stimpacks_dir(profile)
        place = (
            folder.relative_to(packs).as_posix() if folder.is_relative_to(packs) else None
        )
        dest = sp._archive_path(folder, profile, "deleted-skill")
        kept = {}

        def forget(data):
            kept.update(
                chats=data.get("chats", {}).pop(key, None),
                copy=data.get("copies", {}).pop(key, None),
                disabled=key in data.get("disabled", []),
            )
            data["disabled"] = [
                name for name in data.get("disabled", []) if name != key
            ]

        update(profile, forget)
        (dest.parent / (dest.name + ".skill.json")).write_text(
            json.dumps(dict(kept, key=key, place=place)), "utf-8"
        )
        shutil.rmtree(cache(profile, key), ignore_errors=True)
        sp._invalidate_cache(profile)
        return dest.relative_to(sp._archive_root(profile)).as_posix()


def unarchive(profile, token):
    """Put a just-deleted skill back where it was, with its chats and state."""
    from agent.v2 import stimpacks as sp

    with LOCK, sp._install_lock:
        root = sp._archive_root(profile).resolve()
        source = (root / token).resolve()
        require(
            source.is_relative_to(root)
            and source.parent.parent == root
            and source.parent.name.startswith("deleted-skill-")
            and source.is_dir(),
            "Nothing to restore",
            404,
        )
        record = source.parent / (source.name + ".skill.json")
        try:
            kept = json.loads(record.read_text("utf-8"))
        except (OSError, ValueError):
            require(False, "Nothing to restore", 404)
        require(bool(kept.get("place")), "Nothing to restore", 404)
        packs = sp.get_user_stimpacks_dir(profile)
        target = (packs / kept["place"]).resolve()
        require(target.is_relative_to(packs.resolve()), "Invalid skill path")
        require(not target.exists(), "A skill already uses this name", 409)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))
        record.unlink(missing_ok=True)
        try:
            source.parent.rmdir()
        except OSError:
            pass
        key = kept["key"]

        def remember(data):
            if kept.get("chats"):
                data.setdefault("chats", {})[key] = kept["chats"]
            if kept.get("copy"):
                data.setdefault("copies", {})[key] = kept["copy"]
            if kept.get("disabled"):
                data["disabled"] = sorted(set(data.get("disabled", [])) | {key})

        update(profile, remember)
        sp._invalidate_cache(profile)
        return key


def single_skill_folder(pack, skill):
    """The folder that holds exactly one skill: the skill itself, or a copy's pack."""
    if pack == skill:
        return None if (skill / "stimpack.json").exists() else skill
    try:
        if (
            skill.parent.name == "skills"
            and skill.parent.parent == pack
            and re.fullmatch(r"personal-[0-9a-f]{10}", pack.name)
            and {p.name for p in pack.iterdir()} == {"skills", "stimpack.json"}
            and list(skill.parent.iterdir()) == [skill]
        ):
            return pack
    except OSError:
        pass
    return None


def link(profile, key, chat_id, created=False):
    def apply(data):
        links = data.setdefault("chats", {}).setdefault(key, {})
        links.setdefault(str(chat_id), "created" if created else "edited")

    update(profile, apply)


def chat_write(path, content, chat_id, previous):
    """Keep ordinary chat edits to an existing skill on the same undo stack."""
    from agent.v2 import stimpacks as sp
    from agent_runtime.actor import current_turn

    profile = sp.get_current_profile()
    base = sp.get_user_stimpacks_dir(profile).resolve()
    require(path.is_relative_to(base), "Invalid skill path")

    def owner():
        return next(
            (
                s
                for s in catalog(profile)
                if s.is_local and path.is_relative_to(s.dir_path.resolve())
            ),
            None,
        )

    with LOCK:
        if path.exists():
            require(
                previous is not None and path.read_text("utf-8") == previous,
                "File changed. Read it again.",
                409,
            )
        else:
            require(
                previous is None, "File was removed. Read the directory again.", 409
            )
        skill = owner()
        created = not path.exists() and path.name == ROOT
        if skill and editable(path.relative_to(skill.dir_path.resolve()).as_posix()):
            tree = scan(skill.dir_path)
            token = version(tree)
            change(
                tree,
                "write",
                path.relative_to(skill.dir_path.resolve()).as_posix(),
                content=content.encode(),
            )
            turn = current_turn(profile, chat_id)
            commit(
                profile,
                skill.qualified_name,
                token,
                tree,
                group=f"{chat_id}:{turn.uid}" if turn else None,
            )
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            if created:
                skill = owner()
        if skill:
            link(profile, skill.qualified_name, chat_id, created)
