"""
Regression tests for issues found in the codebase audit:
  - updating fuel pricing after an optimisation run must not deadlock
  - the baseline and optimised plans are scored on the same predictions
  - /simulate/run reports the measured difference, never an inflated baseline
"""

import threading

import pytest
from fastapi.testclient import TestClient

from backend.app.main import app
from simulation.engine import SimulationEngine


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


def test_update_fuel_pricing_after_optimization_does_not_deadlock():
    engine = SimulationEngine()
    engine.run_optimization()
    assert engine.benchmark is not None

    worker = threading.Thread(
        target=lambda: engine.update_fuel_pricing(engine.fuel_pricing.model_copy()),
        daemon=True,
    )
    worker.start()
    worker.join(timeout=30)
    assert not worker.is_alive(), "update_fuel_pricing deadlocked on the engine lock"
    assert engine.benchmark is not None  # recomputed, not left empty


def test_baseline_and_optimised_use_the_same_predictions():
    engine = SimulationEngine()
    engine.run_optimization()
    pred = {(p.vehicle_id, p.route_id): p.predicted_fuel_l for p in engine.predictions}
    for a in engine.greenflow_assignments:
        assert a.predicted_fuel_l == pytest.approx(pred[(a.vehicle_id, a.route_id)], abs=0.05)
    for a in engine.baseline_assignments:
        if a.status == "assigned":
            assert a.predicted_fuel_l == pytest.approx(pred[(a.vehicle_id, a.route_id)], abs=0.05)


def test_benchmark_savings_match_kpis():
    engine = SimulationEngine()
    state = engine.run_optimization()
    bm = state.benchmark
    assert bm.fuel_saved_l == pytest.approx(bm.baseline.total_fuel_l - bm.greenflow.total_fuel_l, abs=0.11)
    assert bm.co2_reduced_kg == pytest.approx(
        bm.baseline.estimated_co2_kg - bm.greenflow.estimated_co2_kg, abs=0.11
    )


def test_explicit_co2_weight_is_respected():
    from backend.app.models.assignment import OptimizationConfigModel

    engine = SimulationEngine()
    cfg = engine._resolve_opt_config(OptimizationConfigModel(co2_weight=1.0))
    assert cfg.co2_weight == 1.0
    default_cfg = engine._resolve_opt_config(None)
    assert default_cfg.co2_weight == engine.carbon_governor.get_state().dynamic_co2_penalty


def test_economics_update_endpoint_returns(client):
    client.post("/api/simulate/reset")
    client.post("/api/simulate/optimize")
    result = {}

    def call():
        result["status"] = client.post("/api/simulate/economics", json={"fuel_pricing": {}}).status_code

    worker = threading.Thread(target=call, daemon=True)
    worker.start()
    worker.join(timeout=60)
    assert not worker.is_alive(), "POST /api/simulate/economics hung"
    assert result["status"] == 200


def test_simulate_run_reports_measured_difference(client):
    body = client.post("/api/simulate/run", json={}).json()
    base, opt, deltas = body["baseline"], body["optimized"], body["deltas"]
    assert deltas["fuel_saved_l"] == pytest.approx(base["total_fuel_l"] - opt["total_fuel_l"], abs=0.02)
    assert deltas["co2_saved_kg"] == pytest.approx(base["total_co2_kg"] - opt["total_co2_kg"], abs=0.02)
    assert deltas["fuel_cost_saved_inr"] == pytest.approx(
        base["total_fuel_cost_inr"] - opt["total_fuel_cost_inr"], abs=0.02
    )
    assert "total_cost_usd" not in base


def test_operating_cost_follows_configured_fuel_prices():
    from backend.app.core.config import settings

    engine = SimulationEngine()
    engine.run_optimization()
    a = next(x for x in engine.greenflow_assignments if x.status == "assigned")
    veh = next(v for v in engine.vehicles if v.vehicle_id == a.vehicle_id)
    route = next(r for r in engine.routes if r.route_id == a.route_id)
    km = settings.VEHICLE_TYPE_BASE_COST_PER_KM.get(veh.vehicle_type, settings.VEHICLE_TYPE_BASE_COST_PER_KM["Default"])

    pricing = engine.fuel_pricing.model_copy(update={
        "diesel_price_per_l": 200.0, "petrol_price_per_l": 200.0,
        "cng_price_per_kg": 200.0, "default_price_per_l": 200.0,
    })
    engine.update_fuel_pricing(pricing)
    repriced = next(x for x in engine.greenflow_assignments if x.route_id == a.route_id and x.status == "assigned")
    assert repriced.operating_cost == pytest.approx(a.predicted_fuel_l * 200.0 + route.distance_km * km, abs=0.02)


def test_hybrid_uses_petrol_emission_factor():
    from backend.app.core.config import settings
    assert settings.EMISSION_FACTORS_KG_CO2_PER_LITRE["Hybrid"] == settings.EMISSION_FACTORS_KG_CO2_PER_LITRE["Petrol"]


def test_explanation_uses_last_risk_lambda():
    from backend.app.models.assignment import OptimizationConfigModel

    engine = SimulationEngine()
    engine.run_optimization(config=OptimizationConfigModel(risk_aversion_lambda=1.2))
    vid = next(a.vehicle_id for a in engine.greenflow_assignments if a.status == "assigned")
    exp = engine.get_assignment_explanation(vid)
    assert exp.risk_context.risk_aversion_lambda == pytest.approx(1.2)


def test_api_hygiene(client):
    paths = set(client.get("/openapi.json").json()["paths"])
    assert not any(p.startswith("/api/simulation/") for p in paths), "simulation router mounted twice"
    assert client.get("/api/assignments/NOPE/explanation").status_code == 404
    pre = client.options(
        "/api/simulate/state",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    )
    assert pre.headers.get("access-control-allow-origin") != "https://evil.example"
    ok = client.get("/api/simulate/state", headers={"Origin": "http://localhost:5173"})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:5173"
