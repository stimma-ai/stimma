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
