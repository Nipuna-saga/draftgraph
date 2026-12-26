from __future__ import annotations

import logging
from pathlib import Path

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)


class ImagenProvider:
    """Google Imagen image generation provider.

    Uses the same google-genai SDK and GOOGLE_API_KEY as the text provider.
    """

    MODEL = "gemini-3.1-flash-image-preview"

    def __init__(self, api_key: str | None = None):
        self._client = genai.Client(api_key=api_key)

    async def generate(self, prompt: str, aspect_ratio: str = "16:9") -> bytes:
        """Generate one image and return raw PNG bytes."""
        response = await self._client.aio.models.generate_content(
            model=self.MODEL,
            contents=[prompt],
            config=types.GenerateContentConfig(
                safety_settings=[
                    types.SafetySetting(
                        category=types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
                        threshold=types.HarmBlockThreshold.BLOCK_LOW_AND_ABOVE,
                    ),
                ],
            ),
        )
        for part in response.parts or []:
            if part.text is not None:
                print(part.text)
            elif image := part.as_image():
                if image.image_bytes is None:
                    raise RuntimeError("Imagen returned an image part with no bytes")
                return image.image_bytes

        raise RuntimeError("Imagen returned no images for prompt")

    async def generate_and_save(
        self, prompt: str, output_path: Path, aspect_ratio: str = "16:9"
    ) -> Path:
        """Generate an image and save it to output_path. Returns the path."""
        image_bytes = await self.generate(prompt, aspect_ratio)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(image_bytes)
        logger.info("Saved image: %s", output_path)
        return output_path
