from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import io
import logging
from threading import Event, Thread
import time
from typing import Any

import requests
from PIL import Image

try:
    from mistralai.client import Mistral
except ImportError:  # pragma: no cover - exercised by deployment configuration
    Mistral = None  # type: ignore[assignment,misc]

from .config import Settings
from .models import CaseRecord
from .queue import CaseQueue

IMAGE_WIDTH = 1024
IMAGE_HEIGHT = 1024
RUNWAY_API_VERSION = "2024-11-06"
RUNWAY_IMAGE_RATIO = "1024:1024"
RUNWAY_REFERENCE_TAG = "toy"
DEFAULT_POLL_SECONDS = 1.0
DEFAULT_TASK_TIMEOUT_SECONDS = 600.0
VLM_FILE_PURPOSE = "ocr"
VLM_TEMPERATURE = 0.3
VLM_MAX_TOKENS = 5000
VLM_MODEL_DEFAULT = "ministral-14b-latest"

VLM_PROMPT_INSTRUCTION_BASE = """You are a visual analysis and prompt-engineering specialist. You are shown a single, clear, frontal image of a plush toy animal. Your goal is to:
Analyze the image carefully and describe the plush animal's external anatomical features in exhaustive detail, including:
The type of animal it represents (e.g., monkey, bear, rabbit).
The posture and orientation (e.g., sitting, standing, crouching, head facing forward or tilted).
Proportions of the limbs (length of arms vs. legs, relative size of hands and feet).
Size and positioning of ears, eyes, nose, mouth, and tail (if visible).
Any notable stylized features (e.g., exaggerated hands, large eyes, round head, oversized feet). Do not mention colors of the original image.
Based solely on this image description, construct a FLUX prompt for generating a realistic, medically plausible X-ray image of the plush animal as if it had a biological internal structure.
The FLUX prompt must meet the following criteria:
Accurately reflect the external anatomy, proportions, and posture of the plush animal.
Depict a detailed, friendly skeletal system corresponding to the animal's body shape and pose. The bones should appear realistic but adapted to the exaggerated or cartoonish proportions of the plush.
Limbs, hands, feet, ears, and tail (if present) must have anatomically plausible bone structures, adjusted to match the stylized features seen in the image.
Include only bones and soft-tissue glow; no internal organs or disturbing anatomical details.
Soft-tissue glow should create a gentle, non-creepy X-ray effect, emphasizing bone contrast while allowing for a subtle outline of the body and limbs.
Present the X-ray in a clean, clinical radiographic style with a neutral or black background, without any horror elements or unsettling features.
Do not include any writing or graphic annotations: no labels, captions, letters, numbers, symbols, measurements, watermarks, logos, borders, or UI elements anywhere in the image.
Your output must be only the final FLUX prompt, written in natural language, descriptive, precise, and fully self-contained.
Example output structure (you must replace placeholders with accurate descriptions from the image):
A realistic medical-style X-ray image of a [detailed animal type and description], with its [head facing direction], [pose], [detailed limb proportions], and [specific features like ear size, hand shape, tail presence]. The X-ray reveals a biologically plausible skeletal structure matching its proportions, with elongated bones in the [arms/legs], defined phalanges in [hands/feet], a simplified ribcage, vertebral column following the posture, and structural support in the [ears/tail if applicable]. The soft tissue appears as a gentle, semi-transparent glow outlining the body and limbs. The image is set on a clean, black radiographic background, realistic and educational in style, without any creepy or unsettling features."""


def _normalize_animal_type_hint(raw_hint: Any) -> str:
    if not isinstance(raw_hint, str):
        return ""
    return " ".join(raw_hint.strip().split())


def build_vlm_prompt_instruction(*, animal_type_hint: str) -> str:
    cleaned_hint = _normalize_animal_type_hint(animal_type_hint)
    if cleaned_hint:
        hint_guidance = (
            f'User-provided animal type hint: "{cleaned_hint}".\n'
            "Use this as the animal type anchor when constructing the final prompt, "
            "while still matching all visible anatomy and pose details in the image."
        )
    else:
        hint_guidance = (
            "User-provided animal type hint: (none).\n"
            "Infer the animal type directly from the image."
        )
    return f"{VLM_PROMPT_INSTRUCTION_BASE}\n\nAdditional guidance:\n{hint_guidance}"


def _serialize_png(image: Image.Image) -> bytes:
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _serialize_reference_image(image: Image.Image) -> str:
    output = io.BytesIO()
    image.convert("RGB").save(output, format="JPEG", quality=95)
    encoded = base64.b64encode(output.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def _extract_completion_text(response: Any) -> str:
    if isinstance(response, dict):
        choices = response.get("choices") or []
        if not choices:
            return ""
        content = choices[0].get("message", {}).get("content", "")
    else:
        if not getattr(response, "choices", None):
            return ""
        content = getattr(response.choices[0].message, "content", "")

    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        chunks: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                chunks.append(str(item.get("text", "")))
            elif hasattr(item, "text"):
                chunks.append(str(item.text))
        return "".join(chunks).strip()
    return str(content).strip()


def generate_prompt_with_mistral(
    image: Image.Image,
    instruction: str,
    *,
    api_key: str,
    model: str,
) -> str:
    if Mistral is None:
        raise RuntimeError(
            "Mistral dependency is missing. Install the backend requirements."
        )
    if not api_key.strip():
        raise RuntimeError("MISTRAL_API_KEY is not configured.")
    if not model.strip():
        raise RuntimeError("MISTRAL_MODEL is not configured.")

    client = Mistral(api_key=api_key.strip())
    uploaded_file_id: str | None = None
    stage = "uploading image"
    try:
        uploaded = client.files.upload(
            file={"file_name": "vlm_input.png", "content": _serialize_png(image)},
            purpose=VLM_FILE_PURPOSE,
        )
        uploaded_file_id = str(uploaded.id)
        stage = "creating a signed file URL"
        signed_url = client.files.get_signed_url(file_id=uploaded_file_id)
        stage = "requesting chat completion"
        response = client.chat.complete(
            model=model,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": instruction},
                        {"type": "image_url", "image_url": signed_url.url},
                    ],
                }
            ],
            temperature=VLM_TEMPERATURE,
            max_tokens=VLM_MAX_TOKENS,
        )
    except Exception as exc:
        raise RuntimeError(
            f"Mistral VLM request failed while {stage} (model={model!r})."
        ) from exc
    finally:
        if uploaded_file_id is not None:
            try:
                client.files.delete(file_id=uploaded_file_id)
            except Exception:
                logging.warning(
                    "Failed to delete uploaded Mistral file %s.",
                    uploaded_file_id,
                    exc_info=True,
                )

    prompt = _extract_completion_text(response)
    if not prompt:
        raise RuntimeError("Mistral VLM returned empty prompt text.")
    return prompt


@dataclass(slots=True)
class RunwayGenerator:
    settings: Settings

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.settings.RUNWAY_API_KEY.strip()}",
            "Content-Type": "application/json",
            "X-Runway-Version": RUNWAY_API_VERSION,
        }

    def _supports_reference_tags(self) -> bool:
        return self.settings.RUNWAY_MODEL.strip() in {
            "gen4_image",
            "gen4_image_turbo",
        }

    def _create_task(
        self,
        prompt: str,
        reference_uri: str,
        *,
        session: requests.Session,
    ) -> str:
        reference_image: dict[str, str] = {"uri": reference_uri}
        prompt_text = prompt
        if self._supports_reference_tags():
            reference_image["tag"] = RUNWAY_REFERENCE_TAG
            prompt_text = f"@{RUNWAY_REFERENCE_TAG}. {prompt}"

        response = session.post(
            f"{self.settings.RUNWAY_API_URL.rstrip('/')}/text_to_image",
            headers=self._headers(),
            json={
                "model": self.settings.RUNWAY_MODEL.strip(),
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
            body = response.text.strip().replace("\n", " ")[:1000]
            raise RuntimeError(
                f"Runway task creation failed (model={self.settings.RUNWAY_MODEL!r}, "
                f"status={response.status_code}, body={body!r})."
            ) from exc
        task_id = response.json().get("id")
        if not isinstance(task_id, str) or not task_id:
            raise RuntimeError("Runway API response did not contain a task id.")
        return task_id

    def _wait_for_task(self, task_id: str, *, session: requests.Session) -> str:
        deadline = time.monotonic() + self.settings.RUNWAY_TASK_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            response = session.get(
                f"{self.settings.RUNWAY_API_URL.rstrip('/')}/tasks/{task_id}",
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
            time.sleep(self.settings.RUNWAY_POLL_SECONDS)
        raise TimeoutError(f"Runway task {task_id} timed out.")

    def generate(self, prompt: str, reference_image: Image.Image) -> Image.Image:
        reference_uri = _serialize_reference_image(reference_image)
        with requests.Session() as session:
            task_id = self._create_task(
                prompt,
                reference_uri,
                session=session,
            )
            output_url = self._wait_for_task(task_id, session=session)
            response = session.get(output_url, timeout=60)
            response.raise_for_status()
            with Image.open(io.BytesIO(response.content)) as image:
                return image.convert("RGB").copy()


class GenerationService:
    def __init__(self, *, queue: CaseQueue, settings: Settings) -> None:
        self.queue = queue
        self.settings = settings
        self._stop_event = Event()
        self._thread: Thread | None = None
        self._generator = RunwayGenerator(settings)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = Thread(target=self._run, name="backend-generation", daemon=True)
        self._thread.start()
        logging.info("Started in-process Runway generation service.")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _run(self) -> None:
        while not self._stop_event.is_set():
            case = self.queue.get_next_job()
            if case is None:
                self._stop_event.wait(0.25)
                continue
            try:
                self._process_case(case)
            except Exception:
                logging.exception("Generation failed for case %s.", case.case_id)
                try:
                    self.queue.retry_case(case.case_id)
                except Exception:
                    logging.exception("Could not requeue failed case %s.", case.case_id)

    def _process_case(self, case: CaseRecord) -> None:
        if case.original_bytes is None:
            raise RuntimeError(f"Case {case.case_id} has no input image.")

        with Image.open(io.BytesIO(case.original_bytes)) as source:
            source.load()
            reference_image = source.convert("RGB").resize(
                (IMAGE_WIDTH, IMAGE_HEIGHT), Image.Resampling.NEAREST
            )

        instruction = build_vlm_prompt_instruction(
            animal_type_hint=case.metadata.animal_type
        )
        prompt = generate_prompt_with_mistral(
            reference_image,
            instruction,
            api_key=self.settings.MISTRAL_API_KEY,
            model=self.settings.MISTRAL_MODEL,
        )
        logging.info(
            "Generated Mistral prompt for case %s; generating %s Runway result(s).",
            case.case_id,
            case.expected_results,
        )

        with ThreadPoolExecutor(
            max_workers=max(1, case.expected_results),
            thread_name_prefix=f"runway-case-{case.case_id}",
        ) as executor:
            futures = [
                executor.submit(self._generator.generate, prompt, reference_image)
                for _ in range(case.expected_results)
            ]
            for future in as_completed(futures):
                generated = future.result()
                result_status = self.queue.submit_result(
                    case.case_id,
                    case.generation_id,
                    _serialize_png(generated),
                )[3]
                if result_status != "accepted":
                    logging.info(
                        "Stopping generation for case %s after backend status=%s.",
                        case.case_id,
                        result_status,
                    )
                    for pending in futures:
                        pending.cancel()
                    return
