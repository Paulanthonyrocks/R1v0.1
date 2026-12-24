import datetime
import collections.abc
import os
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, field_validator
import logging

from app.config import get_current_config
from app.dependency_injection import get_feed_manager, get_video_manager, get_road_service
from app.services.video_processor import VideoManager
from app.services.road_service import RoadService
from app.utils.placement_query import feed_matches_placement
from app.database import get_database_manager

router = APIRouter()
logger = logging.getLogger(__name__)


class StartRecordingRequest(BaseModel):
    stream_id: str
    output_filename: str
    frame_rate: float = 10.0

    @field_validator("output_filename")
    @classmethod
    def _no_path_traversal(cls, v: str) -> str:
        """Audit H3 (2026-08-23): client-controlled output_filename was joined with
        os.path.join(output_directory, ...) unsanitized, letting '../../' escape the
        recordings dir (authenticated arbitrary file write). Restrict to a bare
        filename; strip any directory components entirely."""
        name = os.path.basename(v.replace("\\", "/")).strip()
        if not name or name in {".", ".."} or name.startswith("."):
            raise ValueError("output_filename must be a bare file name (no paths)")
        if not name.endswith(".mp4"):
            name += ".mp4"
        return name


class RecordingResponse(BaseModel):
    """Result of a start/stop recording command."""

    message: str
    output_path: Optional[str] = None


class ProcessedVideoResponse(BaseModel):
    id: int
    stream_id: str
    file_path: str
    start_time: str
    end_time: str
    duration: float

    class Config:
        from_attributes = True


def convert_datetime_to_iso(obj):
    if isinstance(obj, datetime.datetime):
        return obj.isoformat()
    elif isinstance(obj, str) or isinstance(obj, bytes):
        return obj
    elif isinstance(obj, collections.abc.Mapping):
        return {k: convert_datetime_to_iso(v) for k, v in obj.items()}
    elif isinstance(obj, collections.abc.Iterable):
        return [convert_datetime_to_iso(i) for i in obj]
    else:
        return obj


@router.get("/stream/{stream_id:path}", response_model=None)
async def stream_video(stream_id: str):
    """
    DEPRECATED. Live frames are delivered via the WebSocket VIDEO_FRAME
    subscription. The legacy MJPEG generator now returns 501 so any stale
    clients fail fast instead of silently hanging on an unreachable queue.
    """
    raise HTTPException(
        status_code=501,
        detail=(
            "MJPEG streaming is no longer supported. "
            "Subscribe to VIDEO_FRAME messages over the WebSocket API instead."
        ),
    )


@router.post("/record/start", response_model=RecordingResponse)
async def start_video_recording(
    request: StartRecordingRequest,
    video_manager: VideoManager = Depends(get_video_manager),
    feed_manager=Depends(get_feed_manager),
):
    """
    Start a recording for the given stream.

    Recording writes decoded frames to disk via VideoProcessor.
    The pipeline is enabled per-feed in config (video_output.enabled=true)
    and per-stream via the live_feed_manager when the stream actually has
    a running pipeline.
    """
    config = get_current_config()
    if not config.get("video_output", {}).get("enabled", False):
        raise HTTPException(
            status_code=503,
            detail=(
                "Recording is disabled in config (video_output.enabled=false). "
                "Set it to true to enable. The recording pipeline is wired but opt-in."
            ),
        )

    processor = video_manager.get_processor(request.stream_id, feed_manager)
    success = await processor.start_recording(
        request.output_filename,
        request.frame_rate,
    )
    if success:
        return {
            "message": f"Recording started for stream {request.stream_id}",
            "output_path": os.path.join(
                "backend", "data", "processed_videos", request.output_filename
            ),
        }
    raise HTTPException(
        status_code=400,
        detail=f"Failed to start recording for stream {request.stream_id}",
    )


@router.post("/record/stop", response_model=RecordingResponse)
async def stop_video_recording(
    stream_id: str, video_manager: VideoManager = Depends(get_video_manager),
    feed_manager=Depends(get_feed_manager),
):
    config = get_current_config()
    if not config.get("video_output", {}).get("enabled", False):
        raise HTTPException(
            status_code=503,
            detail="Recording is disabled in config (video_output.enabled=false).",
        )
    processor = video_manager.get_processor(stream_id, feed_manager)
    success = await processor.stop_recording()
    if success:
        return {"message": f"Recording stopped for stream {stream_id}"}
    raise HTTPException(
        status_code=400, detail=f"Failed to stop recording for stream {stream_id}"
    )


@router.get("/processed-videos", response_model=List[ProcessedVideoResponse])
async def get_processed_videos_metadata(
    stream_id: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    road_id: Optional[str] = None,
    dir: Optional[str] = None,
    db_manager=Depends(get_database_manager),
    feed_manager=Depends(get_feed_manager),
    road_service: RoadService = Depends(get_road_service),
):
    videos = await db_manager.get_processed_videos(stream_id, limit, offset)
    # Placement tagging: road_id/dir filter recordings by the camera's
    # assigned road and facing direction (same query language as the map
    # search), resolved from the feed registry.
    if road_id or dir:
        roads = await road_service.list_roads()
        placement = {}
        for fid, proc in feed_manager.process_registry.items():
            cfg = proc.get("config_info")
            if cfg is not None:
                placement[fid] = cfg.model_dump() if hasattr(cfg, "model_dump") else dict(cfg)
        videos = [
            v for v in videos
            if v.stream_id in placement
            and feed_matches_placement(placement[v.stream_id], road_id, dir, roads)
        ]
    return videos


@router.get("/processed-videos/{video_id}/download", response_model=None)
async def download_processed_video(
    video_id: int,
    db_manager=Depends(get_database_manager),
):
    video_entry = await db_manager.get_processed_video_by_id(video_id)
    if not video_entry:
        raise HTTPException(status_code=404, detail="Video not found")

    file_path = video_entry.file_path
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="Video file not found on server")

    # Path traversal guard: file must resolve (following symlinks) into one of
    # the configured output directories. ``realpath`` catches symlinks pointing
    # outside the allowed dir, which ``abspath`` alone would miss.
    resolved_file = os.path.realpath(video_entry.file_path)
    allowed_dirs = [
        os.path.realpath(d)
        for d in (
            get_current_config().get("video_output", {}).get("output_directory"),
            get_current_config().get("video_processing", {}).get("output_directory"),
        )
        if d
    ]
    # Fallback if no dir from config
    if not allowed_dirs:
        allowed_dirs = [os.path.realpath("backend/data/processed_videos")]
    if not any(
        resolved_file == d or resolved_file.startswith(d + os.sep)
        for d in allowed_dirs
    ):
        logger.warning(
            f"download_processed_video blocked: '{resolved_file}' not in {allowed_dirs}"
        )
        raise HTTPException(status_code=403, detail="Access denied")

    return FileResponse(
        path=file_path, filename=os.path.basename(file_path), media_type="video/mp4"
    )
