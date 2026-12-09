from __future__ import annotations

import json
import logging
import re
from typing import Any

from google import genai
from google.genai import types

log = logging.getLogger(__name__)

FAST_MODEL = "gemini-3.5-flash-lite"  # everyday voice/text, task logging, schedule edits
DEEP_MODEL = "gemini-3.5-flash"       # /plan, 07:30 battle plan, 22:15 audit


async def _call(
    ai_client: genai.Client,
    model: str,
    contents: Any,
    system: str | None,
    json_mode: bool,
    temperature: float | None,
) -> str:
    config = types.GenerateContentConfig(
        system_instruction=system,
        response_mime_type="application/json" if json_mode else None,
        temperature=temperature,
    )
    response = await ai_client.aio.models.generate_content(model=model, contents=contents, config=config)
    return (response.text or "").strip()


async def generate_ai_response(
    ai_client: genai.Client,
    contents: Any,
    system: str | None = None,
    deep_strategy: bool = False,
    json_mode: bool = False,
    temperature: float | None = None,
) -> str:
    """Route to the right model.

    deep_strategy=False -> gemini-3.5-flash-lite.
    deep_strategy=True  -> gemini-3.5-flash, falling back to gemini-3.5-flash-lite when it raises
    (API error, quota, model not found) or returns nothing.
    """
    if deep_strategy:
        try:
            text = await _call(ai_client, DEEP_MODEL, contents, system, json_mode, temperature)
            if text:
                return text
            log.warning("%s returned an empty answer, falling back to %s", DEEP_MODEL, FAST_MODEL)
        except Exception as exc:
            log.warning("%s failed (%s), falling back to %s", DEEP_MODEL, exc, FAST_MODEL)
    return await _call(ai_client, FAST_MODEL, contents, system, json_mode, temperature)


def parse_json(text: str) -> dict:
    """json.loads that tolerates a ```json fence around the answer."""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.IGNORECASE)
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("model answer is not a JSON object")
    return data
