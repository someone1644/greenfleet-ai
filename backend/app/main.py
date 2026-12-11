"""
GreenFleet AI — FastAPI Central Backend
======================================
Main application with CORS, modular routing, health checks, and OpenAPI docs.
Established by Person 1 (Tech Lead / Integrator).
"""

import os
import sys

# Ensure project root is on sys.path
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend.app.api.fleet import router as fleet_router
from backend.app.api.prediction import router as prediction_router
from backend.app.api.optimization import router as optimization_router
from backend.app.api.simulation import router as simulation_router
from backend.app.api.benchmark import router as benchmark_router
from backend.app.api.forecasting import router as forecasting_router
from backend.app.api.scoring import router as scoring_router
from backend.app.api.telemetry import router as telemetry_router
from backend.app.api.carbon_ledger import router as carbon_ledger_router

app = FastAPI(
    title="GreenFleet AI",
    description="Intelligent Fleet Decarbonization & Route Optimization Platform",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
)

# CORS configuration for Frontend dev servers
# Browsers reject "*" together with credentials, and "*" lets any website
# call the API from a visitor's browser. Allow the local dev servers by
# default; set GREENFLEET_CORS_ORIGINS (comma-separated) for other hosts.
_cors_origins = [
    o.strip()
    for o in os.environ.get(
        "GREENFLEET_CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173,http://localhost:4173",
    ).split(",")
    if o.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type"],
)

# Register modular API routers
app.include_router(fleet_router, prefix="/api")
app.include_router(prediction_router, prefix="/api")
app.include_router(optimization_router, prefix="/api")
app.include_router(simulation_router, prefix="/api")
app.include_router(benchmark_router, prefix="/api")
app.include_router(forecasting_router, prefix="/api")
app.include_router(scoring_router, prefix="/api")
app.include_router(telemetry_router, prefix="/api")
app.include_router(carbon_ledger_router, prefix="/api")


@app.get("/")
def root():
    return {
        "name": "GreenFleet AI",
        "tagline": "Intelligent Fleet Decarbonization & Route Optimization",
        "status": "running",
        "version": "1.0.0",
        "docs": "/docs",
        "contracts": {
            "Vehicle": "/api/fleet/vehicles",
            "Route": "/api/fleet/routes",
            "Prediction": "/api/predict/batch",
            "Assignment": "/api/optimize/assign",
            "Simulation": "/api/simulate/run",
        }
    }


@app.get("/health")
def health():
    return {"status": "healthy", "service": "greenfleet-ai"}


@app.get("/api/carbon-budget", summary="Get active Carbon Budget Governor telemetry")
def get_carbon_budget_direct():
    from simulation.engine import simulation_engine
    return simulation_engine.carbon_governor.get_state()


@app.get("/api/assignments/{vehicle_id}/explanation", summary="Get deterministic assignment explanation")
def get_assignment_explanation_direct(vehicle_id: str):
    from fastapi import HTTPException
    from simulation.engine import simulation_engine
    try:
        return simulation_engine.get_assignment_explanation(vehicle_id)
    except ValueError as ex:
        # Unknown or unassigned vehicle is a 404, not a 500.
        raise HTTPException(status_code=404, detail=str(ex))




if __name__ == "__main__":
    import uvicorn
    uvicorn.run("backend.app.main:app", host="0.0.0.0", port=8000, reload=True)
