"""Images record the prompt way (Fluent, Direct, Raw) so Remix can choose it again."""

import pytest
from pydantic import ValidationError

from models.api_models import PromptMetadata


def test_prompt_way_is_kept_in_the_stored_metadata():
    meta = PromptMetadata(original_prompt="a {cat|dog}", prompt_way="fluent")
    assert meta.model_dump()["prompt_way"] == "fluent"


def test_older_clients_without_a_way_still_submit():
    assert PromptMetadata(original_prompt="a cat").model_dump()["prompt_way"] is None


def test_an_unknown_way_is_rejected():
    with pytest.raises(ValidationError):
        PromptMetadata(original_prompt="a cat", prompt_way="vary")
