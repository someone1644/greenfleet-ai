"""
GreenFlow AI - Simulation Engine & State Manager
Maintains deterministic fleet state, runs lifecycle transitions,
and calculates dynamic benchmark KPIs.
"""

from datetime import datetime, timezone
import logging
from threading import Lock
from typing import Dict, List, Optional

from backend.app.core.carbon_governor import (
    CarbonBudgetGovernor,
    CarbonBudgetStatus,
    DEFAULT_SHIFT_BUDGET_KG,
)
from backend.app.core.config import settings
from backend.app.core.costing import assignment_operating_cost
from backend.app.core.explainability import explain_assignment
from backend.app.core.economics import (
    calculate_fleet_fuel_cost,
    calculate_economic_savings_breakdown,
    generate_actionable_recommendation,
    run_what_if_simulation,
    compile_scenario_matrix,
    DEFAULT_FUEL_PRICING,
    DEFAULT_CARBON_PRICING,
)
from backend.app.core.integration import predict_fuel_and_co2, run_greenflow_optimizer
from backend.app.models.assignment import (
    AssignmentModel,
    OptimizationConfigModel,
    PredictionModel,
)
from backend.app.models.economics import (
    ActionableRecommendation,
    CarbonPricingConfig,
    EconomicSavingsBreakdown,
    FuelPricingConfig,
    ScenarioMatrixResponse,
    WhatIfProjection,
    WhatIfRequest,
)
from backend.app.models.explainability import AssignmentExplanationResponse
from backend.app.models.route import RouteModel
from backend.app.models.simulation import (
    BenchmarkComparison,
    BenchmarkKPIs,
    CarbonBudgetModel,
    ScenarioType,
    SimulationStateResponse,
)
from backend.app.models.vehicle import VehicleModel
from backend.app.core import vehicle_registry
from .baseline import solve_baseline_heuristic
from .scenarios import generate_scenario


logger = logging.getLogger(__name__)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SimulationEngine:
    """
    Central simulation state machine for GreenFlow AI.
    Guarantees thread-safe deterministic state transitions.
    """

    def __init__(self, initial_budget_kg: float = DEFAULT_SHIFT_BUDGET_KG):
        self._lock = Lock()
        self.scenario: ScenarioType = ScenarioType.NORMAL
        self.status: str = "initialized"
        self.last_updated: str = _utcnow_iso()
        
        self.carbon_governor = CarbonBudgetGovernor(budget_kg=initial_budget_kg)
        self.fuel_pricing: FuelPricingConfig = DEFAULT_FUEL_PRICING.model_copy()
        self.carbon_pricing: CarbonPricingConfig = DEFAULT_CARBON_PRICING.model_copy()
        
        self.vehicles: List[VehicleModel] = []
        self.routes: List[RouteModel] = []
        self.predictions: List[PredictionModel] = []
        
        self.baseline_assignments: List[AssignmentModel] = []
        self.greenflow_assignments: List[AssignmentModel] = []
        self.benchmark: Optional[BenchmarkComparison] = None
        # Risk aversion used for the current predictions; explanations reuse it.
        self.risk_aversion_lambda: float = settings.DEFAULT_RISK_AVERSION_LAMBDA
        
        # Initialize default state
        self.reset()


    def reset(self, budget_kg: Optional[float] = None) -> SimulationStateResponse:
        """Restores the simulation to the deterministic Normal Fleet initial state."""
        with self._lock:
            self.scenario = ScenarioType.NORMAL
            _, self.routes = generate_scenario(ScenarioType.NORMAL)
            self.risk_aversion_lambda = settings.DEFAULT_RISK_AVERSION_LAMBDA
            self.vehicles = vehicle_registry.list_vehicles()
            self.predictions = predict_fuel_and_co2(self.vehicles, self.routes)
            
            # Compute baseline assignments
            self.baseline_assignments = solve_baseline_heuristic(
                self.vehicles, self.routes, self.predictions, fuel_pricing=self.fuel_pricing
            )
            
            # Reset carbon governor
            self.carbon_governor.reset(budget_kg=budget_kg)
            base_kpi = self._calculate_kpis(self.baseline_assignments, "Baseline Heuristic")
            self.carbon_governor.update_from_simulation(
                consumed_co2_kg=0.0,
                projected_co2_kg=base_kpi.estimated_co2_kg,
                baseline_co2_kg=base_kpi.estimated_co2_kg,
            )
            
            # GreenFlow assignments and benchmark ready for trigger
            self.greenflow_assignments = []
            self.benchmark = None
            try:
                from simulation.carbon_ledger import carbon_ledger_store
                carbon_ledger_store.reset()
            except Exception:
                pass
            
            self.status = "ready (normal fleet)"
            self.last_updated = _utcnow_iso()
            
            return self._build_state_response()

    def apply_scenario(self, scenario_type: ScenarioType, budget_kg: Optional[float] = None) -> SimulationStateResponse:
        """Applies a stress scenario (e.g. Peak Demand or High Traffic)."""
        with self._lock:
            self.scenario = scenario_type
            _, self.routes = generate_scenario(scenario_type)
            self.vehicles = vehicle_registry.list_vehicles()
            self.predictions = predict_fuel_and_co2(self.vehicles, self.routes)
            
            # Run baseline under new scenario
            self.baseline_assignments = solve_baseline_heuristic(
                self.vehicles, self.routes, self.predictions, fuel_pricing=self.fuel_pricing
            )
            
            base_kpi = self._calculate_kpis(self.baseline_assignments, "Baseline Heuristic")
            if budget_kg is not None:
                self.carbon_governor.set_budget(budget_kg)
            
            self.carbon_governor.update_from_simulation(
                consumed_co2_kg=0.0,
                projected_co2_kg=base_kpi.estimated_co2_kg,
                baseline_co2_kg=base_kpi.estimated_co2_kg,
            )
            
            # Reset previous optimization until user/client runs optimizer
            self.greenflow_assignments = []
            self.benchmark = None
            
            self.status = f"scenario active: {scenario_type.value}"
            self.last_updated = _utcnow_iso()
            
            return self._build_state_response()

    def set_carbon_budget(self, budget_kg: float, hard_cap: Optional[bool] = None) -> SimulationStateResponse:
        """Dynamically reconfigures the operational carbon budget and recalculates state."""
        with self._lock:
            self.carbon_governor.set_budget(budget_kg, hard_cap=hard_cap)
            # Recompute state with current active assignments
            active_assignments = self.greenflow_assignments if self.greenflow_assignments else self.baseline_assignments
            kpi = self._calculate_kpis(active_assignments, "Active Strategy")
            base_kpi = self._calculate_kpis(self.baseline_assignments, "Baseline Heuristic")
            self.carbon_governor.update_from_simulation(
                consumed_co2_kg=0.0,
                projected_co2_kg=kpi.estimated_co2_kg,
                baseline_co2_kg=base_kpi.estimated_co2_kg,
            )
            self.last_updated = _utcnow_iso()
            return self._build_state_response()

    def run_optimization(
        self,
        config: Optional[OptimizationConfigModel] = None,
        method: str = "quantum_inspired",
    ) -> SimulationStateResponse:
        """
        Runs GreenFlow Quantum-Inspired Optimization on the current simulation state,
        feeding the dynamic carbon penalty weight into the optimizer,
        then evaluates and caches the dynamic benchmark comparison and updated carbon budget.
        """
        with self._lock:
            opt_config = self._resolve_opt_config(config)
            self.risk_aversion_lambda = opt_config.risk_aversion_lambda

            # Recompute predictions fresh (not the ones cached at reset/scenario
            # time) so newly-logged driving-behavior telemetry actually shows
            # up in this run's fuel/CO2 estimates before the optimizer sees them.
            self.predictions = predict_fuel_and_co2(
                self.vehicles, self.routes, risk_aversion_lambda=opt_config.risk_aversion_lambda
            )
            # Re-derive the baseline from the *same* predictions so the
            # baseline-vs-optimised comparison is like-for-like.
            self.baseline_assignments = solve_baseline_heuristic(
                self.vehicles, self.routes, self.predictions, fuel_pricing=self.fuel_pricing
            )

            # 2. Run optimization engine with dynamic carbon penalty
            opt_result = run_greenflow_optimizer(
                vehicles=self.vehicles,
                routes=self.routes,
                predictions=self.predictions,
                config=opt_config,
                method=method,
                fuel_pricing=self.fuel_pricing,
            )
            self.greenflow_assignments = opt_result["assignments"]

            # 3. Benchmark + governor update
            self.benchmark = self._build_benchmark()
            baseline_kpi, greenflow_kpi = self.benchmark.baseline, self.benchmark.greenflow

            # Record optimization run in the Carbon Credits Ledger
            try:
                from simulation.carbon_ledger import carbon_ledger_store
                sc_name = self.scenario.value if hasattr(self.scenario, 'value') else str(self.scenario)
                carbon_ledger_store.record_run(
                    baseline_co2_kg=baseline_kpi.estimated_co2_kg,
                    optimised_co2_kg=greenflow_kpi.estimated_co2_kg,
                    scenario=sc_name,
                    carbon_shadow_rate_per_tonne=self.carbon_pricing.internal_shadow_price_per_tonne,
                )
            except Exception:
                logger.exception("Failed to record optimization run in the carbon ledger")
            
            self.status = f"optimized ({method})"
            self.last_updated = _utcnow_iso()
            
            return self._build_state_response()

    def get_benchmark(self) -> BenchmarkComparison:
        """Returns the latest benchmark, running the optimizer first if needed."""
        with self._lock:
            return self._ensure_benchmark_locked()

    def _resolve_opt_config(
        self, config: Optional[OptimizationConfigModel] = None
    ) -> OptimizationConfigModel:
        """Builds the optimizer config: governor-driven CO2 weight unless the
        caller set one explicitly, and the governor's hard cap when enabled."""
        gov_state = self.carbon_governor.get_state()
        opt_config = config.model_copy() if config is not None else OptimizationConfigModel()
        explicit_fields = config.model_fields_set if config is not None else set()
        if "co2_weight" not in explicit_fields:
            opt_config.co2_weight = gov_state.dynamic_co2_penalty
        if gov_state.hard_cap_enabled:
            opt_config.carbon_budget_kg = gov_state.budget_kg
            opt_config.enforce_carbon_hard_cap = True
        return opt_config

    def _build_benchmark(self) -> BenchmarkComparison:
        """Computes baseline vs GreenFlow KPIs from the current assignments and
        updates the carbon governor. Caller must hold self._lock."""
        baseline_kpi = self._calculate_kpis(self.baseline_assignments, "Baseline Heuristic")
        greenflow_kpi = self._calculate_kpis(self.greenflow_assignments, "GreenFlow Quantum-Inspired")

        self.carbon_governor.update_from_simulation(
            consumed_co2_kg=0.0,
            projected_co2_kg=greenflow_kpi.estimated_co2_kg,
            baseline_co2_kg=baseline_kpi.estimated_co2_kg,
        )

        def _delta(base: float, opt: float, ndigits: int):
            # Signed: a negative value means the optimised plan is worse.
            saved = round(base - opt, ndigits)
            pct = round((saved / base) * 100.0, 1) if base > 0 else 0.0
            return saved, pct

        fuel_saved, fuel_pct = _delta(baseline_kpi.total_fuel_l, greenflow_kpi.total_fuel_l, 1)
        co2_saved, co2_pct = _delta(baseline_kpi.estimated_co2_kg, greenflow_kpi.estimated_co2_kg, 1)
        cost_saved, cost_pct = _delta(baseline_kpi.total_operating_cost, greenflow_kpi.total_operating_cost, 2)

        return BenchmarkComparison(
            scenario=self.scenario,
            timestamp=_utcnow_iso(),
            baseline=baseline_kpi,
            greenflow=greenflow_kpi,
            fuel_saved_l=fuel_saved,
            fuel_saved_pct=fuel_pct,
            co2_reduced_kg=co2_saved,
            co2_reduced_pct=co2_pct,
            cost_saved=cost_saved,
            cost_saved_pct=cost_pct,
            inefficient_assignments_reduced=max(
                0, baseline_kpi.inefficient_assignments_count - greenflow_kpi.inefficient_assignments_count
            ),
        )

    def _ensure_benchmark_locked(self) -> BenchmarkComparison:
        """Lock-free body of get_benchmark(); caller must hold self._lock."""
        if self.benchmark is not None:
            return self.benchmark
        if not self.greenflow_assignments:
            opt_result = run_greenflow_optimizer(
                vehicles=self.vehicles,
                routes=self.routes,
                predictions=self.predictions,
                config=self._resolve_opt_config(),
                fuel_pricing=self.fuel_pricing,
            )
            self.greenflow_assignments = opt_result["assignments"]
        self.benchmark = self._build_benchmark()
        return self.benchmark

    def get_state(self) -> SimulationStateResponse:
        """Returns the current state response."""
        with self._lock:
            return self._build_state_response()

    def get_assignment_explanation(self, vehicle_id: str) -> AssignmentExplanationResponse:
        """
        Generates an auditable, deterministic 5-factor explanation and counterfactual
        sensitivity analysis for a specific vehicle's active assignment.
        """
        with self._lock:
            active_assignments = self.greenflow_assignments if self.greenflow_assignments else self.baseline_assignments
            assignment = next((a for a in active_assignments if a.vehicle_id == vehicle_id and a.status == "assigned"), None)
            
            if not assignment:
                assignment = next((a for a in self.baseline_assignments if a.vehicle_id == vehicle_id and a.status == "assigned"), None)
                
            if not assignment:
                raise ValueError(f"Vehicle '{vehicle_id}' has no active route assignment in the current simulation state.")
                
            target_veh = next((v for v in self.vehicles if v.vehicle_id == vehicle_id), None)
            target_rt = next((r for r in self.routes if r.route_id == assignment.route_id), None)
            
            if not target_veh or not target_rt:
                raise ValueError(f"Vehicle '{vehicle_id}' or Route '{assignment.route_id}' not found in simulation state.")
                
            gov_state = self.carbon_governor.get_state()
            carbon_model = CarbonBudgetModel(**gov_state.model_dump())
            
            return explain_assignment(
                target_vehicle=target_veh,
                target_route=target_rt,
                fleet=self.vehicles,
                routes=self.routes,
                predictions=self.predictions,
                carbon_budget=carbon_model,
                risk_aversion_lambda=self.risk_aversion_lambda,
            )


    def _calculate_kpis(self, assignments: List[AssignmentModel], strategy_name: str) -> BenchmarkKPIs:
        """Calculates dynamic operational metrics for a set of assignments using dynamic fuel pricing."""
        valid_assignments = [a for a in assignments if a.status == "assigned" and a.predicted_fuel_l is not None]
        
        total_fuel = sum(a.predicted_fuel_l for a in valid_assignments)
        total_co2 = sum(a.estimated_co2_kg for a in valid_assignments if a.estimated_co2_kg is not None)
        total_cost = calculate_fleet_fuel_cost(valid_assignments, self.vehicles, self.fuel_pricing)
        
        available_vehicles_count = sum(1 for v in self.vehicles if v.available)
        assigned_count = len(valid_assignments)
        total_routes_count = len(self.routes)
        
        utilisation = (assigned_count / max(available_vehicles_count, 1)) * 100.0
        avg_fuel = total_fuel / max(assigned_count, 1)
        
        # Calculate inefficient assignments dynamically:
        # For each assigned route, find the minimum feasible fuel across all available vehicles.
        # If the assignment exceeds 1.35x of minimum feasible fuel, it counts as inefficient.
        inefficient_count = 0
        pred_map = {(p.vehicle_id, p.route_id): p.predicted_fuel_l for p in self.predictions}
        v_map = {v.vehicle_id: v for v in self.vehicles}
        r_map = {r.route_id: r for r in self.routes}
        
        for a in valid_assignments:
            route = r_map.get(a.route_id)
            if not route:
                continue
            # Find minimum fuel for this route among available vehicles with enough capacity
            feasible_fuels = [
                pred_map.get((v.vehicle_id, a.route_id), 999.0)
                for v in self.vehicles
                if v.available and v.max_payload_kg >= route.required_payload_kg
            ]
            if feasible_fuels:
                min_fuel = min(feasible_fuels)
                if a.predicted_fuel_l > (min_fuel * settings.INEFFICIENCY_THRESHOLD_RATIO):
                    inefficient_count += 1
        
        return BenchmarkKPIs(
            strategy_name=strategy_name,
            total_fuel_l=round(total_fuel, 1),
            estimated_co2_kg=round(total_co2, 1),
            total_operating_cost=round(total_cost, 2),
            fleet_utilisation_pct=round(utilisation, 1),
            assigned_routes_count=assigned_count,
            total_routes_count=total_routes_count,
            inefficient_assignments_count=inefficient_count,
            average_fuel_per_route_l=round(avg_fuel, 1),
        )

    def get_economic_breakdown(self) -> EconomicSavingsBreakdown:
        """Returns the differentiated economic savings breakdown."""
        with self._lock:
            active_greenflow = self.greenflow_assignments if self.greenflow_assignments else self.baseline_assignments
            return calculate_economic_savings_breakdown(
                baseline_assignments=self.baseline_assignments,
                greenflow_assignments=active_greenflow,
                vehicles=self.vehicles,
                fuel_pricing=self.fuel_pricing,
                carbon_pricing=self.carbon_pricing,
            )

    def get_actionable_recommendation(self) -> ActionableRecommendation:
        """Generates dynamic dispatcher recommendation derived directly from active state."""
        with self._lock:
            gov_state = self.carbon_governor.get_state()
            active_greenflow = self.greenflow_assignments if self.greenflow_assignments else self.baseline_assignments
            is_opt = bool(self.greenflow_assignments and len(self.greenflow_assignments) > 0)
            
            econ = calculate_economic_savings_breakdown(
                baseline_assignments=self.baseline_assignments,
                greenflow_assignments=active_greenflow,
                vehicles=self.vehicles,
                fuel_pricing=self.fuel_pricing,
                carbon_pricing=self.carbon_pricing,
            )
            
            # Count reassigned routes
            base_map = {a.route_id: a.vehicle_id for a in self.baseline_assignments if a.status == "assigned"}
            opt_map = {a.route_id: a.vehicle_id for a in active_greenflow if a.status == "assigned"}
            reassigned_count = sum(1 for r_id, v_id in opt_map.items() if base_map.get(r_id) != v_id)
            
            bmk = self.benchmark
            fuel_saved = bmk.fuel_saved_l if bmk else 0.0
            
            return generate_actionable_recommendation(
                scenario=self.scenario,
                carbon_status=gov_state.status,
                quota_utilisation_pct=gov_state.budget_utilisation_pct,
                co2_avoided_kg=econ.co2_avoided_kg,
                fuel_saved_l=fuel_saved,
                direct_cost_saved=econ.direct_fuel_cost_saved,
                shadow_value=econ.avoided_carbon_shadow_value,
                reassigned_count=reassigned_count,
                is_optimized=is_opt,
            )

    def simulate_what_if(self, request: WhatIfRequest) -> WhatIfProjection:
        """Runs isolated, non-mutating what-if simulation comparing current plan vs projected plan."""
        with self._lock:
            active_greenflow = self.greenflow_assignments if self.greenflow_assignments else self.baseline_assignments
            return run_what_if_simulation(
                current_vehicles=self.vehicles,
                current_routes=self.routes,
                current_greenflow_assignments=active_greenflow,
                current_benchmark=self.benchmark,
                request=request,
                fuel_pricing=self.fuel_pricing,
            )

    def get_scenario_matrix(self) -> ScenarioMatrixResponse:
        """Returns standard 4-scenario comparative planning matrix."""
        with self._lock:
            return compile_scenario_matrix(
                active_scenario_key=self.scenario.value,
                fuel_pricing=self.fuel_pricing,
            )

    def update_fuel_pricing(self, pricing: FuelPricingConfig):
        """Updates fuel pricing assumptions and triggers KPI recalculation."""
        with self._lock:
            self.fuel_pricing = pricing
            # Per-trip operating costs embed fuel prices, so refresh them.
            self.baseline_assignments = self._reprice(self.baseline_assignments)
            self.greenflow_assignments = self._reprice(self.greenflow_assignments)
            if self.benchmark is not None:
                # Recompute with the new prices. Must not call get_benchmark()
                # here: self._lock is not re-entrant and that would deadlock.
                self.benchmark = None
                self._ensure_benchmark_locked()

    def _reprice(self, assignments: List[AssignmentModel]) -> List[AssignmentModel]:
        v_map = {v.vehicle_id: v for v in self.vehicles}
        r_map = {r.route_id: r for r in self.routes}
        out = []
        for a in assignments:
            if a.status == "assigned" and a.predicted_fuel_l is not None:
                route = r_map.get(a.route_id)
                a = a.model_copy(update={"operating_cost": assignment_operating_cost(
                    v_map.get(a.vehicle_id), route.distance_km if route else 0.0,
                    a.predicted_fuel_l, self.fuel_pricing,
                )})
            out.append(a)
        return out

    def update_carbon_pricing(self, pricing: CarbonPricingConfig):
        """Updates internal carbon shadow pricing."""
        with self._lock:
            self.carbon_pricing = pricing

    def _build_state_response(self) -> SimulationStateResponse:
        gov_state = self.carbon_governor.get_state()
        carbon_model = CarbonBudgetModel(**gov_state.model_dump())
        return SimulationStateResponse(
            scenario=self.scenario,
            status=self.status,
            timestamp=self.last_updated,
            vehicles_count=len(self.vehicles),
            routes_count=len(self.routes),
            vehicles=self.vehicles,
            routes=self.routes,
            baseline_assignments=self.baseline_assignments,
            greenflow_assignments=self.greenflow_assignments,
            benchmark=self.benchmark,
            carbon_budget=carbon_model,
        )



# Global singleton instance
simulation_engine = SimulationEngine()

