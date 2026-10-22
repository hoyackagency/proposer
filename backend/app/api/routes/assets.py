"""Vendored font files for the HTML preview (WS13): whitelist only, never a path built from the request."""

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from app.services import design_tokens

router = APIRouter(prefix="/assets", tags=["assets"])

FONT_CACHE = {"Cache-Control": "public, max-age=31536000, immutable"}


@router.get("/fonts/{filename}")
def get_font(filename: str) -> FileResponse:
    if filename not in set(design_tokens.FONT_FILES.values()):
        raise HTTPException(status_code=404, detail="font not found")
    return FileResponse(design_tokens.FONTS_DIR / filename, media_type="font/ttf", headers=FONT_CACHE)
