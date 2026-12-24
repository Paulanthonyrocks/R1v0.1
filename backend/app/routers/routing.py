from fastapi import APIRouter, Depends, HTTPException, Body, Query, status
from typing import List, Dict, Optional, Any
from datetime import datetime, timezone
from pydantic import BaseModel, Field  # Added for SuggestionFeedbackRequest
import logging

from app.models.traffic import LocationModel
from app.models.user import User
from app.models.routing import (
    PersonalizedRouteRequest,
    PersonalizedRouteResponse,
    RouteHistoryEntry,
    UserRoutingProfile,
    SupportedAreasResponse,
    MessageResponse,
    RouteHistoryAnalyticsResponse,
    WorkZonesResponse,
)
from app.dependency_injection import get_current_active_user, get_personalized_routing_service, get_route_optimization_service
from app.services.personalized_routing_service import PersonalizedRoutingService
from app.services.route_optimization_service import RouteOptimizationService

router = APIRouter()
logger = logging.getLogger(__name__)


class RouteOptimizationRequest(BaseModel):
    start_location: LocationModel
    end_location: LocationModel
    departure_time: Optional[datetime] = None
    preferences: Optional[Dict[str, Any]] = Field(
        default={
            "include_alternatives": True,
            "avoid_highways": False,
            "minimize_congestion": True,
        }
    )


# Pydantic model for suggestion feedback request body
class SuggestionFeedbackRequest(BaseModel):
    suggestion_id: str
    interaction_status: str  # e.g., "accepted", "rejected", "ignored", "modified"
    feedback_text: Optional[str] = None
    rating: Optional[int] = Field(
        None, ge=1, le=5, description="User rating for the suggestion, 1-5"
    )


@router.post(
    "/personalized",
    response_model=PersonalizedRouteResponse,
    summary="Get Personalized Route",
    description="Get an AI-optimized route based on user preferences and historical patterns",
)
async def get_personalized_route(
    request: PersonalizedRouteRequest = Body(...),
    current_user: User = Depends(get_current_active_user),
    routing_service: PersonalizedRoutingService = Depends(get_personalized_routing_service),
) -> PersonalizedRouteResponse:
    logger.info(
        f"POST /personalized endpoint called by user: {current_user.username}"
    )
    """Get a personalized route based on user preferences"""
    try:
        # Ensure the user_id matches the authenticated user
        if request.user_id != current_user.username:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User ID in request does not match authenticated user",
            )

        # Honest refusal (matches POST /optimize below): PersonalizedRoutingService
        # has no get_personalized_route() implementation because route_optimizer.py
        # runs on a hardcoded 5x5 grid with dummy sensor inputs and no road network.
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="Personalized routing is not available: no road network is wired up.",
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error getting personalized route: {str(e)}",
        )


@router.post(
    "/history",
    status_code=201,
    response_model=MessageResponse,
    summary="Record Route History",
    description="Record a completed route in user's history",
)
async def record_route_history(
    entry: RouteHistoryEntry = Body(...),
    current_user: User = Depends(get_current_active_user),
    routing_service: PersonalizedRoutingService = Depends(get_personalized_routing_service),
) -> Dict[str, str]:
    logger.info(f"POST /history endpoint called by user: {current_user.username}")
    """Record a route in user's history"""
    try:
        # Ensure the user_id matches the authenticated user
        if entry.user_id != current_user.username:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User ID in entry does not match authenticated user",
            )

        await routing_service.record_route_history(entry)
        return {"message": "Route history recorded successfully"}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error recording route history: {str(e)}",
        )


@router.get(
    "/profile",
    response_model=UserRoutingProfile,
    summary="Get User Routing Profile",
    description="Get user's routing preferences and learned patterns",
)
async def get_user_profile(
    current_user: User = Depends(get_current_active_user),
    routing_service: PersonalizedRoutingService = Depends(get_personalized_routing_service),
) -> UserRoutingProfile:
    logger.info(f"GET /profile endpoint called by user: {current_user.username}")
    """Get user's routing profile"""
    try:
        return await routing_service.get_user_profile(current_user.username)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error getting user profile: {str(e)}",
        )


@router.get(
    "/history",
    response_model=List[RouteHistoryEntry],
    summary="Get Route History",
    description="Get user's route history",
)
async def get_route_history(
    limit: int = Query(default=50, ge=1, le=1000),
    current_user: User = Depends(get_current_active_user),
    routing_service: PersonalizedRoutingService = Depends(get_personalized_routing_service),
) -> List[RouteHistoryEntry]:
    logger.info(f"GET /history endpoint called by user: {current_user.username}")
    """Get user's route history"""
    try:
        return await routing_service.get_user_route_history(
            user_id=current_user.username, limit=limit
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error getting route history: {str(e)}",
        )


@router.get(
    "/history/analytics", 
    response_model=RouteHistoryAnalyticsResponse,
    summary="Get route history analytics for the current user",
    description="Returns analytics on the user's route history, such as most common routes, time-of-day patterns, etc.",
)
async def get_route_history_analytics(
    current_user: User = Depends(get_current_active_user),
    routing_service: PersonalizedRoutingService = Depends(get_personalized_routing_service),
    limit: int = Query(20, ge=1, le=100),
) -> Dict[str, Any]:
    logger.info(
        f"GET /routes/history/analytics endpoint called by user: {current_user.email}"
    )
    try:
        analytics = await routing_service.get_route_history_analytics(
            user_id=current_user.username, limit=limit
        )
        return analytics
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to compute route history analytics: {e}",
        )


@router.post(
    "/suggestions/feedback",
    response_model=MessageResponse,
    summary="Record Feedback on Proactive Suggestion",
    description="Allows users to submit feedback (acceptance, rejection, rating, text) on a proactive route suggestion they received.",
    status_code=200,
)
async def record_suggestion_feedback_endpoint(
    feedback_data: SuggestionFeedbackRequest = Body(...),
    current_user: User = Depends(get_current_active_user),
    routing_service: PersonalizedRoutingService = Depends(get_personalized_routing_service),
):
    """
    Records feedback for a given proactive suggestion.
    """
    try:
        success = await routing_service.record_suggestion_feedback(
            suggestion_id=feedback_data.suggestion_id,
            user_id=current_user.username,
            interaction_status=feedback_data.interaction_status,
            feedback_text=feedback_data.feedback_text,
            rating=feedback_data.rating,
        )

        if success:
            return {"message": "Feedback recorded successfully"}
        else:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Suggestion ID not found, user mismatch, or invalid data. Feedback not recorded.",
            )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"An unexpected error occurred while recording feedback: {str(e)}",
        )


@router.post(
    "/optimize",
    response_model=Dict[str, Any],
    summary="Get Optimized Route",
    description="Get an AI-optimized route with traffic predictions and recommendations",
)
async def optimize_route(
    request: RouteOptimizationRequest = Body(...),
    optimization_service: RouteOptimizationService = Depends(
        get_route_optimization_service
    ),
) -> Dict[str, Any]:
    """Get an optimized route with traffic predictions"""
    # Honest refusal: the engine underneath runs on a fake 5x5 grid with
    # dummy sensor inputs (route_optimizer.py) and no road network. Serving
    # that as an "AI-optimized route" would be fabricated directions.
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail="Route optimization is not available: no road network is wired up.",
    )


@router.get(
    "/supported-areas",
    response_model=SupportedAreasResponse,
    summary="Get Supported Areas",
    description="Get areas where route optimization is available",
)
async def get_supported_areas(
) -> Dict[str, Any]:
    """Get areas where route optimization is available"""
    # Honest emptiness: the previous hardcoded "Downtown Area" bounds were not
    # derived from any road network or config. Empty until coverage is real.
    return {
        "supported_areas": [],
        "last_updated": datetime.now(timezone.utc).isoformat(),
    }


@router.get(
    "/work-zones",
    response_model=WorkZonesResponse,
    summary="Active work zones (feature 9)",
    description="Scheduled speed/lane overrides with expiry. Empty when none active.",
)
async def get_work_zones(
    feed_id: Optional[str] = None,
) -> Dict[str, Any]:
    from app.services.workzone_service import WorkZoneService
    from app.config import get_current_config

    svc = WorkZoneService(config=get_current_config().model_dump())
    return {"work_zones": svc.active(feed_id=feed_id)}
