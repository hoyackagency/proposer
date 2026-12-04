"""The final image prompt: house style + the art director's scene + composition + fixed negatives.

The app builds it, never the LLM. Prompts never mention cropping: told about a crop, the model paints
a frame (WS5 spike), so the image pipeline trims and crops instead.
"""

from app.services.visuals import slots

STYLE_PRESETS: dict[str, str] = {
    "editorial_illustration": (
        "Minimal editorial illustration in a premium consulting-report style: soft gradients, clean geometric shapes, "
        "gentle depth, crisp edges, subtle glow. Limited palette: deep navy (#0B1B3F) background, electric blue "
        "(#4463F4), white, and a touch of warm amber (#F5A524). Calm, confident, uncluttered."
    ),
}

COMPOSITION: dict[str, str] = {
    "wide": (
        "Very wide panoramic composition. Full-bleed artwork that runs edge to edge, with no borders, frames, bands or "
        "letterboxing. Keep the main subject near the vertical centre."
    ),
    "concept": (
        "One clear focal idea, readable at a glance, centred, with breathing room. Full-bleed artwork with no borders "
        "or frames."
    ),
}

NEGATIVES = (
    "Strictly no text, letters, numbers, labels, signage, logos, brand marks, screens with writing, watermarks, or "
    "symbols that read as characters (such as currency signs). No people, faces, hands or human silhouettes."
)

QWEN_NEGATIVES = (
    "text, letters, words, numbers, digits, labels, signage, signs, logos, brand marks, watermark, screens, "
    "displays, user interface, currency signs, symbols, icons, characters, people, person, face, hands, human "
    "silhouette, border, frame, letterbox, black bars, photograph, photorealistic, cluttered, noisy"
)


def build(slot_key: str, scene: str, style: str, *, local: bool = False) -> str:
    slot = slots.get(slot_key)
    if style not in STYLE_PRESETS:
        raise ValueError(f"Unknown visual style: {style}")
    paragraphs = [STYLE_PRESETS[style], f"Scene: {' '.join(scene.split())}"]
    if local:
        paragraphs.append(
            "Very wide panoramic composition. Full-bleed artwork that runs edge to edge. "
            "Keep the main subject near the vertical centre. Clean unmarked surfaces."
        )
    else:
        paragraphs.extend([COMPOSITION[slot.kind], NEGATIVES])
    return "\n\n".join(paragraphs)
