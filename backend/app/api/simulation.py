"""
GreenFleet AI - Simulation & Benchmark API Router
=================================================
Endpoints to execute operational fleet simulations and compare baseline vs optimized performance.
Assigned to Person 4 (Simulation Engineer).
"""

from typing import Optional
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from backend.app.models.schemas import (
    SimulationRunRequest,
    SimulationRunResponse,
    MetricReport,
    OptimizeRequest,
    Prediction,
    Vehicle,
    Route,
)
from backend.app.api.fleet import _routes_store, _model_to_schema
from backend.app.core import vehicle_registry
from backend.app.core.config import settings
from backend.app.api.optimization import compute_assignments
from simulation.dataset import get_initial_fleet, get_initial_routes
from simulation.engine import simulation_engine
from simulation.scenarios import generate_scenario
from simulation.baseline import solve_baseline_heuristic
from backend.app.core.integration import predict_fuel_and_co2
from backend.app.models.vehicle import VehicleModel
from backend.app.models.route import RouteModel
from backend.app.models.economics import (
    ActionableRecommendation,
    CarbonPricingConfig,
    EconomicSavingsBreakdown,
    FuelPricingConfig,
    ScenarioMatrixResponse,
    WhatIfProjection,
    WhatIfRequest,
)
from backend.app.models.simulation import (
    CarbonBudgetModel,
    ScenarioType,
    SimulationStateResponse,
    BenchmarkComparison,
    ScoringRequest,
    ScoringResponse,
)
from backend.app.core.scoring import score_fleet_route_pairs


router = APIRouter(prefix="/simulate", tags=["Simulation & Benchmarks"])


@router.post("/run", response_model=SimulationRunResponse)
def run_simulation(request: SimulationRunRequest):
    """
    Run simulation under selected operational scenario and return comparative KPIs.
    Calculates true dynamic baseline heuristic assignments and compares them to GreenFleet optimization.
    """
    # 1. Prepare scenario routes with multipliers applied
    scenario_routes = []
    for r in _routes_store:
        modified_r = r.model_copy()
        modified_r.traffic_factor = round(r.traffic_factor * request.traffic_multiplier, 2)
        modified_r.required_payload_kg = round(r.required_payload_kg * request.payload_multiplier, 2)
        scenario_routes.append(modified_r)

    v_models = vehicle_registry.list_vehicles()
    r_models = [RouteModel(**r.model_dump()) for r in scenario_routes]
    route_lookup = {r.route_id: r for r in r_models}
    vehicle_lookup = {v.vehicle_id: v for v in v_models}

    # 2. One shared set of predictions, so baseline and optimised runs are
    #    scored on exactly the same fuel/CO2 numbers.
    preds = predict_fuel_and_co2(v_models, r_models)

    opt_req = OptimizeRequest(
        vehicles=[_model_to_schema(v) for v in v_models],
        routes=scenario_routes,
        predictions=[Prediction(**p.model_dump(include=set(Prediction.model_fields))) for p in preds],
        objective="balanced",
    )
    opt_result = compute_assignments(opt_req)
    pred_lookup = {(p.vehicle_id, p.route_id): p for p in preds}

    def _report(pairs, unassigned_count: int) -> MetricReport:
        fuel = co2 = dist = cost = 0.0
        for v_id, r_id, fuel_l in pairs:
            pred = pred_lookup.get((v_id, r_id))
            veh = vehicle_lookup.get(v_id)
            fuel += fuel_l
            co2 += pred.estimated_co2_kg if pred else 0.0
            dist += route_lookup[r_id].distance_km if r_id in route_lookup else 0.0
            price = settings.FUEL_PRICES_PER_LITRE.get(
                veh.fuel_type if veh else "Default", settings.FUEL_PRICES_PER_LITRE["Default"]
            )
            cost += fuel_l * price
        return MetricReport(
            total_fuel_l=round(fuel, 2),
            total_co2_kg=round(co2, 2),
            avg_efficiency_km_per_l=round(dist / fuel, 2) if fuel > 0 else 0.0,
            routes_completed=len(pairs),
            unassigned_count=unassigned_count,
            total_fuel_cost_inr=round(cost, 2),
        )

    optimized_report = _report(
        [(a.vehicle_id, a.route_id, a.predicted_fuel_l) for a in opt_result.assignments],
        len(opt_result.unassigned_routes),
    )

    # 3. Baseline heuristic on the same routes and predictions. No adjustment
    #    is applied: if the heuristic happens to match the optimiser, the
    #    reported savings are zero.
    baseline_assignments = solve_baseline_heuristic(v_models, r_models, preds)
    valid_base = [a for a in baseline_assignments if a.status == "assigned" and a.predicted_fuel_l is not None]
    baseline_report = _report(
        [(a.vehicle_id, a.route_id, a.predicted_fuel_l) for a in valid_base],
        len(scenario_routes) - len(valid_base),
    )

    co2_saved = round(baseline_report.total_co2_kg - optimized_report.total_co2_kg, 2)
    fuel_saved = round(baseline_report.total_fuel_l - optimized_report.total_fuel_l, 2)
    co2_pct = (
        round((co2_saved / baseline_report.total_co2_kg) * 100.0, 1)
        if baseline_report.total_co2_kg > 0 else 0.0
    )

    return SimulationRunResponse(
        scenario=request.scenario,
        baseline=baseline_report,
        optimized=optimized_report,
        deltas={
            "co2_saved_kg": co2_saved,
            "co2_reduction_pct": co2_pct,
            "fuel_saved_l": fuel_saved,
            "fuel_cost_saved_inr": round(
                baseline_report.total_fuel_cost_inr - optimized_report.total_fuel_cost_inr, 2
            ),
            # Routes the baseline left unserved are not counted as savings.
            "routes_completed_delta": optimized_report.routes_completed - baseline_report.routes_completed,
        },
    )


@router.get("/benchmarks/summary")
def get_benchmark_summary():
    """
    Return baseline vs GreenFleet AI benchmark summary.
    """
    req = SimulationRunRequest(scenario="normal", traffic_multiplier=1.0, payload_multiplier=1.0)
    return run_simulation(req)


# ---------------------------------------------------------------------------
# INTERACTIVE DEMO LIFECYCLE ENDPOINTS
# ---------------------------------------------------------------------------

@router.post("/reset", response_model=SimulationStateResponse, summary="Reset simulation to normal fleet baseline")
def reset_simulation():
    """Restores the deterministic normal fleet baseline state (20 vehicles, 12 routes)."""
    return simulation_engine.reset()


@router.post("/peak", response_model=SimulationStateResponse, summary="Simulate peak fleet demand scenario")
def simulate_peak_demand():
    """Triggers the high-stress peak demand scenario."""
    return simulation_engine.apply_scenario(ScenarioType.PEAK_DEMAND)


@router.post("/traffic", response_model=SimulationStateResponse, summary="Simulate high traffic congestion scenario")
def simulate_high_traffic():
    """Triggers heavy congestion on urban and arterial corridors."""
    return simulation_engine.apply_scenario(ScenarioType.HIGH_TRAFFIC)


@router.post("/optimize", response_model=SimulationStateResponse, summary="Run GreenFlow Quantum-Inspired Optimization on active scenario")
def run_simulation_optimization():
    """Runs Quantum-Inspired Simulated Annealing optimization on active scenario."""
    return simulation_engine.run_optimization(method="quantum_inspired")


@router.get("/state", response_model=SimulationStateResponse, summary="Get active simulation state")
def get_simulation_state():
    """Returns complete state of simulation: vehicles, routes, baseline & optimized assignments."""
    return simulation_engine.get_state()


class SetCarbonBudgetRequest(BaseModel):
    budget_kg: float = Field(..., gt=0, description="New planning horizon carbon budget in kg CO2")
    hard_cap: Optional[bool] = Field(default=None, description="If true, budget_kg is enforced as a hard optimizer constraint, not just a soft cost reweight")


@router.get("/carbon-budget", response_model=CarbonBudgetModel, summary="Get active Carbon Budget Governor telemetry")
def get_carbon_budget():
    """Returns the active operational carbon budget, consumed, projected, remaining, and dynamic penalty."""
    return simulation_engine.carbon_governor.get_state()


@router.post("/carbon-budget", response_model=SimulationStateResponse, summary="Configure operational carbon budget")
def configure_carbon_budget(payload: SetCarbonBudgetRequest):
    """Dynamically reconfigures the planning carbon budget and recalculates governor state."""
    return simulation_engine.set_carbon_budget(payload.budget_kg, hard_cap=payload.hard_cap)


@router.get("/explanation/{vehicle_id}", summary="Get deterministic 5-factor explanation and counterfactual for vehicle assignment")
def get_assignment_explanation(vehicle_id: str):
    """
    Returns an auditable, deterministic 5-factor explanation, best feasible alternative
    comparison, carbon budget governor context, and counterfactual sensitivity insights for a vehicle's assignment.
    """
    try:
        return simulation_engine.get_assignment_explanation(vehicle_id)
    except ValueError as ex:
        raise HTTPException(status_code=404, detail=str(ex))


# ---------------------------------------------------------------------------
# COMMERCIAL DECISION SUPPORT & ECONOMICS ENDPOINTS
# ---------------------------------------------------------------------------

class UpdateEconomicsRequest(BaseModel):
    fuel_pricing: Optional[FuelPricingConfig] = None
    carbon_pricing: Optional[CarbonPricingConfig] = None


@router.get("/economics", response_model=EconomicSavingsBreakdown, summary="Get differentiated shift economic savings statement")
def get_economic_impact():
    """
    Returns the differentiated economic savings report separating direct fuel
    cost savings (in INR ₹) from internal corporate carbon shadow valuation.
    """
    return simulation_engine.get_economic_breakdown()


@router.post("/economics", response_model=EconomicSavingsBreakdown, summary="Update fuel price assumptions or carbon shadow valuation")
def update_economic_assumptions(payload: UpdateEconomicsRequest):
    """
    Updates configurable fuel prices or internal carbon shadow price and recalculates economics.
    """
    if payload.fuel_pricing:
        simulation_engine.update_fuel_pricing(payload.fuel_pricing)
    if payload.carbon_pricing:
        simulation_engine.update_carbon_pricing(payload.carbon_pricing)
    return simulation_engine.get_economic_breakdown()


@router.get("/recommendation", response_model=ActionableRecommendation, summary="Get dynamic dispatcher 'What Should I Do?' recommendation")
def get_actionable_recommendation():
    """
    Returns real-time, rule-based dispatcher guidance derived directly from active
    simulation state, carbon budget status, and multi-criteria assignment deltas.
    """
    return simulation_engine.get_actionable_recommendation()


@router.post("/what-if", response_model=WhatIfProjection, summary="Execute non-mutating 4-parameter what-if planning simulation")
def simulate_what_if_projection(request: WhatIfRequest):
    """
    Runs an isolated, non-mutating what-if simulation comparing the current plan
    against a projected plan under adjusted carbon budget, traffic, lambda, and fuel price.
    """
    return simulation_engine.simulate_what_if(request)


@router.get("/scenarios", response_model=ScenarioMatrixResponse, summary="Get 4-scenario comparative planning matrix")
def get_scenario_comparison_matrix():
    """
    Returns standard comparative planning matrix across Normal, Peak Demand,
    High Traffic, and Carbon-Constrained operational conditions.
    """
    return simulation_engine.get_scenario_matrix()





