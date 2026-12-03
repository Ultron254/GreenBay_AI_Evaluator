"""
Vision analysis service using Claude Opus/Sonnet.

Uses Anthropic's Claude models for computer vision analysis of appliance photos:
- Brand & model identification
- Condition scoring and defect detection
- Safety hazard detection
- Photo quality assessment

Primary model: claude-opus-5-5
Fallback model: claude-sonnet-5-5
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any

from loguru import logger

try:
    import anthropic
    HAS_ANTHROPIC = True
except ImportError:
    HAS_ANTHROPIC = False
    logger.warning("anthropic package not installed — vision analysis will fail")


class VisionUnavailableError(RuntimeError):
    """Raised when photos could not be analysed, so no offer may be quoted.

    Never downgrade this to a default grade: a fabricated condition score feeds
    straight into the pricing engine and produces a real money offer on photos
    nobody looked at.
    """


VISION_SYSTEM_PROMPT = """You are an expert appliance evaluator for GreenBay Market,
a secondhand appliance marketplace in Kenya. Analyze the provided photos and return
a structured JSON assessment.

IMPORTANT rules:
- Be specific and evidence-based — cite what you see in the photos
- Grade condition honestly (A=Excellent, B=Good, C=Fair, D=Poor)
- Flag any safety concerns (frayed cords, gas leaks, cracked glass, etc.)
- Identify brand and model from labels/logos if visible
- Read the size or capacity when a label, badge, sticker or the model number
  shows it (screen diagonal in inches for a TV, capacity in litres for a fridge
  or freezer, load in kg for a washing machine). Never estimate it from how big
  the item looks; leave it null when it is not written anywhere
- Note completeness (missing shelves, knobs, accessories)
- Score photo quality (sharp, well-lit = high score)

GRADE THE CONDITION YOU CAN SEE, NOT THE AGE:
- Grade A: looks like new, clean and complete, no visible wear
- Grade B: used and working, light marks from normal use
- Grade C: visible wear (scratches, dents, discolouration, surface rust)
- Grade D: looks broken, badly damaged or incomplete
- Do NOT lower the grade because the item is old. Age is priced separately,
  so a clean ten-year-old fridge is still the grade it looks
- A FUNCTIONAL fault is anything that stops the item working as it should
  (not cooling, a torn door seal, lines on a screen, a burnt burner, a leak).
  Report it as a defect with severity "high" and say plainly what it is.
  Cosmetic wear is severity "low" or "medium"

DEFECTS: list only what you can see. Never add an entry to say that something
is absent ("no dents visible" is not a defect). Give each one a short type:
"dent", "rust", "stain", "scratch", "crack", "missing_part", or a plain word.
For a dent, rust or a stain: severity "low" only for a tiny mark you have to
look for, "medium" when a buyer would notice it, "high" when it is large or
spreading. A person checks every item with a medium or high dent, rust or stain.

Return ONLY valid JSON with this schema:
{
  "brand_detected": "string or null",
  "model_detected": "string or null",
  "size_value": null or number,
  "size_unit": "inch|litre|kg" or null,
  "condition_grade": "A|B|C|D",
  "condition_score": 0-100,
  "defects": [{"type": "string", "description": "string", "severity": "low|medium|high"}],
  "safety_concerns": [{"issue": "string", "severity": "low|medium|high"}],
  "completeness_score": 0-100,
  "authenticity_signals": ["string"],
  "photo_quality_score": 0-100,
  "photo_quality_notes": "string",
  "estimated_age_years": null or float,
  "key_observations": ["string"],
  "recommended_retail_price_kes": null or float
}"""


PRIMARY_MODEL = "claude-opus-5-5"
FALLBACK_MODEL = "claude-sonnet-5-5"

# Current Claude models think before they answer, and that thinking counts
# toward max_tokens even though its text is not returned. 1024 was sized for a
# model that did not think: it cut the JSON off mid-object.
_ANALYSIS_MAX_TOKENS = 8000
_LABEL_MAX_TOKENS = 4000
_PRIMARY_TIMEOUT_S = 75.0
_FALLBACK_TIMEOUT_S = 40.0


def response_text(response: Any) -> str:
    """The answer text of a Messages response, read by block type.

    A response can begin with one or more thinking blocks (empty under the
    default display), so ``response.content[0].text`` is not the answer and may
    not exist. A safety decline arrives as HTTP 200 with stop_reason "refusal"
    and no usable content; a reply cut off by max_tokens is not valid JSON.
    Both raise, so the caller moves to the next model instead of parsing junk.
    """
    stop = getattr(response, "stop_reason", None)
    if stop == "refusal":
        raise RuntimeError("the model declined the request (stop_reason=refusal)")
    parts: list[str] = []
    for block in getattr(response, "content", None) or []:
        kind = getattr(block, "type", None)
        text = getattr(block, "text", None)
        if text and kind in (None, "text"):
            parts.append(text)
    if not parts:
        raise RuntimeError(f"the model returned no text (stop_reason={stop})")
    if stop == "max_tokens":
        raise RuntimeError("the reply was cut off at max_tokens")
    return "".join(parts)


def parse_json_reply(text: str) -> dict[str, Any]:
    """The JSON object in a model reply, with or without a code fence or prose."""
    body = text
    if "```json" in body:
        body = body.split("```json", 1)[1].split("```", 1)[0]
    elif "```" in body:
        body = body.split("```", 1)[1].split("```", 1)[0]
    body = body.strip()
    try:
        result = json.loads(body)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise
        result = json.loads(text[start:end + 1])
    if not isinstance(result, dict):
        raise ValueError("the model reply is not a JSON object")
    return result


def _configured_models() -> tuple[str, str]:
    """(primary, fallback) from settings, so one place names the models."""
    try:
        from app.config import get_settings
        s = get_settings()
        return (s.anthropic_primary_model or PRIMARY_MODEL,
                s.anthropic_fallback_model or FALLBACK_MODEL)
    except Exception:  # noqa: BLE001, settings unavailable in some tools and tests
        return PRIMARY_MODEL, FALLBACK_MODEL


async def analyze_images(
    images_base64: list[str],
    category: str | None = None,
    brand_hint: str | None = None,
    model_hint: str | None = None,
    age_years: float | None = None,
    api_key: str | None = None,
    primary_model: str | None = None,
    fallback_model: str | None = None,
) -> dict[str, Any]:
    """
    Analyze appliance photos using Claude vision.

    Args:
        images_base64: List of base64-encoded JPEG/PNG images
        category: Optional category hint (e.g. "refrigerator")
        brand_hint: Optional brand hint from seller
        model_hint: Optional model hint from seller
        age_years: Customer-reported age of the product in years
        api_key: Anthropic API key
        primary_model: Primary Claude model (default: the configured one)
        fallback_model: Fallback model if the primary fails (default: the configured one)

    Returns:
        Structured analysis dict.

    Raises:
        VisionUnavailableError: if the package, key, or both models are unusable.
    """
    if not HAS_ANTHROPIC:
        raise VisionUnavailableError("anthropic package is not installed")
    if not api_key:
        raise VisionUnavailableError("ANTHROPIC_API_KEY is not configured")

    # Build the message content with images
    content: list[dict] = []

    for i, img_b64 in enumerate(images_base64[:8]):  # Max 8 images
        # Detect media type from base64 header
        media_type = "image/jpeg"
        if img_b64.startswith("data:"):
            header, img_b64 = img_b64.split(",", 1)
            if "png" in header:
                media_type = "image/png"

        content.append({
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": img_b64,
            }
        })

    # Add text prompt with the seller's context. The age is given so the model
    # can say when the photos contradict it; it sets no limit on the grade (the
    # grade is condition only, and age is charged once, by the pricing curve).
    context_parts = []
    if category:
        context_parts.append(f"Category: {category}")
    if brand_hint:
        context_parts.append(f"Seller says brand: {brand_hint}")
    if model_hint:
        context_parts.append(f"Seller says model: {model_hint}")
    if age_years is not None and age_years > 0:
        context_parts.append(
            f"Customer-reported age: {age_years:.1f} years (for context only: grade what you see)"
        )

    prompt = "Analyze these appliance photos and provide a structured evaluation."
    if context_parts:
        prompt += "\n\nContext from seller:\n" + "\n".join(context_parts)

    content.append({"type": "text", "text": prompt})

    # Try primary, then fallback. The evaluate route passes no models, so the
    # configured ones (ANTHROPIC_PRIMARY_MODEL / ANTHROPIC_FALLBACK_MODEL) are
    # resolved here; before this, that route ignored the settings entirely.
    configured_primary, configured_fallback = _configured_models()
    primary_model = primary_model or configured_primary
    fallback_model = fallback_model or configured_fallback
    last_error: Exception | None = None
    for attempt, model in enumerate(dict.fromkeys([primary_model, fallback_model])):
        started = time.monotonic()
        try:
            # The route gives vision 120 s in total (and nginx cuts the request
            # at 120 s), while the SDK's own default is 10 minutes with two
            # retries. Bound each model so a slow primary still leaves the
            # fallback time to answer.
            client = anthropic.Anthropic(
                api_key=api_key,
                timeout=_PRIMARY_TIMEOUT_S if attempt == 0 else _FALLBACK_TIMEOUT_S,
                max_retries=0,
            )
            response = client.messages.create(
                model=model,
                max_tokens=_ANALYSIS_MAX_TOKENS,
                # Effort is the control for how long the model thinks, and so
                # for latency. Opus 5.5 defaults to medium and Sonnet 5.5 to
                # high; name it so both models grade at the same depth.
                output_config={"effort": "medium"},
                system=VISION_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": content}],
            )
            result = parse_json_reply(response_text(response))
            logger.info(
                f"Vision analysis complete via {model} in {time.monotonic() - started:.1f}s"
            )
            return result

        except Exception as e:
            last_error = e
            logger.warning(
                f"Vision analysis failed with {model} after {time.monotonic() - started:.1f}s: {e}"
            )

    logger.error("Both primary and fallback vision models failed")
    raise VisionUnavailableError(
        f"Claude vision unavailable ({type(last_error).__name__}: {last_error})"
    )


MODEL_LABEL_PROMPT = """You are an expert at reading appliance model labels and stickers.
Analyze this photo of an appliance model label/sticker and extract:

1. The model number exactly as printed
2. Any serial number visible
3. The brand name
4. Manufacturing date or year if visible
5. Power specifications (voltage, wattage) if visible
6. Any other relevant technical specifications

The seller says the model is: "{typed_model}"
The seller says the brand is: "{brand}"
The seller says the category is: "{category}"

Return ONLY valid JSON:
{{
  "model_number": "exact model number from label or null",
  "model_verified": true if the label matches the typed model (case-insensitive),
  "brand_from_label": "brand as printed or null",
  "serial_number": "serial if visible or null",
  "manufacture_date": "date/year if visible or null",
  "power_specs": "wattage/voltage if visible or null",
  "other_specs": "any other specs visible or null",
  "specs_summary": "one-line summary of what was found",
  "retail_price": null,
  "release_year": year as integer or null
}}"""


def analyze_model_label(
    image_data: str,
    typed_model: str = "",
    category: str = "",
    brand: str = "",
    api_key: str | None = None,
    model: str | None = None,
    fallback_model: str | None = None,
) -> dict[str, Any]:
    """
    Analyze a model label photo to extract and verify the model number.

    Args:
        image_data: base64-encoded data URL of the model label photo
        typed_model: The model number the seller typed in
        category: Product category
        brand: Product brand
        api_key: Anthropic API key (auto-detected if not provided)

    Returns:
        Dict with model_verified, model_number, specs_summary, etc.
    """
    import os

    if not api_key:
        api_key = os.environ.get("ANTHROPIC_API_KEY")

    if not HAS_ANTHROPIC or not api_key:
        logger.warning("Model label analysis unavailable: anthropic not configured")
        # model_verified must mean "a photo confirmed it". Echoing the typed
        # value back as verified makes the UI tell the customer their model was
        # verified when nothing was read.
        return {
            "model_verified": False,
            "model_number": typed_model or None,
            "specs_summary": None,
            "retail_price": None,
            "release_year": None,
        }

    try:
        # Parse the data URL
        media_type = "image/jpeg"
        img_b64 = image_data
        if image_data.startswith("data:"):
            header, img_b64 = image_data.split(",", 1)
            if "png" in header:
                media_type = "image/png"

        prompt = MODEL_LABEL_PROMPT.format(
            typed_model=typed_model or "not provided",
            brand=brand or "not provided",
            category=category or "not provided",
        )

        # The same primary-then-fallback chain as analyze_images. This used to
        # name one dated model directly, so its retirement would have stopped
        # every label read while the health check stayed green.
        configured_primary, configured_fallback = _configured_models()
        chain = [model or configured_primary, fallback_model or configured_fallback]
        client = anthropic.Anthropic(api_key=api_key, timeout=45.0, max_retries=0)
        last_error: Exception | None = None
        for candidate in dict.fromkeys(chain):
            try:
                response = client.messages.create(
                    model=candidate,
                    max_tokens=_LABEL_MAX_TOKENS,
                    # Reading a label is transcription, not judgement.
                    output_config={"effort": "low"},
                    messages=[{
                        "role": "user",
                        "content": [
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": media_type,
                                    "data": img_b64,
                                },
                            },
                            {"type": "text", "text": prompt},
                        ],
                    }],
                )
                result = parse_json_reply(response_text(response))
                logger.info(
                    f"Model label analysis complete via {candidate}: {result.get('model_number')}"
                )
                return result
            except Exception as e:  # noqa: BLE001, try the next model
                last_error = e
                logger.warning(f"Model label analysis failed with {candidate}: {e}")
        raise RuntimeError(f"every label model failed: {last_error}")

    except Exception as e:
        logger.warning(f"Model label analysis failed: {e}")
        return {
            "model_verified": False,
            "model_number": typed_model or None,
            "specs_summary": None,
            "retail_price": None,
            "release_year": None,
        }
