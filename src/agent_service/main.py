from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from agent_service.api.routes.alerts import router as alerts_router
from agent_service.api.routes.detector import router as detector_router
from agent_service.api.routes.health import router as health_router
from agent_service.api.routes.investigate import router as investigate_router
from agent_service.api.routes.investigations import router as investigations_router
from agent_service.config import settings
from agent_service.services import detector
from agent_service.telemetry import setup_telemetry


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # The polling detector's thread always runs; it only polls while the
    # detector mode enables it (services/detection_mode.py).
    detector.loop.start()
    yield
    detector.loop.stop()


app = FastAPI(title=settings.service_name, lifespan=lifespan)

setup_telemetry(app)

# No CORSMiddleware yet, unlike every other service — there's no frontend
# consumer of this API yet (no chat panel built). Add it, matching the
# established wildcard-for-local-dev pattern, the moment one exists.

app.include_router(health_router)
app.include_router(investigate_router)
app.include_router(alerts_router)
app.include_router(detector_router)
app.include_router(investigations_router)
