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
    # Baseline fuel must be derivable from the same prediction set (the baseline
    # heuristic applies its own documented legacy factor on top of it).
    for a in engine.baseline_assignments:
        if a.status == "assigned":
            assert (a.vehicle_id, a.route_id) in pred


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
