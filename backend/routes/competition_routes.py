# backend/routes/competition_routes.py

from fastapi import APIRouter, Depends, HTTPException, Body
from core.database import get_db
from datetime import datetime, timedelta
import logging
import math
from typing import Optional, Dict, Any

# Optional websocket notification
try:
    from ws.manager import manager as ws_manager
except Exception:
    ws_manager = None

router = APIRouter()
logger = logging.getLogger("smart_parking_competition")


# ============================================================
# HEALTH CHECK
# ============================================================
@router.get("/competition/status", tags=["competition"])
async def get_competition_status(db=Depends(get_db)):
    try:
        return {
            "status": "ok",
            "timestamp": datetime.now(),
            "metrics": {
                "reservations": await db.reservations.count_documents({}),
                "users": await db.users.count_documents({}),
                "parking_lots": await db.parking_lots.count_documents({})
            }
        }
    except Exception as e:
        logger.error(f"Competition status error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================
# SIMPLE TEST ENDPOINT
# ============================================================
@router.get("/competition/algorithm", tags=["competition"])
async def competition_algorithm():
    return {
        "status": "ok",
        "message": "Competition algorithm active",
        "timestamp": datetime.utcnow()
    }


# ============================================================
# TWO-CHANCE COMPETITION PROTOCOL
# ============================================================
@router.post("/competition-aware", tags=["competition"])
async def competition_aware(
    payload: Optional[Dict[str, Any]] = Body(None),
    db=Depends(get_db)
):
    """
    Implements the full Two-Chance Protocol:
    - Finds simultaneous PENDING reservations
    - Computes Ru for first-chance allocation
    - Winner becomes ACTIVE
    - Others compute Ai and get REASSIGNED or FAILED
    """

    try:
        # ------------------------------------------------------------
        # READ INPUTS
        # ------------------------------------------------------------
        lot_id = payload.get("lot_id") if payload else None
        window_seconds = payload.get("window_seconds", 120)
        lambda_weight = float(payload.get("lambda", 0.6))

        now = datetime.utcnow()
        window_cutoff = now - timedelta(seconds=window_seconds)

        # ------------------------------------------------------------
        # AUTO-DETECT LOT WITH SIMULTANEOUS PENDING RESERVATIONS
        # ------------------------------------------------------------
        async def _find_candidate_lot():
            pipeline = [
                {"$match": {
                    "status": "PENDING",
                    "arrival_time": {"$gte": window_cutoff}
                }},
                {"$group": {"_id": "$lot_id", "count": {"$sum": 1}}},
                {"$match": {"count": {"$gte": 2}}},
                {"$limit": 1}
            ]
            cursor = db.reservations.aggregate(pipeline)
            doc = None
            async for d in cursor:
                doc = d
                break
            return doc["_id"] if doc else None

        if not lot_id:
            lot_id = await _find_candidate_lot()
            if not lot_id:
                return {
                    "status": "no_competition",
                    "message": "No simultaneous pending reservations found within window."
                }

        # ------------------------------------------------------------
        # LOAD LOT INFORMATION
        # ------------------------------------------------------------
        lot = await db.parking_lots.find_one({"lot_id": lot_id})
        if not lot:
            raise HTTPException(status_code=404, detail="Lot not found")

        total_slots = float(lot.get("total_slots", 1))
        occupied_slots = float(lot.get("occupied_slots", 0))
        Lu = occupied_slots / total_slots if total_slots else 0.0
        theta = Lu

        # ------------------------------------------------------------
        # FETCH PENDING RESERVATIONS
        # ------------------------------------------------------------
        cursor = db.reservations.find({
            "lot_id": lot_id,
            "status": "PENDING",
            "arrival_time": {"$gte": window_cutoff}
        }).sort("arrival_time", 1)

        pending = []
        async for r in cursor:
            pending.append(r)

        if len(pending) < 2:
            return {
                "status": "no_competition",
                "message": "Less than two pending reservations in window."
            }

        # ------------------------------------------------------------
        # COMPUTE Uu (arrival-based priority)
        # ------------------------------------------------------------
        times = []
        for r in pending:
            at = r.get("arrival_time")
            if isinstance(at, str):
                at = datetime.fromisoformat(at)
            times.append(at.timestamp())

        max_t = max(times)
        min_t = min(times)
        rng = max_t - min_t if max_t != min_t else 1.0

        scored = []
        for i, r in enumerate(pending):
            u_raw = (max_t - times[i]) / rng   # 0..1 (earliest => biggest)
            Uu = u_raw * 10.0

            scored.append({
                "reservation": r,
                "reservation_id": r["reservation_id"],
                "user_id": r.get("user_id"),
                "Uu": Uu
            })

        # ------------------------------------------------------------
        # COMPUTE Ru AND PICK WINNER
        # ------------------------------------------------------------
        Ru_calc = lambda Uu: 8 * Uu + 5 * (1 - Lu)

        for item in scored:
            item["Ru"] = Ru_calc(item["Uu"])

        sorted_users = sorted(scored, key=lambda x: x["Ru"], reverse=True)
        winner = sorted_users[0]
        losers = sorted_users[1:]

        # ------------------------------------------------------------
        # UPDATE WINNER: becomes ACTIVE
        # ------------------------------------------------------------
        await db.reservations.update_one(
            {"reservation_id": winner["reservation_id"]},
            {"$set": {"status": "ACTIVE", "accepted_at": datetime.utcnow()}}
        )

        # update lot counters
        await db.parking_lots.update_one(
            {"lot_id": lot_id},
            {"$inc": {"reserved_slots": 1}}
        )

        # ------------------------------------------------------------
        # LOSERS — compute Ai and reassign
        # ------------------------------------------------------------
        Pi = float(lot.get("predicted_congestion", 0.3))
        reassigned = []
        failed = []

        # Load alternate lots
        alts = []
        async for a in db.parking_lots.find({"lot_id": {"$ne": lot_id}}):
            alts.append(a)

        def util(l):
            tot = l.get("total_slots", 1)
            occ = l.get("occupied_slots", 0) + l.get("reserved_slots", 0)
            return occ / float(tot)

        for loser in losers:
            Ai = lambda_weight * (1 - theta) + (1 - Pi)

            best_alt = None
            if alts:
                best_alt = sorted(alts, key=util)[0]

            if best_alt:
                await db.reservations.update_one(
                    {"reservation_id": loser["reservation_id"]},
                    {"$set": {
                        "status": "REASSIGNED",
                        "Ai": Ai,
                        "assigned_lot": best_alt["lot_id"],
                        "reassigned_at": datetime.utcnow()
                    }}
                )
                reassigned.append({
                    "user_id": loser["user_id"],
                    "reservation_id": loser["reservation_id"],
                    "Ai": Ai,
                    "assigned_lot": best_alt["lot_id"]
                })
            else:
                await db.reservations.update_one(
                    {"reservation_id": loser["reservation_id"]},
                    {"$set": {
                        "status": "FAILED",
                        "Ai": Ai,
                        "failed_at": datetime.utcnow()
                    }}
                )
                failed.append({
                    "user_id": loser["user_id"],
                    "reservation_id": loser["reservation_id"],
                    "Ai": Ai
                })

        # ------------------------------------------------------------
        # RESPONSE PAYLOAD
        # ------------------------------------------------------------
        result = {
            "status": "completed",
            "lot_id": lot_id,
            "winner": {
                "user_id": winner["user_id"],
                "reservation_id": winner["reservation_id"],
                "Ru": winner["Ru"]
            },
            "reassigned": reassigned,
            "failed": failed,
            "timestamp": datetime.utcnow().isoformat()
        }

        # Websocket broadcast
        try:
            if ws_manager:
                await ws_manager.broadcast_json({
                    "type": "competition_result",
                    "payload": result
                })
        except Exception as e:
            logger.debug(f"WS error: {e}")

        return result

    except Exception as e:
        logger.exception("Competition algorithm failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
