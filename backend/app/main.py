import os
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from app.api import auth, tenants, cars, services, invoices, inventory, debts, reports, settings, vision, platform, camera_ws, webhook, mobile_camera, users, company
from app.core.config import settings as app_settings
from app.core.database import engine
from app.services.scheduler_service import start_scheduler


@asynccontextmanager
async def lifespan(app: FastAPI):
    scheduler = start_scheduler() if os.getenv("START_SCHEDULER", "true").lower() == "true" else None
    yield
    if scheduler:
        scheduler.shutdown()


app = FastAPI(title="care-car-saas", lifespan=lifespan)


app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=app_settings.CORS_ALLOW_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health", include_in_schema=False)
def health():
    """Public liveness check for uptime monitoring and the company HQ: app and DB up, nothing else."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"ok": True, "db": "up"}
    except Exception:
        return JSONResponse({"ok": False, "db": "down"}, status_code=503)


routers = [auth.router, tenants.router, cars.router, services.router,
           invoices.router, inventory.router, debts.router, reports.router,
           settings.router, vision.router, platform.router, webhook.router, users.router,
           company.router]
if app_settings.CAMERA_ENABLED:
    routers += [mobile_camera.router, camera_ws.router]
for router in routers:
    app.include_router(router)

os.makedirs("/app/uploads/ads", exist_ok=True)
app.mount("/uploads", StaticFiles(directory="/app/uploads"), name="uploads")
