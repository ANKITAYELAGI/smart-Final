# backend/routes/reservation_routes.py

from fastapi import APIRouter, HTTPException, Body
from pydantic import BaseModel
from services import crpark_service
from core import database
from ws.manager import manager as ws_manager
from datetime import datetime
import json
import logging
import inspect
from services import cost_service  # used for fallback lot selection

logger = logging.getLogger("smart_parking")
router = APIRouter()

crpark_manager = crpark_service.CRParkManagerSimple()


class ReservationRequest(BaseModel):
    lot_id: str
    first_request: bool = True
    user_id: str | None = None


def _extract_field(data: dict, *variants, default=None):
    if not isinstance(data, dict):
        return default
    for v in variants:
        if v in data:
            return data[v]
    for k, val in data.items():
        for v in variants:
            if k.lower() == v.lower():
                return val
    return default


def calculate_fair_score(availability, utilization, user_wait_factor, predicted_success, competitive_slots):
    competition_level = competitive_slots if competitive_slots > 0 else 1

    fair_score = (
        0.4 * availability +
        0.2 * (1 - utilization) +
        0.15 * user_wait_factor +
        0.15 * predicted_success +
        0.1 * (1 / competition_level)
    )
    return fair_score


async def _select_fallback_lot(req_body: dict):
    db = database.db
    if not db:
        return None

    lots_cursor = db.parking_lots.find({})
    lots = []
    async for lot in lots_cursor:
        lot["_id"] = str(lot["_id"])

        loc = lot.get("location", {})
        if isinstance(loc, dict):
            if "coordinates" in loc and isinstance(loc["coordinates"], list):
                lat = loc["coordinates"][1]
                lng = loc["coordinates"][0]
            else:
                lat = loc.get("lat")
                lng = loc.get("lng")
        else:
            lat = lng = None

        lot["location"] = {
            "lat": lat if lat is not None else 12.9716,
            "lng": lng if lng is not None else 77.5946,
        }
        lot["occupied_slots"] = lot.get("occupied_slots", 1)
        lot["reserved_slots"] = lot.get("reserved_slots", 0)
        lot["total_slots"] = lot.get("total_slots", 10)
        lot["hourly_rate"] = lot.get("hourly_rate", 40.0)
        lot["pa_i"] = lot.get("pa_i", 0.7)
        lot["competitive_slots"] = lot.get("competitive_slots", max(0, lot.get("total_slots", 10) - (lot.get("occupied_slots", 0) + lot.get("reserved_slots", 0))))

        lots.append(lot)

    costs = {}
    for lot in lots:
        try:
            class _TmpReq:
                def __init__(self, body):
                    self.current_location = (
                        body.get("current_location")
                        or body.get("currentLocation")
                        or {"lat": 12.9716, "lng": 77.5946}
                    )
                    self.destination = (
                        body.get("destination")
                        or body.get("dest")
                        or {"lat": 12.9716, "lng": 77.5946}
                    )

            tmp = _TmpReq(req_body or {})
            costs[lot["lot_id"]] = cost_service.calculate_parking_cost(tmp, lot)

        except Exception as e:
            logger.debug("Fallback cost calc failed for %s: %s", lot.get("lot_id"), e)
            continue

    if not costs:
        return None

    optimal = min(costs.keys(), key=lambda x: costs[x]["total_cost"])
    return optimal


@router.post("/reserve", tags=["reservation"])
@router.post("/api/reserve", tags=["reservation"])
async def reserve_spot(body: dict = Body(...)):
    """
    Reservation endpoint with two-chance fairness:
      - first_request=True => normal CRPark path (crpark_manager.process_reservation)
      - first_request=False => apply fair_score to decide acceptance for second-chance
    After decision: create reservation_id, broadcast payload, persist to DB, update parking_lots reserved_list, return response.
    """
    lot_id = _extract_field(body, "lot_id", "lotId", "lot")
    first_request = _extract_field(body, "first_request", "firstRequest", default=True)
    user_id = _extract_field(body, "user_id", "userId", "user")

    if isinstance(first_request, str):
        fr = first_request.lower()
        first_request = fr in ("true", "1", "yes", "y")

    # If lot_id missing → fallback selection
    if not lot_id:
        lot_id = await _select_fallback_lot(body)
        if not lot_id:
            raise HTTPException(status_code=400, detail="Missing lot_id and no fallback available")

    # Prepare default values
    db = database.db
    lot_data = None

    # Fetch lot details for fairness calculation (if available)
    try:
        if db:
            lot_data = await db.parking_lots.find_one({"lot_id": lot_id})
    except Exception as e:
        logger.debug("Failed to read lot data for fairness: %s", e)
        lot_data = None

    if lot_data:
        occupied = lot_data.get("occupied_slots", 0)
        reserved = lot_data.get("reserved_slots", 0)
        total = lot_data.get("total_slots", 10) or 10
        competitive = lot_data.get("competitive_slots", max(0, total - (occupied + reserved)))
        utilization = (occupied + reserved) / total if total > 0 else 0.5
        availability = 1 - utilization
        predicted_success = lot_data.get("pa_i", 0.7)
    else:
        utilization = 0.5
        availability = 0.5
        competitive = 5
        predicted_success = 0.6

    # user_wait_factor: retry (second request) gets higher weight
    user_wait_factor = 0.7 if not first_request else 0.3

    # Determine reservation result
    result = None
    try:
        if not first_request:
            # Second-chance request -> apply fairness scoring
            fair_score = calculate_fair_score(
                availability=availability,
                utilization=utilization,
                user_wait_factor=user_wait_factor,
                predicted_success=predicted_success,
                competitive_slots=competitive
            )
            logger.debug("Fair score for lot %s: %s (threshold 0.55)", lot_id, fair_score)

            # Threshold may be tuned. Keep 0.55 as initial threshold.
            if fair_score >= 0.55:
                result = {"accepted": True, "Pa": predicted_success, "slot_type": "R", "Tdl": 5}
            else:
                result = {"accepted": False, "Pa": predicted_success, "slot_type": "R", "Tdl": 5}
        else:
            # First request -> use CRPark engine
            result = crpark_manager.process_reservation(lot_id, first_request)
    except Exception as e:
        logger.exception("Reservation decision failed: %s", e)
        raise HTTPException(status_code=500, detail="Reservation decision failed")

    # Create reservation id and payload BEFORE broadcasting & DB write
    reservation_id = f"resv-{int(datetime.utcnow().timestamp() * 1000)}"

    payload = {
        "type": "reservation_update",
        "reservation_id": reservation_id,
        "lot_id": lot_id,
        "accepted": bool(result.get("accepted")),
        "Pa": result.get("Pa"),
        "slot_type": result.get("slot_type"),
        "Tdl": result.get("Tdl"),
        "timestamp": datetime.utcnow().isoformat()
    }

    # WebSocket broadcast (best-effort)
    try:
        await ws_manager.broadcast(json.dumps(payload))
    except Exception as e:
        logger.warning("Websocket broadcast failed: %s", e)

    # Persist reservation decision to DB
    try:
        db = database.db
        # Determine slot assignment (CRPark might have provided slot_id in result)
        slot_number = result.get("slot_id") or body.get("slot_id") or None

        # if no slot given, pick a simple fallback: next reserved slot index (1-based)
        if slot_number is None and db:
            lot_doc = await db["parking_lots"].find_one({"lot_id": lot_id})
            # choose next free index: reserved_slots + 1 (simple heuristic)
            slot_number = (lot_doc.get("reserved_slots", 0) + 1) if lot_doc else 1

        reservation_doc = {
    "reservation_id": reservation_id,
    "lot_id": lot_id,
    "user_id": user_id,
    "slot_id": slot_number,
    "result": {**(result or {}), "slot_id": slot_number},
    "body": body,

    # 🔥 Competition needs all new reservations as PENDING
    "status": "ACTIVE" if result.get("accepted") else "PENDING",
     

      # Parking lifecycle (new for entry/exit)
    "parking_status": "RESERVED",        # RESERVED -> PARKED -> COMPLETED
    "entry_time": None,
    "exit_time": None,
    "final_amount": None,


    # 🔥 Critical for detecting simultaneous bookings
    "arrival_time": datetime.utcnow(),

    "created_at": datetime.utcnow()
}


        await db["reservations"].insert_one(reservation_doc)
        logger.info(f"Inserted reservation {reservation_id} into DB")

        # ---- Update parking lot reserved_list ----
        # Add to reserved_list only if accepted
        if result.get("accepted"):
            try:
                await db["parking_lots"].update_one(
                    {"lot_id": lot_id},
                    {
                        "$addToSet": {"reserved_list": slot_number},
                        "$inc": {"reserved_slots": 1}
                    }
                )
                logger.info(f"Updated reserved_list for {lot_id}, added slot: {slot_number}")
            except Exception as e:
                logger.error(f"Failed to update reserved_list for {lot_id}: {e}")

    except Exception as e:
        logger.error(f"DB insert / lot update failed for reservation {reservation_id}: {e}")

    # Return unified response
    return {
        "success": True,
        "message": "Reservation processed",
        "status": "accepted" if result.get("accepted") else "pending",
        "slot_type": result.get("slot_type"),
        "success_probability": result.get("Pa"),
        "estimated_waiting_time": 5 if result.get("slot_type") == "C" else 0,
        "second_request_deadline": result.get("Tdl"),
        "reservation_id": reservation_id,
        "slot_id": slot_number
    }


@router.get("/api/lots", tags=["reservation"])
async def get_crpark_lots():
    return {"lots": crpark_manager.lots} 