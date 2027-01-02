
import logging
import logging.config
import os
import threading
from pathlib import Path
from typing import Dict, Any, List, Optional
from pydantic import BaseModel, Field, ConfigDict
from pydantic_settings import BaseSettings, SettingsConfigDict

# Assuming load_config is defined in utils.utils
from app.utils.config import load_config, load_yaml_strict, ConfigError
from app.utils.secrets_manager import secrets

logger = logging.getLogger("app.config")

class LoggingConfig(BaseModel):
    version: int = 1
    disable_existing_loggers: bool = False
    formatters: Dict[str, Any] = {}
    handlers: Dict[str, Any] = {}
    loggers: Dict[str, Any] = {}

class DatabaseConfig(BaseModel):
    db_path: str = "backend/data/vehicle_data.db"
    # Optional live SQLite path. Empty = auto: when db_path lives under
    # /kaggle (overlayfs, corrupts SQLite mid-run) the live DB is kept on
    # tmpfs -- /dev/shm/route_one/<name> preferred, /tmp/route_one/<name>
    # fallback (capacity-guarded, see DatabaseManager._pick_live_db_dir) --
    # and db_path becomes the durable snapshot mirror; otherwise live ==
    # db_path. Set this to db_path to disable the split.
    live_db_path: str = ""
    connection_timeout: int = 30
    query_timeout: int = 60
    cache_size: int = 128
    chunk_size: int = 100
    # Planning-tier rollup bucket size (seconds). Read by DatabaseManager
    # for prune-time rollups so count/speed/turn-movement history outlives
    # the raw retention window. Declared here because `database` is a typed
    # model: a YAML-only key would be silently dropped by pydantic.
    rollup_bucket_seconds: int = 900
    # Periodic DB maintenance interval (minutes). 0 (or negative) = DISABLED.
    # The database writer refreshes the durable snapshot (SQLite backup API)
    # or, with no mirror configured, VACUUMs the live DB in place every N
    # minutes. Never swaps the live inode. Declared here because `database`
    # is a typed model: a YAML-only key would be silently dropped by pydantic.
    rotation_interval_minutes: int = 0
    schema_: Dict[str, str] = Field(..., alias='schema')
    timescaledb: Dict[str, Any] = {}
    model_config = ConfigDict(populate_by_name=True)

class RedisConfig(BaseModel):
    host: str = "localhost"
    port: int = 6379
    db: int = 0
    password: Optional[str] = None
    enabled: bool = True

class MongoDBConfig(BaseModel):
    uri: str = "mongodb://localhost:27017/"
    database_name: str = "traffic_hub"
    enabled: bool = True

class PerformanceConfig(BaseModel):
    gpu_acceleration: bool = True
    video_gpu_acceleration: bool = False  # For HW accelerated decoding/encoding
    image_gpu_acceleration: bool = False  # For GPU-based image ops (resizing, etc.)
    # When true, the inference-pool autoscaler never scales up OR down. The
    # flag was previously declared only in config.yaml; because PerformanceConfig
    # lacked the field, pydantic silently dropped it on validation and the
    # scaler (feed_manager._scaling_monitor) always fell through to adaptive
    # scaling -- so a "pinned" pool of 8 would still auto-grow under load and
    # churn GPU model reloads. Declaring it here preserves the value end-to-end.
    # Default True to match config.yaml. PerformanceConfig is pydantic-validated;
    # if this default drifts away from config.yaml, schema-driven tools (tests,
    # docs generators) will report the wrong behavior.
    pin_inference_pool: bool = True
    inference_pool_size: int = 24
    memory_limit_percent: int = 80
    max_concurrent_feeds: int = 10
    auto_optimize: bool = True
    batch_size: int = 1
    cpu_limit_percent: int = 95
    cpu_threshold_for_skip_increase: int = 85
    inference_timeout: float = 0.05
    long_sleep_after_increase: int = 10
    max_global_skip_factor: float = 2.0
    min_global_skip_factor: float = 1.0
    queue_fullness_threshold_for_skip_increase: float = 0.8
    queue_max_size: int = 500
    skip_factor_adjustment_interval: float = 360.0
    skip_factor_decrease_step: float = 0.05
    skip_factor_increase_step: float = 0.1
    use_shared_memory: bool = True
    use_shm: bool = True
    # Aligned to config.yaml (6000). The runtime never reads this field -- workers
    # use config.get("performance", {}).get("shm_pool_size", 100) -- but keep the
    # schema default consistent with the shipped tune instead of the stale 2000.
    shm_pool_size: int = 6000


class WebSocketRateLimitConfig(BaseModel):
    rate: float = 5.0  # tokens per second
    capacity: float = 10.0  # max tokens

class AppConfig(BaseSettings):
    project_root_dir: str = str(Path(__file__).resolve().parent.parent.parent)
    data_dir: str = os.getenv("DATA_DIR", str(Path(__file__).resolve().parent.parent / "data"))
    
    logging: Dict[str, Any] = {}
    database: DatabaseConfig = DatabaseConfig(schema={})
    redis: RedisConfig = RedisConfig()
    mongodb: MongoDBConfig = MongoDBConfig()
    performance: PerformanceConfig = PerformanceConfig()
    websocket: Dict[str, Any] = {
        "max_connections": 1000,
        "rate_limit": {"rate": 5.0, "capacity": 10.0}
    }
    firebase_admin: Dict[str, Any] = {"auth_enabled": False}
    video_input: Dict[str, Any] = {"sample_videos": []}
    video_output: Dict[str, Any] = {"enabled": False, "output_directory": "backend/data/recordings", "fps": 10}
    # Top-level `reid` is read ONLY for persistence_path (config.py:191-198).
    # similarity_threshold is dead here: the live ReID gate reads
    # vehicle_detection.reid.similarity_threshold (reid_manager.py:25).
    reid: Dict[str, Any] = {"persistence_path": "backend/data/reid_gallery.pkl"}
    prediction_scheduler: Dict[str, Any] = {"enabled": True}
    # Base default aligned to the shipped config.yaml intent + main.py fallback
    # (crack #6): a caller that skips the yaml must still auto-start feed
    # processing rather than silently leaving the pipeline idle.
    auto_start_processing: bool = True
    file_watcher: Dict[str, Any] = {"enabled": False}
    post_startup_processing: Dict[str, Any] = {"enabled": False}
    cors: Dict[str, Any] = {"allowed_origins": []}
    
    # New settings for dynamic paths
    feeds_config_path: str = "backend/data/feeds_config.json"
    snapshots_dir: str = "backend/data/snapshots"
    advanced_analytics: Dict[str, Any] = {}
    analytics_service: Dict[str, Any] = {}
    anomaly_detection: Dict[str, Any] = {}
    behavior_analysis: Dict[str, Any] = {}
    calibration: Dict[str, Any] = {}
    feed_manager: Dict[str, Any] = {}
    fps: int = 15
    github: Dict[str, Any] = {}
    incident_detection: Dict[str, Any] = {}
    inference: Dict[str, Any] = {}
    ingestion: Dict[str, Any] = {}
    interface: Dict[str, Any] = {}
    kalman_filter_params: Dict[str, Any] = {}
    lane_detection: Dict[str, Any] = {}
    llm: Dict[str, Any] = {}
    log_files: Dict[str, Any] = {}
    ml_model: Dict[str, Any] = {}
    ocr_engine: Dict[str, Any] = {}
    openvino: Dict[str, Any] = {}
    pavement_analysis: Dict[str, Any] = {}
    personalized_routing: Dict[str, Any] = {}
    perspective_calibration: Dict[str, Any] = {}
    pixels_per_meter: int = 30
    queue_log_interval: float = 120.0
    roi_processing: Dict[str, Any] = {}
    route_optimization: Dict[str, Any] = {}
    simulation: Dict[str, Any] = {}
    speed_limit: int = 60
    stopped_speed_threshold_kmh: int = 5
    storage: Dict[str, Any] = {}
    tracking: Dict[str, Any] = {}
    traffic_predictor_model_path: str = ""
    v2x: Dict[str, Any] = {}
    vehicle_detection: Dict[str, Any] = {}
    video_processing: Dict[str, Any] = {}
    vis_options_default: List[str] = []
    vru_analysis: Dict[str, Any] = {}
    tailgating: Dict[str, Any] = {}
    behavior_events: Dict[str, Any] = {}
    collision_detection: Dict[str, Any] = {}
    headway: Dict[str, Any] = {}
    turning_movements: Dict[str, Any] = {}
    negative_mining: Dict[str, Any] = {}
    temporal_fusion: Dict[str, Any] = {}
    multi_scale: Dict[str, Any] = {}
    camera_motion: Dict[str, Any] = {}
    weather_service: Dict[str, Any] = {}
    
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="allow",
        populate_by_name=True
    )


# The repo's canonical data home is <root>/backend/data. Config values use
# BOTH spellings ("backend/data/x" and bare "data/x"), and a bare Path() on
# either is CWD-relative: correct only when the process happens to run from
# the repo root. Started from backend/ (the natural Kaggle pattern),
# "backend/data/evidence" becomes backend/backend/data/evidence -- which is
# exactly what bit the Dec-15 deploy. This helper anchors both spellings to
# the same physical place regardless of cwd.
_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def resolve_project_path(path: Any, root: Optional[str] = None) -> str:
    """Anchor a repo data path to <root>/backend (canonical data home).

    Absolute paths pass through unchanged. "backend/data/x" resolves against
    the project root; bare "data/x" (and other top-level data dirs) resolves
    against <root>/backend when that directory exists (the /app-style layout
    without a backend/ dir falls back to root-relative). Anything else
    resolves against the project root, matching _resolve_paths.
    """
    if not path:
        return path
    p = Path(path)
    if p.is_absolute():
        return str(p)
    root_dir = Path(root) if root else _PROJECT_ROOT
    backend_dir = root_dir / "backend"
    parts = p.parts
    if parts and parts[0] == "backend":
        return str((root_dir / p).resolve())
    if parts and parts[0] == "data" and backend_dir.is_dir():
        return str((backend_dir / p).resolve())
    return str((root_dir / p).resolve())


def _resolve_paths(config: AppConfig) -> None:
    """
    Resolves relative paths in the configuration to absolute paths based on the project root.
    Ensures necessary directories exist.
    """
    root_dir = Path(config.project_root_dir).resolve()
    
    # 1. Resolve data_dir (absolute path)
    data_path = Path(config.data_dir).resolve()
    config.data_dir = str(data_path)
    data_path.mkdir(parents=True, exist_ok=True)
    
    # 2. Resolve database path (relative to project root)
    db_p = Path(config.database.db_path)
    if not db_p.is_absolute():
        config.database.db_path = str((root_dir / db_p).resolve())
    live_p = Path(config.database.live_db_path) if config.database.live_db_path else None
    if live_p is not None and not live_p.is_absolute():
        config.database.live_db_path = str((root_dir / live_p).resolve())
    
    # 3. Resolve other paths relative to project root
    paths_to_resolve = {
        "video_output_dir": (config.video_output.get("output_directory"), "video_output"),
        "reid_path": (config.reid.get("persistence_path"), "reid"),
        "feeds_path": (config.feeds_config_path, None),
        "snapshots_path": (config.snapshots_dir, None),
    }
    
    # Special handling for nested dicts
    if not Path(config.video_output.get("output_directory", "")).is_absolute():
        out_dir = (root_dir / config.video_output.get("output_directory", "recordings")).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        config.video_output["output_directory"] = str(out_dir)
        
    if not Path(config.reid.get("persistence_path", "")).is_absolute():
        reid_p = config.reid.get("persistence_path", "reid_gallery.pkl")
        if Path(reid_p).name == reid_p:
            # Only a filename provided, resolve relative to data_dir
            config.reid["persistence_path"] = str((Path(config.data_dir) / reid_p).resolve())
        else:
            # Path provided, resolve relative to root_dir
            config.reid["persistence_path"] = str((root_dir / reid_p).resolve())
        
    if not Path(config.feeds_config_path).is_absolute():
        config.feeds_config_path = str((root_dir / config.feeds_config_path).resolve())
        
    if not Path(config.snapshots_dir).is_absolute():
        snap_dir = (root_dir / config.snapshots_dir).resolve()
        snap_dir.mkdir(parents=True, exist_ok=True)
        config.snapshots_dir = str(snap_dir)

    # Evidence dir: was a bare Path() downstream, so "backend/data/evidence"
    # stayed CWD-relative and landed in backend/backend/data/evidence when the
    # app ran from backend/ (the Dec-15 deploy's natural start dir). Anchor it
    # here, and create it like snapshots, so every EvidenceService (router,
    # incident_manager) inherits an absolute path from the model dump.
    evidence_cfg = getattr(config, "evidence", None)
    if isinstance(evidence_cfg, dict):
        ev_dir = evidence_cfg.get("dir")
        if ev_dir and not Path(ev_dir).is_absolute():
            resolved = resolve_project_path(ev_dir, str(root_dir))
            evidence_cfg["dir"] = resolved
            Path(resolved).mkdir(parents=True, exist_ok=True)

    # roads/presets JSON paths: same CWD-relative shape (services construct
    # Path(persistence_path) directly); anchor both spellings consistently.
    for attr in ("roads_config_path", "presets_config_path"):
        val = getattr(config, attr, None)
        if val and not Path(val).is_absolute():
            setattr(config, attr, resolve_project_path(val, str(root_dir)))

    # Hard-negative mining output_dir: config.yaml sets "data/hard_negatives"
    # expecting <root>/backend/data/hard_negatives, but inference_worker used
    # project_root_dir directly (landing in <root>/data/hard_negatives instead).
    nm_cfg = getattr(config, "negative_mining", None)
    if isinstance(nm_cfg, dict):
        nm_dir = nm_cfg.get("output_dir")
        if nm_dir and not Path(nm_dir).is_absolute():
            nm_cfg["output_dir"] = resolve_project_path(nm_dir, str(root_dir))

    # Resolve sample feed paths in post_startup_processing
    post_startup = config.post_startup_processing
    if isinstance(post_startup, dict) and "sample_feeds" in post_startup:
        feeds = post_startup["sample_feeds"]
        if isinstance(feeds, list):
            for feed in feeds:
                if isinstance(feed, dict) and "path" in feed:
                    feed_path = Path(feed["path"])
                    if not feed_path.is_absolute():
                        feed["path"] = str((root_dir / feed_path).resolve())


_config_lock = threading.Lock()
_config_instance: Optional[AppConfig] = None

def initialize_config(config_path: Optional[str] = None, force: bool = False) -> AppConfig:
    """
    Loads and validates the configuration.
    When force=True (reload path), replaces an existing instance atomically.
    """
    global _config_instance
    with _config_lock:
        if _config_instance is not None and not force:
            return _config_instance

        # Load critical secrets from SecretsManager into environment
        for key in ["JWT_SECRET_KEY", "DATABASE_PASSWORD", "API_KEY", "FIREBASE_CREDENTIALS"]:
            val = secrets.get_secret(key)
            if val:
                os.environ[key] = val
                logger.info(f"Loaded secret '{key}' from SecretsManager.")

        if config_path is None:
            path_to_load = (Path(__file__).resolve().parent.parent / "configs" / "config.yaml")
        else:
            path_to_load = Path(config_path)

        try:
            raw_config = load_config(path_to_load)
            # Load feature flags file (#10)
            features_path = path_to_load.parent / "features.yaml"
            if features_path.exists():
                try:
                    with open(features_path, "r") as f:
                        features_cfg = load_yaml_strict(f) or {}
                    if "feature_flags" not in raw_config:
                        raw_config["feature_flags"] = {}
                    for k, v in features_cfg.items():
                        if k in {"route_optimization", "personalized_routing", "advanced_analytics"}:
                            raw_config["feature_flags"][k] = bool(v.get("enabled", False)) if isinstance(v, dict) else bool(v)
                except Exception as e:
                    logger.debug(f"features.yaml load skipped: {e}")
            # Configure and validate logging
            if "logging" in raw_config:
                try:
                    # Validate logging structure with Pydantic
                    LoggingConfig(**raw_config["logging"])
                    
                    # Resolve log paths relative to the backend directory
                    backend_dir = Path(__file__).resolve().parent.parent
                    logging_config = raw_config["logging"]
                    if "handlers" in logging_config:
                        for handler_name, handler_config in logging_config["handlers"].items():
                            if "filename" in handler_config:
                                log_file = Path(handler_config["filename"])
                                if not log_file.is_absolute():
                                    log_file = backend_dir / log_file
                                log_file.parent.mkdir(parents=True, exist_ok=True)
                                handler_config["filename"] = str(log_file)
                    
                    logging.config.dictConfig(logging_config)
                except Exception as e:
                    logger.error(f"Logging configuration invalid: {e}")
            
            # Validate and create config instance
            _config_instance = AppConfig(**raw_config)
            
            # Resolve all relative paths to absolute paths
            _resolve_paths(_config_instance)
            
            logger.info(f"Configuration initialized. Data dir: {_config_instance.data_dir}")
            return _config_instance
        except Exception as e:
            logger.error(f"Config Init Failed: {e}")
            raise RuntimeError(f"Config Init Failed: {e}")

def set_config_instance(config_dict: Dict[str, Any]) -> AppConfig:
    """
    Sets the global configuration instance from a dictionary.
    Useful for workers that already have the config passed in.
    """
    global _config_instance
    with _config_lock:
        _config_instance = AppConfig(**config_dict)
        _resolve_paths(_config_instance)
        return _config_instance

def get_current_config() -> AppConfig:
    if _config_instance is None:
        raise RuntimeError("Config not initialized")
    return _config_instance


# Optional: Function to reload config (similar logic to router, but maybe called differently)
def reload_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Forces a reload of the configuration. Use with caution, especially with multiple workers.
    Returns the newly loaded config.

    AUDIT FIX (2026-08-24): the singleton was nulled OUTSIDE _config_lock, so a
    concurrent get_current_config() could observe None and raise "Config not
    initialized" mid-reload, and a racing initialize_config could double-init.
    The swap now happens atomically inside initialize_config's own lock (which
    assigns the new instance before releasing). Note: this function currently has
    zero callers — kept as a supported admin entry point.
    """
    logger.warning("Attempting configuration reload...")
    
    # Invalidate RedisClient singletons to force reconnection with new config
    try:
        from app.utils.redis_client import RedisClient
        RedisClient.reset()
    except Exception as e:
        logger.error(f"Failed to reset RedisClient during config reload: {e}")
        
    return initialize_config(config_path, force=True)  # locked internally; atomic swap



