"""Prediction endpoints; single image and batch processing."""

import asyncio
import json
import logging
import os
import shutil
import stat
import tempfile
import zipfile
from json import JSONDecodeError
from pathlib import PurePosixPath
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from PIL import Image

from app.core.constants import FINAL_CLASSES
from app.core.model_runner import combine_and_filter_predictions
from app.services.coco_utils import filter_coco_by_classes, merge_coco_list, stats_from_coco
from app.services.file_manager import TaskState, create_task, get_task, get_task_dir
from app.services.inference import run_models_parallel
from app.config import settings
from app.services.visualization import draw_coco_on_image

logger = logging.getLogger(__name__)

router = APIRouter(tags=["predict"])
_single_slots = asyncio.Semaphore(1 if settings.low_memory_inference else settings.max_pool_workers)

# Valid image extensions for batch processing
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp", ".gif"}
SKIP_PATTERNS = ["._", ".DS_Store", "Thumbs.db", "desktop.ini", "~$"]


async def _save_upload_with_limit(upload: UploadFile, destination: str) -> None:
    """Stream an upload to disk without buffering an unbounded body in RAM."""
    total = 0
    try:
        with open(destination, "wb") as output:
            while chunk := await upload.read(1024 * 1024):
                total += len(chunk)
                if total > settings.max_upload_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Upload exceeds the {settings.max_upload_bytes}-byte limit.",
                    )
                output.write(chunk)
    except Exception:
        try:
            os.remove(destination)
        except OSError:
            pass
        raise

    if total == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")


def _safe_extract_zip(zip_path: str, destination: str) -> None:
    """Extract a bounded ZIP while rejecting traversal and link entries."""
    destination_root = os.path.realpath(destination)
    with zipfile.ZipFile(zip_path, "r") as archive:
        entries = archive.infolist()
        if len(entries) > settings.max_batch_entries:
            raise ValueError(
                f"ZIP contains more than {settings.max_batch_entries} entries."
            )

        total_uncompressed = 0
        validated = []
        for info in entries:
            normalized_name = info.filename.replace("\\", "/")
            relative = PurePosixPath(normalized_name)
            if (
                not normalized_name
                or relative.is_absolute()
                or ".." in relative.parts
                or relative == PurePosixPath(".")
            ):
                raise ValueError(f"Unsafe ZIP entry: {info.filename}")

            mode = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode):
                raise ValueError(f"ZIP links are not supported: {info.filename}")

            total_uncompressed += max(0, info.file_size)
            if total_uncompressed > settings.max_batch_uncompressed_bytes:
                raise ValueError(
                    "ZIP expands beyond the configured uncompressed-size limit."
                )

            target = os.path.realpath(os.path.join(destination_root, *relative.parts))
            if os.path.commonpath([destination_root, target]) != destination_root:
                raise ValueError(f"Unsafe ZIP destination: {info.filename}")
            validated.append((info, target))

        for info, target in validated:
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with archive.open(info, "r") as source, open(target, "wb") as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)


def _parse_selected_classes(classes: Optional[str]) -> list[str]:
    if classes is None or classes.strip() == "":
        return FINAL_CLASSES

    raw_classes = classes.strip()

    # Swagger UI uses "string" as the default placeholder for optional string
    # fields. Treat that placeholder as "no class filter" instead of failing.
    if raw_classes == "string":
        return FINAL_CLASSES

    try:
        parsed = json.loads(raw_classes)
    except JSONDecodeError as exc:
        parsed = [name.strip() for name in raw_classes.split(",") if name.strip()]
        if not parsed:
            return FINAL_CLASSES

    if isinstance(parsed, str):
        parsed = [parsed.strip()] if parsed.strip() else FINAL_CLASSES

    if not isinstance(parsed, list):
        raise HTTPException(
            status_code=422,
            detail=(
                "Invalid classes payload. Use a JSON array like "
                '["Border", "Gloss"] or a comma-separated list.'
            ),
        )
    if not all(isinstance(name, str) for name in parsed):
        raise HTTPException(status_code=422, detail="Each class entry must be a string.")
    if not parsed:
        raise HTTPException(status_code=422, detail="Please select at least one class.")

    normalized = [name.strip() for name in parsed if name.strip()]
    if not normalized:
        return FINAL_CLASSES

    invalid = [name for name in normalized if name not in FINAL_CLASSES]
    if invalid:
        raise HTTPException(
            status_code=422,
            detail=(
                "Unknown class name(s): "
                + ", ".join(invalid)
                + ". Use the /api/classes endpoint for the supported list."
            ),
        )

    return normalized


def _validate_thresholds(confidence: float, iou: float) -> None:
    if not 0.0 <= confidence <= 1.0:
        raise HTTPException(status_code=422, detail="confidence must be between 0 and 1.")
    if not 0.0 <= iou <= 1.0:
        raise HTTPException(status_code=422, detail="iou must be between 0 and 1.")


def _validate_image_file(path: str) -> None:
    try:
        with Image.open(path) as img:
            img.verify()
        with Image.open(path) as img:
            img.load()
    except Exception as exc:
        raise HTTPException(status_code=422, detail="Uploaded file is not a valid image.") from exc


@router.post("/predict/single")
async def predict_single(
    image: UploadFile = File(...),
    confidence: float = Form(0.25),
    iou: float = Form(0.3),
    classes: Optional[str] = Form(
        None,
        description='Optional class filter. Use JSON like ["Border","Gloss"] or a comma-separated list.',
    ),
):
    """Run 3 YOLO models on a single image and return combined COCO JSON."""
    selected_classes = _parse_selected_classes(classes)
    _validate_thresholds(confidence, iou)

    task = create_task()
    task_dir = get_task_dir(task.task_id)

    safe_name = os.path.basename(image.filename or "upload.jpg")
    if safe_name in {"", ".", ".."}:
        safe_name = "upload.jpg"
    source_dir = os.path.join(task_dir, "source")
    os.mkdir(source_dir)
    img_path = os.path.join(source_dir, safe_name)

    await _save_upload_with_limit(image, img_path)

    async with _single_slots:
        return await asyncio.to_thread(_predict_saved, task, img_path, confidence, iou, selected_classes)


def _predict_saved(task, img_path, confidence, iou, selected_classes):
    _validate_image_file(img_path)

    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            labels_folders = run_models_parallel(
                img_path,
                tmp_dir,
                confidence=confidence,
                iou=iou,
            )
            coco_json = combine_and_filter_predictions(img_path, labels_folders)

        filtered_coco = filter_coco_by_classes(coco_json, selected_classes)
        # The interactive viewer uses COCO directly. Render only on export.
        task.source_image_path = img_path
        task.selected_classes = selected_classes

        stats = stats_from_coco(filtered_coco)

        task.status = "completed"
        task.coco_json = filtered_coco
        task.stats = stats
        task.annotated_image_path = os.path.join(get_task_dir(task.task_id), "annotated.jpg")

        return {
            "task_id": task.task_id,
            "coco_json": filtered_coco,
            "stats": stats,
            "annotated_image_url": f"/api/download/{task.task_id}/annotated_image",
        }
    except HTTPException:
        raise
    except FileNotFoundError as exc:
        logger.exception("Single prediction failed due to missing file: task_id=%s", task.task_id)
        raise HTTPException(
            status_code=503,
            detail="Prediction backend is not ready.",
        ) from exc
    except ValueError as exc:
        logger.exception("Single prediction validation error: task_id=%s", task.task_id)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Unhandled single prediction error: task_id=%s", task.task_id)
        raise HTTPException(
            status_code=500,
            detail="Single prediction failed.",
        ) from exc


def _process_batch(
    task: TaskState,
    zip_path: str,
    confidence: float,
    iou: float,
    selected_classes: list[str],
):
    """Background worker for batch processing."""
    task_dir = get_task_dir(task.task_id)
    task.status = "processing"
    task.message = "Extracting archive"

    try:
        with tempfile.TemporaryDirectory() as extract_dir:
            _safe_extract_zip(zip_path, extract_dir)

            image_paths = []
            for root, dirs, files in os.walk(extract_dir):
                if "__MACOSX" in root:
                    continue
                dirs[:] = [d for d in dirs if d != "__MACOSX" and not d.startswith(".")]

                for fn in files:
                    if any(fn.startswith(p) for p in SKIP_PATTERNS) or fn.startswith("."):
                        continue
                    if os.path.splitext(fn)[1].lower() not in IMAGE_EXTENSIONS:
                        continue

                    full_path = os.path.join(root, fn)
                    if not os.path.isfile(full_path) or os.path.getsize(full_path) == 0:
                        continue

                    try:
                        with Image.open(full_path) as test_img:
                            test_img.verify()
                        with Image.open(full_path) as test_img:
                            test_img.load()
                            if test_img.size[0] == 0 or test_img.size[1] == 0:
                                continue
                        image_paths.append(full_path)
                    except Exception:
                        continue

            task.total = len(image_paths)
            if task.total == 0:
                task.status = "error"
                task.message = "No valid images found in uploaded ZIP."
                return

            for idx, path in enumerate(sorted(image_paths)):
                fn = os.path.basename(path)
                task.current_image = fn
                task.progress = idx
                task.message = f"Processing {fn}"

                try:
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        labels_folders = run_models_parallel(
                            path,
                            tmp_dir,
                            confidence=confidence,
                            iou=iou,
                        )
                        coco_json = combine_and_filter_predictions(path, labels_folders)

                    filtered = filter_coco_by_classes(coco_json, selected_classes)
                    task.batch_coco_list.append(filtered)

                    ann_path = os.path.join(task_dir, f"annotated_{idx}.jpg")
                    draw_coco_on_image(path, filtered, selected_classes, output_path=ann_path)
                    task.gallery.append({"filename": fn, "annotated_path": ann_path})

                    stats = stats_from_coco(filtered)
                    task.stats_per_image.append({"image": fn, "stats": stats})
                    for key, value in stats.items():
                        task.stats_summary[key] = task.stats_summary.get(key, 0) + value

                except Exception as exc:
                    logger.exception(
                        "Batch image processing error: task_id=%s image=%s",
                        task.task_id,
                        fn,
                    )
                    task.errors.append(f"Error processing {fn}: {exc}")

            task.progress = task.total

            if task.batch_coco_list:
                merged = merge_coco_list(task.batch_coco_list)
                task.coco_json = merged
                coco_path = os.path.join(task_dir, "annotations.json")
                with open(coco_path, "w") as f:
                    json.dump(merged, f, indent=2)

            if task.errors and not task.gallery:
                task.status = "error"
                task.message = "Batch processing failed for all images."
            else:
                task.status = "completed"
                task.message = "Batch processing completed"
    except Exception as exc:
        logger.exception("Batch task failed: task_id=%s", task.task_id)
        task.status = "error"
        task.message = f"Batch processing failed: {exc}"


@router.post("/predict/batch", status_code=202)
async def predict_batch(
    background_tasks: BackgroundTasks,
    zip_file: UploadFile = File(...),
    confidence: float = Form(0.25),
    iou: float = Form(0.3),
    classes: Optional[str] = Form(
        None,
        description='Optional class filter. Use JSON like ["Border","Gloss"] or a comma-separated list.',
    ),
):
    """Start batch processing of a ZIP archive."""
    selected_classes = _parse_selected_classes(classes)
    _validate_thresholds(confidence, iou)

    task = create_task()
    task_dir = get_task_dir(task.task_id)

    zip_path = os.path.join(task_dir, "upload.zip")
    await _save_upload_with_limit(zip_file, zip_path)

    if not zipfile.is_zipfile(zip_path):
        raise HTTPException(status_code=422, detail="Uploaded file is not a valid ZIP archive.")

    background_tasks.add_task(_process_batch, task, zip_path, confidence, iou, selected_classes)

    return {
        "task_id": task.task_id,
        "sse_url": f"/api/predict/batch/{task.task_id}/progress",
    }


@router.get("/predict/batch/{task_id}/progress")
async def batch_progress(task_id: str):
    """SSE endpoint streaming batch processing progress."""
    task = get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found.")

    async def event_stream():
        last_progress = -1
        while True:
            if task.progress != last_progress or task.status in ("completed", "error"):
                data = json.dumps(
                    {
                        "status": task.status,
                        "progress": task.progress,
                        "total": task.total,
                        "current_image": task.current_image,
                        "message": task.message,
                    }
                )
                yield f"data: {data}\n\n"
                last_progress = task.progress

            if task.status in ("completed", "error"):
                break

            await asyncio.sleep(0.5)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.get("/predict/batch/{task_id}/results")
async def batch_results(task_id: str):
    """Get final results for a completed batch task."""
    task = get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found.")

    if task.status != "completed":
        raise HTTPException(status_code=409, detail=f"Task is still {task.status}.")

    gallery = [
        {
            "filename": g["filename"],
            "annotated_url": f"/api/download/{task_id}/annotated/{idx}",
        }
        for idx, g in enumerate(task.gallery)
    ]

    return {
        "status": task.status,
        "total_processed": task.total - len(task.errors),
        "errors": task.errors,
        "coco_json": task.coco_json,
        "stats_per_image": task.stats_per_image,
        "stats_summary": task.stats_summary,
        "gallery": gallery,
    }
