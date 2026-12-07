from __future__ import annotations

from typing import Any

from app.config import Settings
from app.generation import RunwayGenerator, build_vlm_prompt_instruction


class _Response:
    status_code = 200
    text = ""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self.payload


class _Session:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> _Response:
        self.calls.append({"url": url, **kwargs})
        return _Response({"id": "task-1"})


def _settings(model: str) -> Settings:
    return Settings(
        MISTRAL_API_KEY="mistral-key",
        RUNWAY_API_KEY="runway-key",
        RUNWAY_MODEL=model,
    )


def test_generation_prompt_suppresses_writing() -> None:
    prompt = build_vlm_prompt_instruction(animal_type_hint="bear")

    assert "no labels, captions, letters, numbers" in prompt
    assert "bear" in prompt


def test_seedream_reference_images_do_not_use_gen4_tags() -> None:
    generator = RunwayGenerator(_settings("seedream5.5"))
    session = _Session()

    assert generator._create_task(
        "x-ray prompt", "data:image/jpeg;base64,abc", session=session
    ) == "task-1"

    request = session.calls[0]
    assert request["json"]["ratio"] == "1024:1024"
    assert request["json"]["referenceImages"] == [
        {"uri": "data:image/jpeg;base64,abc"}
    ]
    assert "@toy" not in request["json"]["promptText"]


def test_gen4_reference_images_use_tags() -> None:
    generator = RunwayGenerator(_settings("gen4_image"))
    session = _Session()

    generator._create_task(
        "x-ray prompt", "data:image/jpeg;base64,abc", session=session
    )

    request = session.calls[0]
    assert request["json"]["referenceImages"] == [
        {"uri": "data:image/jpeg;base64,abc", "tag": "toy"}
    ]
    assert request["json"]["promptText"].startswith("@toy.")
