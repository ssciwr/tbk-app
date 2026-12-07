from __future__ import annotations

from collections.abc import Generator
import base64
import io
import logging
import os
import time
from typing import Any

import requests
from PIL import Image

from . import chroma
from .core import WorkflowBase

RUNWAY_API_URL = "https://api.dev.runwayml.com/v1"
RUNWAY_API_VERSION = "2024-11-06"
RUNWAY_IMAGE_RATIO = "1024:1024"
RUNWAY_REFERENCE_TAG = "toy"
RUNWAY_POLL_SECONDS = 5.0
RUNWAY_TIMEOUT_SECONDS = 600.0
IMAGE_WIDTH = 1024
IMAGE_HEIGHT = 1024

# Keep the important anatomy and tone constraints in line with Chroma's VLM prompt.
PROMPT_TEMPLATE = """A realistic medical-style X-ray image of a {animal_description}, shown in a clear frontal view with a friendly, natural pose. The X-ray reveals a biologically plausible skeletal structure matching the animal's proportions, with realistic bones adapted to its plush, stylized body shape, including a complete skull with a clearly defined cranium and jaw, a simplified ribcage, and a vertebral column. Include anatomically plausible bones in the limbs, hands, feet, ears, and tail if present. The soft tissue appears as a gentle, semi-transparent glow outlining the body and limbs. Present only bones and soft-tissue glow, with no internal organs or disturbing anatomical details. Set the image on a clean, black radiographic background in a realistic, educational clinical style, without horror elements or creepy or unsettling features. Do not include any writing or graphic annotations: no labels, captions, letters, numbers, symbols, measurements, watermarks, logos, borders, or UI elements anywhere in the image."""


def _normalize_animal_type_hint(raw_hint: Any) -> str:
    if not isinstance(raw_hint, str):
        return ""
    return " ".join(raw_hint.strip().split())


def build_runway_prompt(*, animal_type_hint: str) -> str:
    animal_type = _normalize_animal_type_hint(animal_type_hint) or "plush toy animal"
    return PROMPT_TEMPLATE.format(animal_description=animal_type)


def _serialize_image_to_data_uri(image: Image.Image) -> str:
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="JPEG", quality=95)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


class RunwayWorkflow(WorkflowBase, name="runway"):
    """Use Chroma's VLM prompt stage, then generate X-rays with Runway text-to-image."""

    def __init__(self) -> None:
        self.mistral_api_key = ""
        self.runway_api_key = ""
        self.runway_model = ""
        self._session = requests.Session()

    def configure(self, **kwargs: Any) -> None:
        mistral_api_key = kwargs.get("mistral_api_key")
        api_key = kwargs.get("runway_api_key")
        model = kwargs.get("runway_model")
        if isinstance(mistral_api_key, str):
            self.mistral_api_key = mistral_api_key
        if isinstance(api_key, str):
            self.runway_api_key = api_key
        if isinstance(model, str):
            self.runway_model = model

    def setup(self) -> None:
        if not self.mistral_api_key.strip():
            raise RuntimeError("Runway workflow requires --mistral-api-key to be set.")
        if not self.runway_api_key.strip():
            raise RuntimeError("Runway workflow requires --runway-api-key to be set.")
        if not self.runway_model.strip():
            raise RuntimeError("Runway workflow requires --runway-model to be set.")

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.runway_api_key.strip()}",
            "Content-Type": "application/json",
            "X-Runway-Version": RUNWAY_API_VERSION,
        }

    def _supports_reference_tags(self) -> bool:
        return self.runway_model.strip() in {"gen4_image", "gen4_image_turbo"}

    def _create_task(self, prompt: str, reference_image_uri: str) -> str:
        reference_image: dict[str, str] = {"uri": reference_image_uri}
        prompt_text = prompt
        if self._supports_reference_tags():
            reference_image["tag"] = RUNWAY_REFERENCE_TAG
            prompt_text = f"@{RUNWAY_REFERENCE_TAG}. {prompt}"

        response = self._session.post(
            f"{RUNWAY_API_URL}/text_to_image",
            headers=self._headers(),
            json={
                "model": self.runway_model.strip(),
                "promptText": (
                    f"{prompt_text} The output must contain no writing or graphic "
                    "annotations of any kind: no labels, captions, letters, numbers, "
                    "symbols, measurements, watermarks, logos, borders, or UI elements."
                ),
                "ratio": RUNWAY_IMAGE_RATIO,
                "referenceImages": [reference_image],
            },
            timeout=30,
        )
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            body = response.text.strip().replace("\n", " ")
            if len(body) > 1000:
                body = f"{body[:1000]}..."
            raise RuntimeError(
                f"Runway task creation failed (model={self.runway_model!r}, "
                f"status={response.status_code}, body={body!r})."
            ) from exc
        task_id = response.json().get("id")
        if not isinstance(task_id, str) or not task_id:
            raise RuntimeError("Runway API response did not contain a task id.")
        return task_id

    def _wait_for_task(self, task_id: str) -> str:
        deadline = time.monotonic() + float(
            os.getenv("RUNWAY_TASK_TIMEOUT_SECONDS", str(RUNWAY_TIMEOUT_SECONDS))
        )
        while time.monotonic() < deadline:
            response = self._session.get(
                f"{RUNWAY_API_URL}/tasks/{task_id}",
                headers=self._headers(),
                timeout=30,
            )
            response.raise_for_status()
            task = response.json()
            status = task.get("status")
            if status == "SUCCEEDED":
                output = task.get("output")
                if isinstance(output, list) and output and isinstance(output[0], str):
                    return output[0]
                raise RuntimeError("Runway task succeeded without an output image URL.")
            if status in {"FAILED", "CANCELED"}:
                raise RuntimeError(
                    f"Runway task {task_id} ended with status {status}: "
                    f"{task.get('failure') or task.get('failureCode') or 'unknown error'}"
                )
            time.sleep(float(os.getenv("RUNWAY_POLL_SECONDS", str(RUNWAY_POLL_SECONDS))))
        raise TimeoutError(f"Runway task {task_id} did not finish before the timeout.")

    def _generate_one(self, prompt: str, reference_image_uri: str) -> Image.Image:
        task_id = self._create_task(prompt, reference_image_uri)
        output_url = self._wait_for_task(task_id)
        response = self._session.get(output_url, timeout=60)
        response.raise_for_status()
        with Image.open(io.BytesIO(response.content)) as image:
            return image.convert("RGB").copy()

    def generate(
        self,
        img: Image.Image,
        parameters: dict[str, Any] | None = None,
        num_images: int = 1,
        debug: bool = False,
    ) -> Generator[Image.Image, None, None]:
        del debug
        workflow_parameters = parameters or {}
        animal_type_hint = _normalize_animal_type_hint(
            workflow_parameters.get("animal_type", "")
        )
        resized_input = img.convert("RGB").resize(
            (IMAGE_WIDTH, IMAGE_HEIGHT),
            Image.Resampling.NEAREST,
        )
        prompt_instruction = chroma.build_vlm_prompt_instruction(
            animal_type_hint=animal_type_hint
        )
        logging.info(
            "Generating runway prompt via Mistral VLM (model=%s).",
            chroma.VLM_MODEL_NAME,
        )
        prompt = chroma.generate_prompt_with_mistral(
            image=resized_input,
            instruction=prompt_instruction,
            api_key=self.mistral_api_key,
            model=chroma.VLM_MODEL_NAME,
            temperature=chroma.VLM_TEMPERATURE,
            max_tokens=chroma.VLM_MAX_TOKENS,
        )
        logging.info("Mistral VLM prompt generation completed.")
        logging.debug("VLM generated prompt: %s", prompt)
        reference_image_uri = _serialize_image_to_data_uri(resized_input)
        logging.info("Generating runway image (model=%s).", self.runway_model)
        for _ in range(max(num_images, 0)):
            yield self._generate_one(prompt, reference_image_uri)
