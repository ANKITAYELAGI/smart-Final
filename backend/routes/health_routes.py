# backend/routes/health_routes.py

from fastapi import APIRouter

router = APIRouter()   # ✅ REQUIRED

@router.get("/health", tags=["system"])
async def health_check():
    return {"status": "ok", "message": "Smart Parking Backend Running"}
