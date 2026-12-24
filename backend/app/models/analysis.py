from typing import List, Dict, Any, Optional, ClassVar
from datetime import datetime, timezone
from pydantic import BaseModel, ConfigDict, Field

from app.models import traffic


class TrendDataPoint(BaseModel):
    timestamp: datetime
    total_vehicles: Optional[int] = None
    avg_speed: Optional[float] = None
    congestion_index: Optional[float] = None
    speeding_vehicles: Optional[int] = None
    high_density_lanes: Optional[int] = None


class LocationPredictionRequest(BaseModel):
    location: traffic.LocationModel
    prediction_time: Optional[datetime] = None
    prediction_window_hours: Optional[int] = Field(default=24, ge=1, le=168)
    include_historical_context: Optional[bool] = Field(default=True)


class PredictionResponse(BaseModel):
    location: traffic.LocationModel
    prediction_time: datetime
    incident_likelihood: float = Field(..., ge=0, le=1)
    confidence_score: float = Field(..., ge=0, le=1)
    contributing_factors: List[str]
    recommendations: List[str]
    historical_context: Optional[Dict[str, Any]]


class TrendQuery(BaseModel):
    start_time: datetime
    end_time: datetime
    region_id: Optional[str] = None
    sensor_ids: Optional[List[str]] = None
    aggregation_interval_minutes: Optional[int] = Field(60, ge=5)


class AnomalyDetectionRequest(BaseModel):
    traffic_data_points: List[traffic.TrafficData]


class IncidentPredictionRequest(BaseModel):
    location: traffic.LocationModel
    prediction_time: Optional[datetime] = None


class NodeCongestionData(BaseModel):
    id: str = Field(
        ...,
        description="Unique identifier for the node (e.g., 'lat,lon' string or a specific ID).",
    )
    name: str = Field(..., description="Display name for the node.")
    latitude: float = Field(..., description="Latitude of the node.")
    longitude: float = Field(..., description="Longitude of the node.")
    congestion_score: Optional[float] = Field(
        None, description="Calculated congestion score for the node (0-100)."
    )
    vehicle_count: Optional[int] = Field(
        None, description="Number of vehicles detected at the node."
    )
    average_speed: Optional[float] = Field(
        None, description="Average speed of vehicles at the node (km/h)."
    )
    timestamp: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="Timestamp of the latest data point for this node.",
    )

    class Config:
        from_attributes = True
        json_schema_extra = {
            "example": {
                "id": "34.0522,-118.2437",
                "name": "Node at (34.0522, -118.2437)",
                "latitude": 34.0522,
                "longitude": -118.2437,
                "congestion_score": 65.5,
                "vehicle_count": 50,
                "average_speed": 25.0,
                "timestamp": "2023-10-27T10:30:00Z",
            }
        }


class AllNodesCongestionResponse(BaseModel):
    nodes: List[NodeCongestionData]
    schema_extra: ClassVar[dict] = {
        "example": {
            "nodes": [
                {
                    "id": "34.0522,-118.2437",
                    "name": "Node at (34.0522, -118.2437)",
                    "latitude": 34.0522,
                    "longitude": -118.2437,
                    "congestion_score": 65.5,
                    "vehicle_count": 50,
                    "average_speed": 25.0,
                    "timestamp": "2023-10-27T10:30:00Z",
                },
                {
                    "id": "40.7128,-74.0060",
                    "name": "Node at (40.7128, -74.0060)",
                    "latitude": 40.7128,
                    "longitude": -74.0060,
                    "congestion_score": 30.2,
                    "vehicle_count": 20,
                    "average_speed": 45.0,
                    "timestamp": "2023-10-27T10:35:00Z",
                },
            ]
        }
    }


# --- Planning / analytics read-path response models (2026-12) ---
# All aggregate shapes use extra="allow": these payloads are built by
# DatabaseManager / AdvancedAnalyticsService with evolving extra keys and the
# response model documents the stable contract without dropping new fields.


class ODMatrixResponse(BaseModel):
    """Origin-destination matrix keyed by feed (or road corridor)."""

    model_config = ConfigDict(extra="allow")

    matrix: Dict[str, Any] = {}
    metadata: Dict[str, Any] = {}
    error: Optional[str] = None


class HeatmapRoadPoint(BaseModel):
    """One WGS84 heatmap point snapped to the road registry."""

    model_config = ConfigDict(extra="allow")

    feed_id: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    road_id: Optional[str] = None
    road_name: Optional[str] = None
    chainage_m: Optional[float] = None
    road_bearing_deg: Optional[float] = None


class MovementSummaryResponse(BaseModel):
    """Turning-movement aggregate over the retained window."""

    model_config = ConfigDict(extra="allow")

    total: int = 0
    by_movement: Dict[str, int] = {}
    by_lane_transition: Dict[str, int] = {}
    by_class: Dict[str, int] = {}
    first_seen: Optional[float] = None
    last_seen: Optional[float] = None
    hours: Optional[int] = None
    feed_id: Optional[str] = None
    provenance: Optional[Dict[str, Any]] = None


class CountMatrixResponse(BaseModel):
    """TMAS-style 15-min bucket count matrix (rollups + raw merge)."""

    model_config = ConfigDict(extra="allow")

    hours: int = 0
    bucket_minutes: int = 0
    feed_id: Optional[str] = None
    buckets: List[Dict[str, Any]] = []
    movement_totals: Dict[str, int] = {}
    provenance: Optional[Dict[str, Any]] = None


class VRUConflictSummaryResponse(BaseModel):
    """VRU near-miss conflict summary with exposure-normalized rate."""

    model_config = ConfigDict(extra="allow")

    hours: int = 0
    feed_id: Optional[str] = None
    total: int = 0
    by_feed: Dict[str, Any] = {}
    by_vru_class: Dict[str, Any] = {}
    by_severity: Dict[str, Any] = {}
    top_conflicts: List[Dict[str, Any]] = []
    mean_ttc_sec: Optional[float] = None
    conflict_rate: Dict[str, Any] = {}
    provenance: Optional[Dict[str, Any]] = None


class VRUNetworkResponse(BaseModel):
    """VRU conflicts re-keyed onto road corridors."""

    model_config = ConfigDict(extra="allow")

    hours: int = 0
    bucket_m: float = 0
    corridors: Dict[str, Any] = {}
    labels: Dict[str, Any] = {}
    total_conflicts: int = 0
    provenance: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


class NegativeSample(BaseModel):
    """One hard-negative frame from the labeling queue."""

    model_config = ConfigDict(extra="allow")

    timestamp: Optional[float] = None
    feed_id: Optional[str] = None
    frame_index: Optional[int] = None
    image_path: Optional[str] = None
    n_band_detections: Optional[int] = None
    n_detections: Optional[int] = None
    band_conf_min: Optional[float] = None
    band_conf_max: Optional[float] = None
    meta: Optional[Any] = None


class EmissionsResponse(BaseModel):
    """CO2 estimate from live metrics (degraded response carries `error`)."""

    model_config = ConfigDict(extra="allow")

    hourly_co2_kg: float = 0.0
    active_vehicles: int = 0
    avg_speed_kmh: float = 0.0
    method: Optional[str] = None
    window_hours: int = 0
    error: Optional[str] = None


class TrackSummaryRow(BaseModel):
    """One per-track lifecycle summary row."""

    model_config = ConfigDict(extra="allow")

    feed_id: Optional[str] = None
    track_id: Optional[Any] = None
    global_vehicle_id: Optional[Any] = None
    class_id: Optional[Any] = None
    class_name: Optional[Any] = None
    hits: Optional[int] = None
    duration_seconds: Optional[float] = None
    last_seen: Optional[float] = None
    last_speed: Optional[float] = None
    lane: Optional[Any] = None
    occluded: Optional[Any] = None
    license_plate: Optional[Any] = None


class JourneyLeg(BaseModel):
    """One feed-visit leg of a reconstructed cross-feed journey."""

    model_config = ConfigDict(extra="allow")

    feed_id: str
    first_seen: float
    last_seen: float
    samples: int


class VehicleJourney(BaseModel):
    """A cross-feed journey (>= min_legs legs) for one ReID identity."""

    model_config = ConfigDict(extra="allow")

    global_vehicle_id: str
    legs: List[JourneyLeg] = []


class SafetyEventStatsResponse(BaseModel):
    """Safety-event counts per feed/subtype plus per-1000-vehicle rates."""

    model_config = ConfigDict(extra="allow")

    hours: int = 0
    by_feed: Dict[str, Any] = {}
    total_events: int = 0
    vehicles_observed: int = 0
    events_per_1000_vehicles: Optional[float] = None
    error: Optional[str] = None


class FeedHealthRow(BaseModel):
    """One persisted feed-health snapshot."""

    model_config = ConfigDict(extra="allow")

    timestamp: Optional[float] = None
    feed_id: Optional[str] = None
    status: Optional[str] = None
    fps: Optional[float] = None
    error: Optional[str] = None
    slot: Optional[Any] = None


class WeatherObservationRow(BaseModel):
    """One persisted weather observation."""

    model_config = ConfigDict(extra="allow")

    timestamp: Optional[float] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    temperature_c: Optional[float] = None
    conditions: Optional[str] = None
    wind_speed_ms: Optional[float] = None
    precip_probability: Optional[float] = None
    provider: Optional[str] = None


class IncidentLifecycleResponse(BaseModel):
    """Incident lifecycle aggregates (open/closed + time-to-last-update)."""

    model_config = ConfigDict(extra="allow")

    hours: int = 0
    total: int = 0
    open: int = 0
    closed: int = 0
    by_severity: Dict[str, int] = {}
    mean_seconds_to_last_update: Optional[float] = None
    median_seconds_to_last_update: Optional[float] = None
    error: Optional[str] = None
