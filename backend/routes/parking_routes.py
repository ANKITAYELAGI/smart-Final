# backend/routes/parking_routes.py

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Dict, Optional
from core import database
from services import cost_service
import logging
from datetime import datetime

from fastapi import Body, Depends
from core.database import get_db
import math
logger = logging.getLogger("smart_parking")

router = APIRouter()

# ============================================================
# ENTER PARKING (SIMULATION)
# ============================================================
@router.post("/parking/entry", tags=["parking"])
async def enter_parking(reservation_id: str = Body(...), db=Depends(get_db)):
    reservation = await db.reservations.find_one({"reservation_id": reservation_id})
    if not reservation:
        raise HTTPException(status_code=404, detail="Reservation not found")

    if reservation.get("parking_status") != "RESERVED":
        raise HTTPException(status_code=400, detail="Cannot enter parking in current state")

    entry_time = datetime.utcnow()

    await db.reservations.update_one(
        {"reservation_id": reservation_id},
        {"$set": {
            "parking_status": "PARKED",
            "entry_time": entry_time
        }}
    )

    # Move slot from reserved -> occupied (if you track lists)
    try:
        await db.parking_lots.update_one(
            {"lot_id": reservation["lot_id"]},
            {
                "$pull": {"reserved_list": reservation["slot_id"]},
                "$push": {"occupied_list": reservation["slot_id"]},
                "$inc": {"reserved_slots": -1, "occupied_slots": 1}
            }
        )
    except Exception as e:
        logger.warning("Slot state update skipped: %s", e)

    return {
        "message": "Entered parking",
        "reservation_id": reservation_id,
        "entry_time": entry_time
    }

    # ============================================================
# EXIT PARKING (SIMULATION)
# ============================================================
@router.post("/parking/exit", tags=["parking"])
async def exit_parking(reservation_id: str = Body(...), db=Depends(get_db)):
    reservation = await db.reservations.find_one({"reservation_id": reservation_id})
    if not reservation:
        raise HTTPException(status_code=404, detail="Reservation not found")

    if reservation.get("parking_status") != "PARKED":
        raise HTTPException(status_code=400, detail="Not currently parked")

    entry_time = reservation.get("entry_time")
    if not entry_time:
        raise HTTPException(status_code=400, detail="Missing entry_time")

    exit_time = datetime.utcnow()

    duration_minutes = int((exit_time - entry_time).total_seconds() / 60)

    # Simple billing rule (you can tweak)
    rate_per_hour = 40
    amount = max(10, math.ceil((duration_minutes / 60) * rate_per_hour))

    await db.reservations.update_one(
        {"reservation_id": reservation_id},
        {"$set": {
            "parking_status": "COMPLETED",
            "status": "COMPLETED",
            "exit_time": exit_time,
            "final_amount": amount
        }}
    )

    # Free slot in parking_lots
    try:
        await db.parking_lots.update_one(
            {"lot_id": reservation["lot_id"]},
            {
                "$pull": {"occupied_list": reservation["slot_id"]},
                "$inc": {"occupied_slots": -1}
            }
        )
    except Exception as e:
        logger.warning("Free slot update skipped: %s", e)

    return {
        "message": "Exited parking",
        "reservation_id": reservation_id,
        "duration_minutes": duration_minutes,
        "final_amount": amount
    }
# ============================================================
# UPDATED ParkingRequest (NO LINES REMOVED)
# Added: parking_lot_id, first_request
# ============================================================
class ParkingRequest(BaseModel):
    user_id: str
    current_location: Dict[str, float]
    destination: Dict[str, float]
    arrival_time: Optional[datetime] = None
    duration: int = 60

    # ✅ Added fields required by integration_test.py
    parking_lot_id: Optional[str] = None
    first_request: Optional[bool] = True


# ============================================================
# GET PARKING LOTS
# ============================================================
@router.get("/parking-lots", tags=["parking"])
async def get_parking_lots():
    db = database.db
    if db is None:
        raise HTTPException(status_code=500, detail="Database not connected")

    lots_cursor = db.parking_lots.find({})
    lots = []

    async for lot in lots_cursor:
        lot["_id"] = str(lot["_id"])

        # Normalize location
        loc = lot.get("location", {})
        if isinstance(loc, dict):
            if "coordinates" in loc and isinstance(loc["coordinates"], list):
                lng, lat = loc["coordinates"][0], loc["coordinates"][1]
            else:
                lat = loc.get("lat")
                lng = loc.get("lng")
        else:
            lat = lng = None

        lot["location"] = {
            "lat": lat if lat is not None else 12.9716,
            "lng": lng if lng is not None else 77.5946,
        }

        # REQUIRED FIELDS (frontend needs these)
        lot["total_slots"] = lot.get("total_slots", 0)
        lot["reserved_slots"] = lot.get("reserved_slots", 0)
        lot["occupied_slots"] = lot.get("occupied_slots", 0)

        lot["reserved_list"] = lot.get("reserved_list", [])
        lot["occupied_list"] = lot.get("occupied_list", [])

        # ALWAYS ensure competitive_slots is correct
        lot["competitive_slots"] = lot.get(
            "competitive_slots",
            max(
                lot["total_slots"]
                - lot["reserved_slots"]
                - lot["occupied_slots"],
                0
            )
        )

        lots.append(lot)

    return {"count": len(lots), "currency": "INR", "lots": lots}



# ============================================================
# COST PREDICTION (FULLY UPDATED)
# ============================================================
@router.post("/predict-cost", tags=["parking"])
async def predict_parking_cost(req: ParkingRequest):

    # ======================================================
    # ✅ Normalizing arrival_time (REQUIRED)
    # ======================================================
    if req.arrival_time is None:
        req.arrival_time = datetime.now()

    db = database.db
    if db is None:
        raise HTTPException(status_code=500, detail="Database not connected")

    lots_cursor = db.parking_lots.find({})
    lots_data = []

    async for lot in lots_cursor:
        lot["_id"] = str(lot["_id"])

        # Normalize location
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

        # Safe defaults for cost calc
        lot["location"] = {
            "lat": lat if lat is not None else 12.9716,
            "lng": lng if lng is not None else 77.5946,
        }

        lot["occupied_slots"] = lot.get("occupied_slots", 1)
        lot["reserved_slots"] = lot.get("reserved_slots", 0)
        lot["total_slots"] = lot.get("total_slots", 10)
        lot["hourly_rate"] = lot.get("hourly_rate", 40.0)
        lot["pa_i"] = lot.get("pa_i", 0.7)

        lots_data.append(lot)

    if not lots_data:
        raise HTTPException(status_code=400, detail="No parking lots available")

    costs = {}
    for lot in lots_data:
        try:
            # KEY FIX: pass req (model), not req.dict()
            costs[lot["lot_id"]] = cost_service.calculate_parking_cost(req, lot)
        except Exception as e:
            logger.exception("Cost calc failed for lot %s: %s", lot.get("lot_id"), e)

    if not costs:
        raise HTTPException(status_code=400, detail="No valid parking lots found")

    optimal_lot = min(costs.keys(), key=lambda x: costs[x]["total_cost"])
    lot_name = next(
        (l["name"] for l in lots_data if l["lot_id"] == optimal_lot), "Unknown"
    )

    return {
        "optimal_lot": optimal_lot,
        "currency": "INR",
        "costs": costs,
        "recommendation": {
            "lot_id": optimal_lot,
            "lot_name": lot_name,
            "estimated_cost": costs[optimal_lot]["total_cost"]
        }
    }
