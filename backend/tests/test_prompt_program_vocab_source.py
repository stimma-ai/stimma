"""Fluent's vocabulary comes from the stimma-essentials stimpack, per profile (vocab_source.py):
the dev stimpacks copy, else the profile's installed copy when it is complete and not older than
the app's bundled snapshot, else the snapshot. STIMMA_VOCAB_ROOTS adds roots after the base."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from prompt_programs import vocab, vocab_source
from prompt_programs.vocab_tool import release

_real_dev_pack_vocab = vocab_source._dev_pack_vocab


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Profiles under tmp_path/data, no dev stimpacks dir, a fresh cache before and after."""
    data = tmp_path / "data"
    import app_dirs
    from agent.v2 import stimpacks
    monkeypatch.setattr(app_dirs, "get_profile_dir", lambda profile_id=None: data / profile_id)
    dev = {"dir": None}
    monkeypatch.setattr(vocab_source, "_dev_pack_vocab",
                        lambda: dev["dir"] / "stimma-essentials" / "vocab" if dev["dir"] else None)
    monkeypatch.delenv(vocab.ROOTS_ENV, raising=False)
    vocab.vocabulary.cache_clear()

    class World:
        def install(self, profile: str, edit=None, restamp: bool = True, bump: int = 0, clear: bool = True) -> Path:
            """Essentials' vocabulary installed in a profile, as an install leaves it."""
            root = data / profile / "stimpacks" / "stimma-essentials" / "vocab"
            if root.exists():
                shutil.rmtree(root)
            shutil.copytree(vocab.ROOT, root, ignore=shutil.ignore_patterns("SOURCE.json", "LICENSE"))
            if edit:
                edit(root)
            if restamp:
                m = json.loads((root / "manifest.json").read_text())
                m["release"] += bump
                m["tree_sha"] = vocab_source.tree_sha(root)
                (root / "manifest.json").write_text(json.dumps(m))
            if clear:
                vocab.vocabulary.cache_clear()
            return root

        def dev(self, path):
            dev["dir"] = path
            vocab.vocabulary.cache_clear()

    yield World()
    vocab.vocabulary.cache_clear()


def _add_hair(text: str):
    def edit(root: Path):
        p = root / "person" / "hair_color.json"
        d = json.loads(p.read_text())
        d["values"].append({**d["values"][0], "text": text})
        p.write_text(json.dumps(d))
    return edit


def _manifest(root: Path, **kw):
    m = json.loads((root / "manifest.json").read_text())
    m.update(kw)
    (root / "manifest.json").write_text(json.dumps(m))


# --------------------------------------------------------------------------- the snapshot

def test_the_bundled_snapshot_matches_its_manifest_and_source():
    m = vocab_source.read_manifest(vocab.ROOT)
    assert m and m["schema"] == vocab_source.SCHEMA and m["release"] >= 1
    assert m["tree_sha"] == vocab_source.tree_sha(vocab.ROOT), "edit the vocabulary in stimma-essentials, then `stimma vocab sync`"
    src = json.loads((vocab.ROOT / "SOURCE.json").read_text())
    assert (src["pack"], src["release"], src["tree_sha"]) == ("stimma-essentials", m["release"], m["tree_sha"])


def test_the_manifest_and_source_are_not_lists():
    v = vocab.load((vocab.ROOT,))
    assert "manifest" not in v.leaves and "SOURCE" not in v.leaves


def test_no_profile_and_no_pack_is_the_bundled_snapshot(world):
    v = vocab.vocabulary()
    assert v.base["from"] == "bundled" and v.problems == ()
    v = vocab.vocabulary("p1")
    assert v.base["from"] == "bundled" and "no vocabulary in this profile" in v.base["reason"]


# --------------------------------------------------------------------------- installed copies

def test_an_installed_copy_of_the_same_release_is_used_and_keys_like_the_snapshot(world):
    world.install("p1")
    v = vocab.vocabulary("p1")
    assert v.base == {"from": "installed", "release": vocab_source.bundled_release(), "reason": ""}
    assert v.version == vocab.load((vocab.ROOT,)).version   # same files, same cache keys


def test_profiles_draw_from_their_own_packs(world):
    world.install("p1", _add_hair("moonlit silver hair"), bump=1)
    a, b = vocab.vocabulary("p1"), vocab.vocabulary("p2")
    assert a.base["from"] == "installed" and b.base["from"] == "bundled"
    assert a.get("person.hair_color").value("moonlit silver hair") is not None
    assert b.get("person.hair_color").value("moonlit silver hair") is None
    assert a.version != b.version


@pytest.mark.parametrize("case,expect", [
    ("bad_hash", "tree_sha"),
    ("newer_schema", "schema"),
    ("older_release", "older than the bundled"),
    ("no_manifest", "manifest"),
    ("bad_file", "doesn't load"),
    ("bad_value", "doesn't load"),
])
def test_an_unusable_installed_copy_falls_back_to_the_snapshot(world, case, expect):
    if case == "bad_hash":
        root = world.install("p1", _add_hair("moonlit silver hair"), restamp=False)
    elif case == "newer_schema":
        root = world.install("p1")
        _manifest(root, schema=vocab_source.SCHEMA + 1)
    elif case == "older_release":
        root = world.install("p1")
        _manifest(root, release=vocab_source.bundled_release() - 1)
    elif case == "no_manifest":
        root = world.install("p1")
        (root / "manifest.json").unlink()
    elif case == "bad_file":
        root = world.install("p1", lambda r: (r / "person" / "hair_color.json").write_text('{"values": [}'))
    else:   # hash-valid but not a list the loader can read
        root = world.install("p1", lambda r: (r / "person" / "hair_color.json").write_text('{"values": ["red"]}'))
    vocab.vocabulary.cache_clear()
    v = vocab.vocabulary("p1")
    assert v.base["from"] == "bundled" and expect in v.base["reason"]
    assert v.version == vocab.load((vocab.ROOT,)).version


def test_installing_or_removing_the_pack_is_seen_at_once(world):
    from agent.v2 import stimpacks
    assert vocab.vocabulary("p1").base["from"] == "bundled"
    root = world.install("p1", clear=False)
    assert vocab.vocabulary("p1").base["from"] == "bundled"   # within the re-check interval
    stimpacks._invalidate_cache("p1")
    assert vocab.vocabulary("p1").base["from"] == "installed"
    shutil.rmtree(root.parent)
    stimpacks._invalidate_cache("p1")
    assert vocab.vocabulary("p1").base["from"] == "bundled"


def test_profile_comes_from_context(world):
    from core.profile_context import profile_context
    world.install("p1", _add_hair("moonlit silver hair"), bump=1)
    tok = profile_context.set("p1")
    try:
        assert vocab.vocabulary().get("person.hair_color").value("moonlit silver hair") is not None
    finally:
        profile_context.reset(tok)


# --------------------------------------------------------------------------- dev and env roots

def test_the_dev_copy_wins_and_its_edits_are_live(world, tmp_path, monkeypatch):
    monkeypatch.setattr(vocab_source, "RECHECK_SECONDS", 0.0)
    world.install("p1")
    dev = tmp_path / "skills"
    shutil.copytree(vocab.ROOT, dev / "stimma-essentials" / "vocab")
    world.dev(dev)
    v = vocab.vocabulary("p1")
    assert v.base["from"] == "dev" and v.get("person.hair_color").value("moonlit silver hair") is None
    _add_hair("moonlit silver hair")(dev / "stimma-essentials" / "vocab")   # no restamp: dev needs none
    assert vocab.vocabulary("p1").get("person.hair_color").value("moonlit silver hair") is not None


def test_env_roots_add_to_the_installed_base(world):
    pack = Path(__file__).parent / "fixtures" / "vocab_packs" / "vael"
    world.install("p1", _add_hair("moonlit silver hair"), bump=1)
    os.environ[vocab.ROOTS_ENV] = str(pack)
    try:
        vocab.vocabulary.cache_clear()
        v = vocab.vocabulary("p1")
        assert v.base["from"] == "installed" and v.problems == ()
        assert v.get("vael.clan") is not None and v.get("person.hair_color").value("moonlit silver hair") is not None
    finally:
        del os.environ[vocab.ROOTS_ENV]


# --------------------------------------------------------------------------- the release tool

def test_release_stamps_and_bumps_only_on_change(tmp_path):
    root = tmp_path / "vocab"
    shutil.copytree(vocab.ROOT, root, ignore=shutil.ignore_patterns("SOURCE.json", "LICENSE"))
    rel = vocab_source.read_manifest(root)["release"]
    release(root)
    assert vocab_source.read_manifest(root)["release"] == rel
    _add_hair("moonlit silver hair")(root)
    release(root)
    m = vocab_source.read_manifest(root)
    assert m["release"] == rel + 1 and m["tree_sha"] == vocab_source.tree_sha(root)


def test_a_tree_without_what_a_base_needs_is_not_used(world):
    def empty(root: Path):
        for p in root.iterdir():
            if p.name != "manifest.json":
                shutil.rmtree(p) if p.is_dir() else p.unlink()
    world.install("p1", empty)
    v = vocab.vocabulary("p1")
    assert v.base["from"] == "bundled" and "lacks" in v.base["reason"]
    os.environ[vocab.ROOTS_ENV] = str(Path(__file__).parent / "fixtures" / "vocab_packs" / "vael")
    try:   # what an extra root adds doesn't make an empty base usable
        vocab.vocabulary.cache_clear()
        v = vocab.vocabulary("p1")
        assert v.base["from"] == "bundled" and "lacks" in v.base["reason"]
    finally:
        del os.environ[vocab.ROOTS_ENV]


def test_sync_refuses_the_snapshot_itself():
    from prompt_programs.vocab_tool import sync
    before = vocab_source.tree_sha(vocab.ROOT)
    with pytest.raises(SystemExit):
        sync(vocab.ROOT)
    assert vocab_source.tree_sha(vocab.ROOT) == before


def test_a_bare_process_reads_no_config(world, monkeypatch):
    import config
    import database_registry
    monkeypatch.setattr(database_registry, "_registry", None)   # no server registry: a bare process
    monkeypatch.setattr(config, "settings", None)
    monkeypatch.setattr(config, "get_settings", lambda: pytest.fail("config was loaded"))
    monkeypatch.setattr(vocab_source, "_dev_pack_vocab", _real_dev_pack_vocab)   # the world fixture stubs it
    assert vocab.vocabulary().base["from"] == "bundled"
