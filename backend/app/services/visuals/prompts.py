"""The final image prompt: the workspace's style + the art director's scene + composition + fixed negatives.

The app builds it, never the LLM. Prompts never mention cropping: told about a crop, the model paints
a frame (WS5 spike), so the image pipeline trims and crops instead.
"""

from app.services.visuals import slots

# The style every workspace starts from (FB-23): settings visuals.style_prompt, which the owner may edit. It names no
# vendor and fixes no palette.
DEFAULT_STYLE_PROMPT = (
    "Minimal editorial illustration in a premium consulting-report style: soft gradients, clean geometric shapes, "
    "gentle depth, crisp edges, subtle glow. A limited palette of two or three calm brand-like colours on a deep "
    "background, with white highlights. Calm, confident, uncluttered."
)

# VisualConfig.style keys (the visual_art_director agent config); the one preset is the default style.
STYLE_PRESETS: dict[str, str] = {
    "editorial_illustration": DEFAULT_STYLE_PROMPT,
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


# The local (ComfyUI) path's fixed composition; its negatives go separately (QWEN_NEGATIVES, comfy.py).
LOCAL_SUFFIX = (
    "Very wide panoramic composition. Full-bleed artwork that runs edge to edge. "
    "Keep the main subject near the vertical centre. Clean unmarked surfaces."
)


def build(slot_key: str, scene: str, style: str, *, local: bool = False) -> str:
    """The workspace's style text, then the scene, then the fixed composition and negatives (or the local suffix),
    which always come after the editable text. A preset key (VisualConfig.style) stands for its text; blank style text
    is the default."""
    slot = slots.get(slot_key)
    text = STYLE_PRESETS.get(style, style)
    text = " ".join(text.split()) or DEFAULT_STYLE_PROMPT
    paragraphs = [text, f"Scene: {' '.join(scene.split())}"]
    if local:
        paragraphs.append(LOCAL_SUFFIX)
    else:
        paragraphs.extend([COMPOSITION[slot.kind], NEGATIVES])
    return "\n\n".join(paragraphs)
