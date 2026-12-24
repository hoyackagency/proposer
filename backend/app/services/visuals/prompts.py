"""The final image prompt: the workspace's style + the art director's scene + composition + fixed negatives.

The app builds it, never the LLM. Prompts never mention cropping: told about a crop, the model paints
a frame (WS5 spike), so the image pipeline trims and crops instead.
"""

from app.services.visuals import slots

# Keep the original neutral style verbatim so we can recognize unmodified legacy settings.
DEFAULT_STYLE_PROMPT = (
    "Minimal editorial illustration in a premium consulting-report style: soft gradients, clean geometric shapes, "
    "gentle depth, crisp edges, subtle glow. A limited palette of two or three calm brand-like colours on a deep "
    "background, with white highlights. Calm, confident, uncluttered."
)

DEFAULT_SCENE_DIRECTION = (
    "Show the work in its real setting. Use concrete objects and a clear focal point to show how the work gets done."
)

# Approved opening paragraph from docs/qwen-image-convert.md. The palette belongs to this preset alone.
SIGNATURE_STYLE_PROMPT = (
    "Minimal editorial illustration in a premium consulting-report style: soft gradients, clean geometric shapes, "
    "gentle depth, crisp edges, subtle glow. Limited palette: deep navy (#0B1B3F) background, electric blue "
    "(#4463F4), white, and a touch of warm amber (#F5A524). Calm, confident, uncluttered."
)
SIGNATURE_SCENE_DIRECTION = (
    "Show the workflow through concrete objects in the client's world. Trace the flow of work between them "
    "with luminous electric blue connections. Use a single warm amber highlight at the focal point."
)
SAMPLE_SCENE = (
    "A row of neighbourhood bicycle shops at dusk with bicycles on repair stands, a central parts depot "
    "and a delivery van. Curving routes lead from the depot to each shop."
)

# Legacy VisualConfig.style keys, independent of the workspace presets.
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
    "symbols that read as characters (such as currency signs). No people, faces, hands or human silhouettes. "
    "Drawn artwork only: no photograph, nothing photorealistic."
)

QWEN_NEGATIVES = (
    "text, letters, words, numbers, digits, labels, signage, signs, logos, brand marks, watermark, screens, "
    "displays, user interface, currency signs, symbols, icons, characters, people, person, face, hands, human "
    "silhouette, border, frame, letterbox, black bars, photograph, photorealistic, cluttered, noisy"
)


# Qwen receives negatives separately on both servers (QWEN_NEGATIVES, comfy.py).
QWEN_SUFFIX = (
    "Very wide panoramic composition. Full-bleed artwork that runs edge to edge. "
    "Keep the main subject near the vertical centre. Clean unmarked surfaces."
)


def style_of(prompt: str | None) -> str:
    """The style a prompt from `build` was made with: its first paragraph. "" for no prompt."""
    return (prompt or "").split("\n\n", 1)[0].strip()


def build(slot_key: str, scene: str, style: str, *, qwen: bool = False, scene_direction: str = "") -> str:
    """The workspace's style text, then the scene, then the fixed composition and negatives (or the Qwen suffix),
    which always come after the editable text. A preset key (VisualConfig.style) stands for its text; blank style text
    is the default."""
    slot = slots.get(slot_key)
    text = STYLE_PRESETS.get(style, style)
    text = " ".join(text.split()) or DEFAULT_STYLE_PROMPT
    # Direction is part of the scene, including for an owner's manual scene or a judge retry.
    # Keep Qwen's three paragraphs and fixed suffix independent of editable line breaks.
    description = " ".join((scene + " " + scene_direction).split())
    paragraphs = [text, f"Scene: {description}"]
    if qwen:
        paragraphs.append(QWEN_SUFFIX)
    else:
        paragraphs.extend([COMPOSITION[slot.kind], NEGATIVES])
    return "\n\n".join(paragraphs)
