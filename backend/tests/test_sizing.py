"""The backend sizing rules reproduce the vectors the frontend tests use
(frontend/tests/fixtures/sizingVectors.json)."""
import json
from pathlib import Path

import pytest

import sizing

VECTORS = json.loads(
    (Path(__file__).parents[2] / "frontend/tests/fixtures/sizingVectors.json").read_text())


def _plain(v):
    """Tuples to lists so plans compare against the JSON vectors."""
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    return v


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: f"{c['list']}-{c['input'][0]}x{c['input'][1]}")
def test_shared_vectors(case):
    allowed = VECTORS["lists"][case["list"]]
    w, h = case["input"]
    assert list(sizing.nearest_allowed(allowed, w, h)) == case["nearestAllowed"]
    assert _plain(sizing.plan_crop(allowed, w, h)) == case["planCrop"]
    assert _plain(sizing.plan_edit(allowed, w, h)) == case["planEdit"]
    assert _plain(sizing.plan_edit(allowed, w, h, 4194304)) == case["planEdit4MP"]


ENV = sizing.envelope_from_schema({
    "width": {"minimum": 256, "maximum": 4096, "x-step": 16, "x-min-pixels": 655360,
              "x-max-pixels": 8294400, "x-min-aspect": 1 / 3, "x-max-aspect": 3},
    "height": {"minimum": 256, "maximum": 4096},
})


@pytest.mark.parametrize("w,h", [(1024, 1024), (8000, 4500), (512, 512), (3000, 600), (600, 3000), (4097, 17)])
def test_envelope_fit_matches_the_frontend_rules(w, h):
    fw, fh, clamped = sizing.fit_envelope(ENV, w, h)
    assert fw % 16 == 0 and fh % 16 == 0
    assert 655360 <= fw * fh <= 8294400
    assert 1 / 3 - 1e-9 <= fw / fh <= 3 + 1e-9
    assert clamped == (not (1 / 3 <= w / h <= 3))


def test_envelope_plans():
    assert sizing.fit_envelope(ENV, 1024, 1024) == (1024, 1024, False)
    plan = sizing.plan_job((3000, 600), None, None, ENV)
    fw, fh = sizing.plan_final_size(plan)
    assert abs(fw / fh - 5) < 0.01
    edit = sizing.plan_job((1600, 1200), (3200, 2400), None, ENV)
    assert edit["mode"] == "trim" and tuple(edit["request"]) == (1600, 1200)
    assert sizing.plan_job((1024, 1024), None, None, None) is None


def _seedream(step):
    return sizing.envelope_from_schema({
        "width": {"minimum": 256, "maximum": 8192, "x-step": step, "x-min-pixels": 921600,
                  "x-max-pixels": 16777216, "x-min-aspect": 1 / 16, "x-max-aspect": 16},
        "height": {"minimum": 256, "maximum": 8192},
    })


def _inside(e, w, h):
    return (w % e.step == 0 and h % e.step == 0
            and e.min_width <= w <= e.max_width and e.min_height <= h <= e.max_height
            and e.min_pixels <= w * h <= e.max_pixels
            and e.min_aspect - 1e-12 <= w / h <= e.max_aspect + 1e-12)


@pytest.mark.parametrize("step", [16, 1])
def test_envelope_fit_never_leaves_an_aspect_bound_after_rounding(step):
    """256x4160 on a 1:16 model must not come back as 256x4112 (past 1:16)."""
    e = _seedream(step)
    w, h, clamped = sizing.fit_envelope(e, 256, 4160)
    assert _inside(e, w, h) and clamped
    if step == 16:
        assert (w, h) == (256, 4096)


@pytest.mark.parametrize("step", [16, 1])
def test_envelope_fit_lands_inside_every_bound(step):
    e = _seedream(step)
    s = 11
    for _ in range(400):
        s = (s * 1103515245 + 12345) % 2147483648
        w = 32 + s % 12000
        s = (s * 1103515245 + 12345) % 2147483648
        h = 32 + s % 12000
        fw, fh, _ = sizing.fit_envelope(e, w, h)
        assert _inside(e, fw, fh), (w, h, fw, fh)


GPT = sizing.envelope_from_schema({
    "width": {"minimum": 16, "maximum": 3840, "x-step": 16, "x-min-pixels": 655360,
              "x-max-pixels": 8294400, "x-min-aspect": 1 / 3, "x-max-aspect": 3},
    "height": {"minimum": 16, "maximum": 3840},
})


def test_envelope_frame_edits_trim_a_sliver_but_pad_a_far_shape():
    assert sizing.plan_job((3100, 1000), (3100, 1000), None, GPT)["mode"] == "trim"
    far = sizing.plan_job((5000, 1000), (5000, 1000), None, GPT)
    assert far["mode"] == "pad"
    fw, fh = sizing.plan_final_size(far)
    assert abs(fw / fh - 5) < 0.02
    assert _inside(GPT, *far["request"])


def test_envelope_fit_searches_past_the_near_band():
    """No width or area maximum: min 0.88 MP with heights capped at 512 needs a
    wide image; the near band has nothing legal, 1808x512 is."""
    e = sizing.envelope_from_schema({
        "width": {"x-step": 16, "x-min-pixels": 921600},
        "height": {"maximum": 512},
    })
    w, h, _ = sizing.fit_envelope(e, 501, 1000)
    assert (w, h) == (1808, 512)
    assert isinstance(w, int) and isinstance(h, int)


def test_envelope_fit_floors_max_height_to_the_step():
    e = sizing.envelope_from_schema({
        "width": {"x-step": 16, "x-min-pixels": 921600},
        "height": {"maximum": 520},
    })
    w, h, _ = sizing.fit_envelope(e, 128, 4096)
    assert (w, h) == (1808, 512)


def test_padding_preserves_saved_edit_tier():
    levels = sizing.edit_levels(VECTORS["lists"]["ideogram-45"], 840, 1600)
    level = sizing.level_by_tier(levels, 1440)
    assert level["request"] == (1440, 2560)
    assert level["final"] == (1344, 2560)
