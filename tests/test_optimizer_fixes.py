"""
Regression tests for the optimizer issues found in the audit:
  - the MILP model was infeasible (and its status unchecked) whenever routes
    outnumbered usable vehicles or a carbon cap could not cover every route
  - the bundled CBC solver was never used
  - the Hungarian fallback ignored the hard carbon cap
  - simulated annealing stopped after ~2,760 steps regardless of max_iterations
  - seeding the optimizer reseeded Python's global random module
  - is_valid ignored capacity violations
  - the integration layer always reported feasible=True and hid unassigned routes
"""

import random

import numpy as np
import pytest

from backend.app.core.optimizer import optimize_routes_detailed
from backend.app.core.quantum_optimizer import (
    PULP_AVAILABLE,
    AssignmentResult,
    OptimizationConfig,
    Prediction,
    QuantumInspiredOptimizer,
    Route,
    Vehicle,
)


def _fleet(n_vehicles, n_routes, fuel=5.0, co2=13.0, payload=1000.0):
    vehicles = [Vehicle(f"V{i}", "Van", "Diesel", 1, 50.0, payload) for i in range(n_vehicles)]
    routes = [Route(f"R{j}", "a", "b", 10.0, 100.0) for j in range(n_routes)]
    preds = [
        Prediction(v.vehicle_id, r.route_id, fuel + i * 0.5, co2 + i)
        for i, v in enumerate(vehicles)
        for r in routes
    ]
    return vehicles, routes, preds


@pytest.mark.skipif(not PULP_AVAILABLE, reason="PuLP not installed")
def test_milp_runs_and_covers_as_many_routes_as_possible():
    vehicles, routes, preds = _fleet(2, 3)
    opt = QuantumInspiredOptimizer(vehicles, routes, preds)
    res = opt._solve_milp()
    assert res.method == "classical_milp", "bundled CBC should be used, not the Hungarian fallback"
    assert res.assignment_matrix.sum() == 2  # both vehicles used, one route left over
    checks = opt.verify_solution(res)
    assert checks["is_valid"]
    assert len(checks["details"]["unassigned_routes"]) == 1


@pytest.mark.skipif(not PULP_AVAILABLE, reason="PuLP not installed")
def test_milp_respects_carbon_cap_by_dropping_routes():
    vehicles, routes, preds = _fleet(3, 3)  # co2 per route: 13, 14, 15
    cfg = OptimizationConfig(carbon_budget_kg=28.0, enforce_carbon_hard_cap=True)
    opt = QuantumInspiredOptimizer(vehicles, routes, preds, cfg)
    res = opt._solve_milp()
    assert res.method == "classical_milp"
    checks = opt.verify_solution(res)
    assert checks["within_carbon_budget"]
    assert checks["details"]["total_co2_kg"] <= 28.0
    assert res.assignment_matrix.sum() == 2


def test_hungarian_respects_carbon_cap():
    vehicles, routes, preds = _fleet(3, 3)
    cfg = OptimizationConfig(carbon_budget_kg=28.0, enforce_carbon_hard_cap=True)
    opt = QuantumInspiredOptimizer(vehicles, routes, preds, cfg)
    res = opt._solve_hungarian()
    checks = opt.verify_solution(res)
    assert checks["within_carbon_budget"]
    assert res.assignment_matrix.sum() >= 1


def test_simulated_annealing_uses_full_iteration_budget():
    vehicles, routes, preds = _fleet(4, 3)
    cfg = OptimizationConfig(max_iterations=8000, seed=7)
    res = QuantumInspiredOptimizer(vehicles, routes, preds, cfg).solve_simulated_annealing()
    assert res.iterations == 8000


def test_seed_does_not_touch_global_random_state():
    random.seed(123)
    expected = random.random()
    random.seed(123)
    vehicles, routes, preds = _fleet(3, 3)
    QuantumInspiredOptimizer(vehicles, routes, preds, OptimizationConfig(seed=1)).solve_simulated_annealing()
    assert random.random() == expected


def test_seeded_runs_are_reproducible():
    vehicles, routes, preds = _fleet(5, 4)
    a = QuantumInspiredOptimizer(vehicles, routes, preds, OptimizationConfig(seed=3)).solve_simulated_annealing()
    b = QuantumInspiredOptimizer(vehicles, routes, preds, OptimizationConfig(seed=3)).solve_simulated_annealing()
    assert np.array_equal(a.assignment_matrix, b.assignment_matrix)


def test_capacity_violation_makes_solution_invalid():
    vehicles, routes, preds = _fleet(1, 1, payload=50.0)  # route needs 100 kg
    opt = QuantumInspiredOptimizer(vehicles, routes, preds)
    forced = AssignmentResult(
        assignment_matrix=np.array([[1.0]]), total_cost=1.0, base_cost=1.0,
        imbalance_penalty=0.0, constraint_penalty=0.0, constraint_violations=1,
        runtime_seconds=0.0, method="manual",
    )
    checks = opt.verify_solution(forced)
    assert not checks["no_capacity_violations"]
    assert not checks["is_valid"]


def test_vectorised_penalty_matches_definition():
    vehicles, routes, preds = _fleet(3, 2, payload=80.0)  # every pair is under capacity
    opt = QuantumInspiredOptimizer(vehicles, routes, preds)
    m = np.zeros((3, 2))
    m[0, 0] = m[0, 1] = 1  # vehicle 0 double booked, two capacity hits
    penalty, violations = opt._constraint_penalty(m)
    cfg = opt.config
    expected = cfg.constraint_penalty * 1 + 2 * (cfg.constraint_penalty + cfg.capacity_shortfall_penalty * 20.0)
    assert violations == 3
    assert penalty == pytest.approx(expected)


def test_detailed_result_reports_unassigned_routes():
    vehicles, routes, preds = _fleet(2, 4)
    out = optimize_routes_detailed(vehicles, routes, preds, method="hungarian")
    assert len(out["assignments"]) == 2
    assert len(out["verification"]["details"]["unassigned_routes"]) == 2
    assert out["method"] == "classical_hungarian"


def test_integration_reports_real_feasibility_and_unassigned_rows():
    from backend.app.core.integration import predict_fuel_and_co2, run_greenflow_optimizer
    from simulation.scenarios import generate_scenario
    from backend.app.core import vehicle_registry
    from backend.app.models.simulation import ScenarioType

    vehicles = vehicle_registry.list_vehicles()[:3]
    _, routes = generate_scenario(ScenarioType.NORMAL)
    preds = predict_fuel_and_co2(vehicles, routes)
    out = run_greenflow_optimizer(vehicles, routes, preds, method="hungarian")
    statuses = [a.status for a in out["assignments"]]
    assert statuses.count("unassigned") == len(routes) - statuses.count("assigned")
    assert out["all_routes_assigned"] is False
    assert out["feasible"] is True
    assert out["unassigned_routes"]


def test_fast_annealing_score_matches_matrix_evaluator():
    vehicles = [
        Vehicle(f"V{i}", "Van", "Diesel", 1, 50.0, [50.0, 200.0, 1000.0][i % 3], available=(i != 2))
        for i in range(6)
    ]
    routes = [Route(f"R{j}", "a", "b", 10.0, 100.0) for j in range(5)]
    preds = [Prediction(v.vehicle_id, r.route_id, 5.0 + i, 13.0 + i) for i, v in enumerate(vehicles) for r in routes]
    cfg = OptimizationConfig(carbon_budget_kg=40.0, enforce_carbon_hard_cap=True)
    opt = QuantumInspiredOptimizer(vehicles, routes, preds, cfg)
    tables = opt._sa_tables()
    rng = random.Random(0)
    for _ in range(500):
        assign = [rng.choice(range(-1, 6)) for _ in range(5)]
        fast = opt._sa_score(assign, tables)
        slow = opt._evaluate(opt._assign_to_matrix(assign))["total"]
        assert fast == pytest.approx(slow)


def test_batch_ml_predictions_match_per_pair_predictions():
    import backend.app.core.integration as integration
    from backend.app.core import vehicle_registry
    from backend.app.models.simulation import ScenarioType
    from simulation.scenarios import generate_scenario

    if not integration.ML_AVAILABLE:
        pytest.skip("ml_engine not importable")
    vehicles = vehicle_registry.list_vehicles()
    _, routes = generate_scenario(ScenarioType.NORMAL)
    batched = integration.predict_fuel_and_co2(vehicles, routes)

    original = integration.predict_trips_batch
    integration.predict_trips_batch = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disabled"))
    try:
        per_pair = integration.predict_fuel_and_co2(vehicles, routes)
    finally:
        integration.predict_trips_batch = original
    assert [p.model_dump() for p in batched] == [p.model_dump() for p in per_pair]
