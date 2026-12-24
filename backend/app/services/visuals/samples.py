"""One low-resolution sample per click. No proposal, writer, art director or judge needed."""

import logging
import secrets
from datetime import timedelta
from io import BytesIO

from PIL import Image
from sqlalchemy import delete, or_, update
from sqlmodel import Session, select

from app.models.visual_sample import VisualSample, now
from app.services.visuals import images, service, worker
from app.services.visuals.comfy import (
    ComfyCreditsExhausted,
    ComfyError,
    ComfySubmitFailed,
)

LOG = logging.getLogger(__name__)
TIMEOUT = timedelta(minutes=10)
RETENTION = timedelta(hours=1)
KEY_RETENTION = timedelta(days=1)
POLL = timedelta(seconds=5)
FAILED = service.UNAVAILABLE
UNCERTAIN = "The sample did not finish. It may still have used picture credits, so we did not try again by ourselves."
TIMEOUT_MESSAGE = "The sample took too long. It may still have used picture credits, so we did not try again by ourselves."
EXPIRED = "This sample has expired."


def preview(raw: bytes) -> bytes:
    """Same 3:1 framing as a proposal, with no print-sized intermediate or permanent asset."""
    with Image.open(BytesIO(raw)) as source:
        if source.width * source.height > 4_194_304:
            raise ValueError("Unexpected sample size")
        framed = images.crop_to_ratio(images.trim_borders(source), 3.0)
        out = BytesIO()
        framed.resize((768, 256), Image.Resampling.LANCZOS).save(out, "JPEG", quality=84, optimize=True)
        return out.getvalue()


def expire(engine, at):
    with Session(engine) as db:
        db.execute(delete(VisualSample).where(VisualSample.created_at <= at - KEY_RETENTION))
        db.execute(update(VisualSample).where(
            VisualSample.status == "ready", VisualSample.created_at <= at - RETENTION,
        ).values(status="failed", image=None, error=EXPIRED))
        db.execute(update(VisualSample).where(
            VisualSample.status.in_(("queued", "running")), VisualSample.created_at <= at - TIMEOUT,
        ).values(status="failed", prompt=None, job_id=None, error=TIMEOUT_MESSAGE))
        db.commit()


def claim(engine, at):
    """Commit the claim before contacting Comfy. Never repeat a submission with an uncertain outcome."""
    with Session(engine, expire_on_commit=False) as db:
        row = db.exec(select(VisualSample).where(
            VisualSample.created_at > at - TIMEOUT, VisualSample.next_check <= at,
            or_(VisualSample.status == "queued",
                (VisualSample.status == "running") & VisualSample.job_id.is_not(None)),
        ).order_by(VisualSample.next_check).limit(1)).first()
        if row is None:
            return None
        # Other workers can resume reads after the lease, but cannot repeat a paid POST.
        lease = at + timedelta(minutes=2)
        changed = db.execute(update(VisualSample).where(
            VisualSample.id == row.id, VisualSample.status == row.status, VisualSample.next_check <= at,
        ).values(status="running", next_check=lease, prompt=None)
            .execution_options(synchronize_session=False))
        db.commit()
        if changed.rowcount != 1:
            return None
        return row, lease


def _advance(client, sample):
    if not sample.job_id:
        job = client.submit(sample.prompt, model=sample.model, seed=secrets.randbits(31),
                            aspect_ratio="21:9", resolution="1K", sample=True)
        return {"job_id": job}
    state, _ = client.status(sample.job_id)
    if state == "running":
        return {}
    if state == "success":
        return {"status": "ready", "image": preview(client.fetch_image(sample.job_id)), "job_id": None}
    LOG.warning("Visual sample %s failed at the picture service", sample.id)
    return {"status": "failed", "error": FAILED, "job_id": None}


def tick(engine):
    claimed = claim(engine, now())
    if claimed is None:
        return False
    sample, lease = claimed
    client = None
    try:
        if not sample.job_id and service.credits_exhausted():
            raise ComfyCreditsExhausted(service.CREDITS_MESSAGE)
        client = worker._comfy()
        if client is None:
            raise RuntimeError("Missing Cloud configuration")
        result = _advance(client, sample)
    except ComfyCreditsExhausted:
        service.mark_credits_exhausted()
        result = {"status": "failed", "error": service.CREDITS_MESSAGE}
    except ComfySubmitFailed as exc:
        LOG.warning("Visual sample %s: %s", sample.id, worker.kind_of(exc))
        result = {"status": "failed", "error": UNCERTAIN}
    except ComfyError as exc:
        LOG.warning("Visual sample %s: %s", sample.id, worker.kind_of(exc))
        # Read failures can be transient. A submit timeout might already have spent credits.
        result = {} if sample.job_id else {"status": "failed", "error": FAILED}
    except Exception as exc:  # noqa: BLE001 - isolate worker failures without logging prompts
        LOG.warning("Visual sample processing failed (%s)", type(exc).__name__)
        result = {"status": "failed", "error": FAILED, "job_id": None}
    finally:
        if client:
            client.close()
    with Session(engine) as db:
        db.execute(update(VisualSample).where(
            VisualSample.id == sample.id, VisualSample.status == "running", VisualSample.next_check == lease,
        ).values(next_check=now() + POLL, **result))
        db.commit()
    return True


def run_samples(engine, stop, enabled):
    cleanup = now()
    while not stop.is_set():
        try:
            at = now()
            if at >= cleanup:
                expire(engine, at)
                cleanup = at + timedelta(seconds=30)
            if enabled and tick(engine):
                continue
        except Exception as exc:  # noqa: BLE001 - isolate worker failures without logging prompts
            LOG.error("Visual sample worker failed (%s)", type(exc).__name__)
        stop.wait(2 if enabled else 30)
