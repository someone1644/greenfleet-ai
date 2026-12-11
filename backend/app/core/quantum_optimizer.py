"""
GreenFleet AI — Quantum-Inspired Optimisation Engine
====================================================

Owner: Person 3 (Quantum Optimisation)
File:  backend/app/core/quantum_optimizer.py
Docs:  docs/algorithm.md  (full mathematical formulation lives there)

This module solves the **vehicle-route assignment problem**:

    Given N vehicles and M routes, decide the binary assignment matrix

        x_ij ∈ {0, 1}    (1 if vehicle i is assigned to route j)

    minimising a composite objective:

        cost(x) = fuel_cost(x)
                 + co2_penalty(x)
                 + distance_penalty(x)
                 + imbalance_penalty(x)
                 + constraint_penalty(x)

Two solvers are implemented so they can be benchmarked against each other:

  1. `solve_classical_baseline()`  — exact MILP (PuLP/CBC), falls back to the
     Hungarian algorithm (scipy) if PuLP isn't installed. This is the
     "ground truth" / control group.

  2. `solve_simulated_annealing()` — a quantum-inspired classical heuristic.
     Simulated Annealing is used here as a *defensible stand-in for quantum
     annealing* (e.g. D-Wave-style QUBO solvers): it uses the same core idea
     — probabilistically accepting worse moves early on (high "temperature")
     so the search can tunnel out of local minima, then cooling down so it
     settles into a low-cost basin — without needing real quantum hardware.
     See docs/algorithm.md §5 for the QUBO framing and why SA is a fair
     representative of that family for this project.

Both solvers return an `AssignmentResult`, and `verify_solution()` runs the
same constraint/sanity checks against either result so they're compared on
equal footing.

CONTRACTS (locked): `Vehicle`, `Route`, `Prediction`, and the assignment dict
shape returned by `to_assignment_list()` mirror the exact JSON payloads
agreed with the rest of the team — field names must not change here. See the
"Contract-driven design decisions" note below `Prediction`.
"""

from __future__ import annotations

import logging
import math
import random
import time
import warnings
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

try:
    import pulp
    # Suppress PuLP 3.x → 4.0 migration warnings: the new API (prob.add_variable /
    # COIN_CMD) is not yet stable across all PuLP 3.x patch versions, so we
    # keep the current call-sites and silence the noise until PuLP 4.0 ships.
    warnings.filterwarnings(
        "ignore",
        message="Constructing LpVariable.*directly is deprecated",
        category=DeprecationWarning,
    )
    PULP_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised only when pulp missing
    PULP_AVAILABLE = False
    logger.warning("PuLP not installed; classical baseline will fall back to "
                    "the Hungarian algorithm (scipy).")


# --------------------------------------------------------------------------
# Domain models — locked contracts, field names must match the team schema
# --------------------------------------------------------------------------

@dataclass
class Vehicle:
    vehicle_id: str
    vehicle_type: str
    fuel_type: str
    vehicle_age: int
    fuel_capacity_l: float
    max_payload_kg: float
    available: bool = True


@dataclass
class Route:
    route_id: str
    origin: str
    destination: str
    distance_km: float
    required_payload_kg: float
    traffic_factor: float = 1.0
    priority: int = 1


@dataclass
class Prediction:
    """One row of Person 1's fuel/CO2 prediction output for a specific
    (vehicle, route) pair. Extended with conformal prediction bounds and risk-adjusted fuel."""
    vehicle_id: str
    route_id: str
    predicted_fuel_l: float
    estimated_co2_kg: float
    fuel_lower_l: Optional[float] = None
    fuel_upper_l: Optional[float] = None
    uncertainty_l: Optional[float] = None
    uncertainty_pct: Optional[float] = None
    risk_adjusted_fuel_l: Optional[float] = None
    confidence_level: Optional[float] = 0.90


# Contract-driven design decisions (no field in the locked schema covers
# these, so they're resolved here rather than left as open questions):
#
# - No `max_routes` field exists on Vehicle, so this is a strict one-to-one
#   assignment problem: each vehicle serves at most one route per planning
#   window, matching the flat, non-repeating shape of the Assignment output.
# - `predicted_fuel_l` / `estimated_co2_kg` come from `Prediction` rows
#   (Person 1's module), looked up per (vehicle_id, route_id) pair. If no
#   Prediction exists for a pair, that cell is treated as infeasible
#   (cost = 1e9) rather than silently costed as zero — an unpriced
#   assignment must never look cheap.
# - `traffic_factor` scales the distance penalty (heavier traffic makes a
#   route more expensive to serve, independent of which vehicle is chosen).
# - `priority` (higher = more critical route) scales that route's whole
#   assignment cost column, the same role `priority_weight` played before —
#   it does not affect coverage, since every route must be assigned
#   regardless of priority; it only steers which vehicle gets chosen for it.


@dataclass
class OptimizationConfig:
    fuel_weight: float = 1.0
    co2_weight: float = 1.0
    distance_weight: float = 0.3
    risk_aversion_lambda: float = 0.5   # Dispatcher risk aversion lambda (0.0 = risk-neutral, >0 = risk-averse)
    imbalance_weight: float = 0.5
    capacity_shortfall_penalty: float = 5_000.0   # vehicle too small for the route
    constraint_penalty: float = 50_000.0          # hard-constraint violations (SA only)
    initial_temp: float = 1_000.0
    cooling_rate: float = 0.995
    min_temp: float = 1e-3
    max_iterations: int = 20_000
    seed: Optional[int] = None
    carbon_budget_kg: Optional[float] = None    # total CO2 budget (kg), used only if enforce_carbon_hard_cap
    enforce_carbon_hard_cap: bool = False        # if True, total assigned CO2 must not exceed carbon_budget_kg



@dataclass
class AssignmentResult:
    assignment_matrix: np.ndarray     # shape (n_vehicles, n_routes), binary
    total_cost: float
    base_cost: float                  # fuel + CO2 + distance component
    imbalance_penalty: float
    constraint_penalty: float
    constraint_violations: int
    runtime_seconds: float
    method: str
    iterations: int = 0


# --------------------------------------------------------------------------
# Optimiser
# --------------------------------------------------------------------------

class QuantumInspiredOptimizer:
    """Builds the cost matrix once, then exposes both solvers against it."""

    def __init__(
        self,
        vehicles: List[Vehicle],
        routes: List[Route],
        predictions: List[Prediction],
        config: Optional[OptimizationConfig] = None,
    ):
        if not vehicles or not routes:
            raise ValueError("At least one vehicle and one route are required.")

        self.vehicles = vehicles
        self.routes = routes
        self.config = config or OptimizationConfig()
        self.n = len(vehicles)
        self.m = len(routes)

        # Private RNG: seeding must not change Python's global random state.
        self._rng = random.Random(self.config.seed)

        self._available_idx = [i for i, v in enumerate(vehicles) if v.available]
        if not self._available_idx:
            logger.warning("No available vehicles — optimizer will return empty assignment.")
            # Keep _available_idx empty; cost matrix will be all-penalty and
            # Hungarian will drop every assignment (cost >= 1e6).

        self._prediction_lookup: Dict[Tuple[str, str], Prediction] = {
            (p.vehicle_id, p.route_id): p for p in predictions
        }

        self.cost_matrix = self._build_cost_matrix()
        self.co2_matrix = self._build_co2_matrix()

        # Precomputed constraint masks so penalty evaluation is vectorised.
        self._unavailable = np.array([not v.available for v in vehicles])
        shortfall = np.array([
            [max(0.0, r.required_payload_kg - v.max_payload_kg) for r in routes]
            for v in vehicles
        ])
        self._capacity_shortfall = shortfall
        self._capacity_violation = shortfall > 0

    # ---- cost matrix ------------------------------------------------

    def _build_cost_matrix(self) -> np.ndarray:
        """cost_ij = fuel_cost (risk-adjusted) + co2_penalty + distance_penalty (+ capacity shortfall),
        scaled by route priority. fuel/CO2 come from the Prediction lookup, not
        a formula — a missing prediction makes the cell infeasible."""
        cost = np.zeros((self.n, self.m))
        for i, v in enumerate(self.vehicles):
            for j, r in enumerate(self.routes):
                if not v.available:
                    cost[i, j] = 1e9  # never worth choosing; hard-blocked separately too
                    continue

                pred = self._prediction_lookup.get((v.vehicle_id, r.route_id))
                if pred is None:
                    cost[i, j] = 1e9  # no fuel/CO2 prediction for this pair: unpriceable
                    continue

                # Risk-aware fuel consumption: F_risk = F_hat + lambda * (F_high - F_hat).
                # The optimizer's own lambda wins: a precomputed
                # risk_adjusted_fuel_l may have been made with a different
                # lambda, which silently ignored the configured setting.
                lam = self.config.risk_aversion_lambda
                if pred.uncertainty_l is not None:
                    effective_fuel = pred.predicted_fuel_l + lam * pred.uncertainty_l
                elif pred.fuel_upper_l is not None:
                    effective_fuel = pred.predicted_fuel_l + lam * (pred.fuel_upper_l - pred.predicted_fuel_l)
                elif pred.risk_adjusted_fuel_l is not None:
                    effective_fuel = pred.risk_adjusted_fuel_l
                else:
                    effective_fuel = pred.predicted_fuel_l

                fuel_cost = effective_fuel * self.config.fuel_weight
                co2_penalty = pred.estimated_co2_kg * self.config.co2_weight
                distance_penalty = r.distance_km * r.traffic_factor * self.config.distance_weight

                if v.max_payload_kg < r.required_payload_kg:
                    cost[i, j] = 1e8 + (
                        self.config.capacity_shortfall_penalty * (r.required_payload_kg - v.max_payload_kg)
                    )
                else:
                    # mild penalty for wasted over-capacity, keeps well-matched vehicles cheapest
                    capacity_penalty = 0.05 * (v.max_payload_kg - r.required_payload_kg)
                    cost[i, j] = (
                        fuel_cost + co2_penalty + distance_penalty + capacity_penalty
                    ) * r.priority
        return cost

    def _build_co2_matrix(self) -> np.ndarray:
        """Raw estimated_co2_kg per (vehicle, route) cell, 0 for infeasible cells
        (unavailable vehicle / missing prediction / capacity shortfall) — used only
        for the optional carbon hard-cap constraint, kept separate from cost_matrix
        because that one blends CO2 with fuel/distance/priority weighting."""
        co2 = np.zeros((self.n, self.m))
        for i, v in enumerate(self.vehicles):
            if not v.available:
                continue
            for j, r in enumerate(self.routes):
                if v.max_payload_kg < r.required_payload_kg:
                    continue
                pred = self._prediction_lookup.get((v.vehicle_id, r.route_id))
                if pred is not None:
                    co2[i, j] = pred.estimated_co2_kg
        return co2

    # ---- shared cost/penalty evaluation ------------------------------

    def _imbalance_penalty(self, matrix: np.ndarray) -> float:
        """Penalise uneven fleet utilisation (variance of routes-served per vehicle)."""
        loads = matrix.sum(axis=1)
        if loads.sum() == 0:
            return 0.0
        return float(np.var(loads)) * self.config.imbalance_weight

    def _constraint_penalty(self, matrix: np.ndarray) -> Tuple[float, int]:
        """
        Soft-constraint penalty used by Simulated Annealing (the MILP instead
        encodes these as hard constraints — see `_solve_milp`). Checks:
          - every route assigned exactly once
          - no vehicle assigned more than one route (one-to-one assignment)
          - unavailable vehicles never used
          - no capacity violations
        """
        cp = self.config.constraint_penalty
        route_sums = matrix.sum(axis=0)
        bad_routes = route_sums != 1
        violations = int(bad_routes.sum())
        penalty = cp * float(np.abs(route_sums - 1)[bad_routes].sum())

        vehicle_loads = matrix.sum(axis=1)
        over = vehicle_loads > 1
        violations += int(over.sum())
        penalty += cp * float((vehicle_loads[over] - 1).sum())

        unavailable_used = self._unavailable & (vehicle_loads > 0)
        violations += int(unavailable_used.sum())
        penalty += cp * float(vehicle_loads[unavailable_used].sum())

        cap_hits = (matrix == 1) & self._capacity_violation
        n_cap = int(cap_hits.sum())
        violations += n_cap
        penalty += cp * n_cap + self.config.capacity_shortfall_penalty * float(
            self._capacity_shortfall[cap_hits].sum()
        )

        if self.config.enforce_carbon_hard_cap and self.config.carbon_budget_kg is not None:
            total_co2 = float(np.sum(matrix * self.co2_matrix))
            if total_co2 > self.config.carbon_budget_kg:
                violations += 1
                penalty += self.config.constraint_penalty * (total_co2 - self.config.carbon_budget_kg)

        return penalty, violations

    def _evaluate(self, matrix: np.ndarray) -> Dict[str, float]:
        base = float(np.sum(matrix * self.cost_matrix))
        imbalance = self._imbalance_penalty(matrix)
        constraint_pen, violations = self._constraint_penalty(matrix)
        return {
            "total": base + imbalance + constraint_pen,
            "base": base,
            "imbalance": imbalance,
            "constraint_penalty": constraint_pen,
            "violations": violations,
        }

    # ---- Simulated Annealing (quantum-inspired) ----------------------

    # The annealing loop works on a route -> vehicle list (-1 = unassigned)
    # and scores it in plain Python. Doing the same with NumPy on a small
    # matrix spent most of its time in per-call overhead. The final state is
    # converted back to a matrix and scored with `_evaluate`, so reported
    # figures use exactly the same definition as the other solvers.

    def _sa_tables(self):
        cfg = self.config
        cost = self.cost_matrix.tolist()
        co2 = self.co2_matrix.tolist()
        cap_pen = [
            [
                (cfg.constraint_penalty + cfg.capacity_shortfall_penalty * sf) if sf > 0 else 0.0
                for sf in row
            ]
            for row in self._capacity_shortfall.tolist()
        ]
        cap_hit = self._capacity_violation.tolist()
        unavailable = self._unavailable.tolist()
        return cost, co2, cap_pen, cap_hit, unavailable

    def _sa_score(self, assign, tables) -> float:
        cost, co2, cap_pen, cap_hit, unavailable = tables
        cfg = self.config
        cp = cfg.constraint_penalty
        n = self.n
        loads = [0] * n
        total = 0.0
        total_co2 = 0.0
        for j, i in enumerate(assign):
            if i < 0:
                total += cp  # route not covered
                continue
            loads[i] += 1
            total += cost[i][j] + cap_pen[i][j]
            total_co2 += co2[i][j]
        assigned = sum(loads)
        if assigned:
            mean = assigned / n
            var = sum((l - mean) ** 2 for l in loads) / n
            total += var * cfg.imbalance_weight
        for i, l in enumerate(loads):
            if l > 1:
                total += cp * (l - 1)
            if l and unavailable[i]:
                total += cp * l
        if cfg.enforce_carbon_hard_cap and cfg.carbon_budget_kg is not None and total_co2 > cfg.carbon_budget_kg:
            total += cp * (total_co2 - cfg.carbon_budget_kg)
        return total

    def _sa_start(self, tables):
        cap_hit = tables[3]
        assign = [-1] * self.m
        used = set()
        for j in range(self.m):
            fits = [i for i in self._available_idx if not cap_hit[i][j]]
            cand = [i for i in fits if i not in used] or fits or self._available_idx
            if not cand:
                continue
            i = self._rng.choice(cand)
            assign[j] = i
            used.add(i)
        return assign

    def _sa_neighbor(self, assign, tables):
        """Move: swap two route assignments, reassign one route to an available
        vehicle, or drop/add a route's assignment entirely.

        The drop/add moves exist so SA can actually reach a partial-coverage
        solution — without them, every reachable state has every route
        assigned to exactly one vehicle, which makes a hard carbon-budget cap
        tighter than the cheapest full-coverage total unsatisfiable no matter
        how many iterations run (a structural search-space gap, not a tuning
        one). They're always available, not just when a cap is configured,
        since "leave a route unassigned" is already a legal, scored state."""
        cap_hit = tables[3]
        rng = self._rng
        new = list(assign)
        used = set(i for i in new if i >= 0)
        unused_avail = [i for i in self._available_idx if i not in used]
        assigned_routes = [j for j, i in enumerate(new) if i >= 0]
        unassigned_routes = [j for j, i in enumerate(new) if i < 0]

        roll = rng.random()
        if roll < 0.15 and assigned_routes:
            new[rng.choice(assigned_routes)] = -1
        elif roll < 0.30 and unassigned_routes and (unused_avail or self._available_idx):
            j = rng.choice(unassigned_routes)
            cand = [i for i in unused_avail if not cap_hit[i][j]] or unused_avail or self._available_idx
            new[j] = rng.choice(cand)
        elif self.m >= 2 and len(assigned_routes) >= 2 and (not unused_avail or roll < 0.65):
            j1, j2 = rng.sample(assigned_routes, 2)
            new[j1], new[j2] = new[j2], new[j1]
        elif assigned_routes:
            j = rng.choice(assigned_routes)
            cand = [i for i in unused_avail if not cap_hit[i][j]] or unused_avail or self._available_idx
            new[j] = rng.choice(cand)
        return new

    def _assign_to_matrix(self, assign) -> np.ndarray:
        matrix = np.zeros((self.n, self.m))
        for j, i in enumerate(assign):
            if i >= 0:
                matrix[i, j] = 1
        return matrix

    def solve_simulated_annealing(self) -> AssignmentResult:
        start = time.time()
        tables = self._sa_tables()
        current = self._sa_start(tables)
        current_score = self._sa_score(current, tables)
        best, best_score = current, current_score

        temp = self.config.initial_temp
        # Previously temperature hit min_temp after ~2,760 steps at the default
        # cooling_rate, so max_iterations (20,000) never applied. Use whichever
        # schedule is slower so the full iteration budget is actually searched.
        schedule_rate = (self.config.min_temp / self.config.initial_temp) ** (
            1.0 / max(1, self.config.max_iterations)
        )
        cooling_rate = max(self.config.cooling_rate, schedule_rate)
        iteration = 0
        while temp > self.config.min_temp and iteration < self.config.max_iterations:
            candidate = self._sa_neighbor(current, tables)
            candidate_score = self._sa_score(candidate, tables)
            delta = candidate_score - current_score
            if delta < 0 or self._rng.random() < math.exp(-delta / temp):
                current, current_score = candidate, candidate_score
                if current_score < best_score:
                    best, best_score = current, current_score
            temp *= cooling_rate
            iteration += 1

        best_matrix = self._assign_to_matrix(best)
        best_eval = self._evaluate(best_matrix)
        return AssignmentResult(
            assignment_matrix=best_matrix,
            total_cost=best_eval["total"],
            base_cost=best_eval["base"],
            imbalance_penalty=best_eval["imbalance"],
            constraint_penalty=best_eval["constraint_penalty"],
            constraint_violations=best_eval["violations"],
            runtime_seconds=time.time() - start,
            method="simulated_annealing",
            iterations=iteration,
        )

    # ---- Classical baseline ------------------------------------------

    def solve_classical_baseline(self) -> AssignmentResult:
        start = time.time()
        result = self._solve_milp() if PULP_AVAILABLE else self._solve_hungarian()
        result.runtime_seconds = time.time() - start
        return result

    def _solve_milp(self) -> AssignmentResult:
        prob = pulp.LpProblem("GreenFleet_Assignment", pulp.LpMinimize)
        x = {
            (i, j): pulp.LpVariable(f"x_{i}_{j}", cat="Binary")
            for i in range(self.n)
            for j in range(self.m)
        }

        # Coverage is soft: each route is served at most once, and every
        # unserved route costs constraint_penalty. With "== 1" the model was
        # infeasible whenever routes outnumbered usable vehicles or a carbon
        # cap could not cover every route, and the solver status was never
        # checked, so leftover variable values were read as a solution.
        prob += pulp.lpSum(
            x[i, j] * self.cost_matrix[i, j] for i in range(self.n) for j in range(self.m)
        ) + pulp.lpSum(
            self.config.constraint_penalty * (1 - pulp.lpSum(x[i, j] for i in range(self.n)))
            for j in range(self.m)
        )

        for j in range(self.m):
            prob += pulp.lpSum(x[i, j] for i in range(self.n)) <= 1

        # each vehicle serves at most one route (hard constraint; one-to-one assignment)
        for i in range(self.n):
            prob += pulp.lpSum(x[i, j] for j in range(self.m)) <= 1

        # unavailable vehicles get zero assignments (hard constraint)
        for i, v in enumerate(self.vehicles):
            if not v.available:
                for j in range(self.m):
                    prob += x[i, j] == 0

        # capacity constraint: vehicle cannot serve route if max_payload_kg < required_payload_kg
        for i, v in enumerate(self.vehicles):
            for j, r in enumerate(self.routes):
                if v.max_payload_kg < r.required_payload_kg:
                    prob += x[i, j] == 0

        # optional hard carbon budget constraint: total assigned CO2 must not exceed budget
        if self.config.enforce_carbon_hard_cap and self.config.carbon_budget_kg is not None:
            prob += pulp.lpSum(
                x[i, j] * self.co2_matrix[i, j] for i in range(self.n) for j in range(self.m)
            ) <= self.config.carbon_budget_kg

        # Prefer the CBC binary bundled with PuLP; COIN_CMD only works when
        # cbc is on PATH, which made the exact solver silently never run.
        solver = None
        for factory in (getattr(pulp, "PULP_CBC_CMD", None), getattr(pulp, "COIN_CMD", None)):
            if factory is None:
                continue
            try:
                candidate = factory(msg=0)
                if candidate.available():
                    solver = candidate
                    break
            except Exception:
                continue
        if solver is None:
            logger.warning("No MILP solver available; using Hungarian fallback.")
            return self._solve_hungarian()

        try:
            prob.solve(solver)
        except Exception as exc:
            logger.warning("MILP solve failed (%s); using Hungarian fallback.", exc)
            return self._solve_hungarian()

        status = pulp.LpStatus.get(prob.status, str(prob.status))
        if status != "Optimal":
            logger.warning("MILP returned status %s; using Hungarian fallback.", status)
            return self._solve_hungarian()

        matrix = np.zeros((self.n, self.m))
        for i in range(self.n):
            for j in range(self.m):
                val = pulp.value(x[i, j])
                if val and val > 0.5:
                    matrix[i, j] = 1

        ev = self._evaluate(matrix)
        return AssignmentResult(
            assignment_matrix=matrix,
            total_cost=ev["total"],
            base_cost=ev["base"],
            imbalance_penalty=ev["imbalance"],
            constraint_penalty=ev["constraint_penalty"],
            constraint_violations=ev["violations"],
            runtime_seconds=0.0,
            method="classical_milp",
        )

    def _solve_hungarian(self) -> AssignmentResult:
        """Fallback when PuLP isn't installed / CBC binary is missing.

        Uses scipy's linear_sum_assignment (Hungarian algorithm) with a
        1e9 penalty cost for constraint violations.  After assignment, any
        pair whose cost was a penalty value (≥ 1e6) is *dropped* so the
        returned matrix only contains feasible assignments."""
        from scipy.optimize import linear_sum_assignment

        PENALTY = 1e9
        cost = self.cost_matrix.copy()
        for i, v in enumerate(self.vehicles):
            if not v.available:
                cost[i, :] = PENALTY
            for j, r in enumerate(self.routes):
                if v.max_payload_kg < r.required_payload_kg:
                    cost[i, j] = PENALTY

        row_idx, col_idx = linear_sum_assignment(cost)
        matrix = np.zeros((self.n, self.m))
        for i, j in zip(row_idx, col_idx):
            # Only keep the assignment if it isn't a penalty slot
            if cost[i, j] < 1e6:
                matrix[i, j] = 1

        # The Hungarian algorithm cannot express a global CO2 budget. When a
        # hard cap is set, drop the highest-emitting assignments until the plan
        # fits, rather than returning a plan that breaks the cap.
        if self.config.enforce_carbon_hard_cap and self.config.carbon_budget_kg is not None:
            budget = self.config.carbon_budget_kg
            while float(np.sum(matrix * self.co2_matrix)) > budget + 1e-6:
                assigned = np.argwhere(matrix == 1)
                if len(assigned) == 0:
                    break
                worst = max(assigned, key=lambda ij: self.co2_matrix[ij[0], ij[1]])
                matrix[worst[0], worst[1]] = 0

        ev = self._evaluate(matrix)
        return AssignmentResult(
            assignment_matrix=matrix,
            total_cost=ev["total"],
            base_cost=ev["base"],
            imbalance_penalty=ev["imbalance"],
            constraint_penalty=ev["constraint_penalty"],
            constraint_violations=ev["violations"],
            runtime_seconds=0.0,
            method="classical_hungarian",
        )

    # ---- Comparison entry point ---------------------------------------

    def compare(self) -> Dict[str, AssignmentResult]:
        """Runs both solvers so they can be benchmarked head-to-head."""
        return {
            "quantum_inspired": self.solve_simulated_annealing(),
            "classical_baseline": self.solve_classical_baseline(),
        }

    # ---- Verification ---------------------------------------------------

    def verify_solution(self, result: AssignmentResult) -> Dict[str, object]:
        """
        Runs the full sanity/constraint checklist against a result, regardless
        of which solver produced it, so both can be graded identically:

          - shape_correct / is_binary          — not nonsense
          - every_route_assigned                — every route gets its required assignment
          - no_double_booking                    — no vehicle assigned more than one route
          - no_unavailable_vehicles_used          — unavailable vehicles aren't selected
          - no_capacity_violations                — assigned vehicle can actually serve the route
          - no_nan_or_negative_cost / cost_in_sane_bounds — solution isn't nonsense
        """
        matrix = result.assignment_matrix
        checks: Dict[str, object] = {}

        checks["shape_correct"] = matrix.shape == (self.n, self.m)
        checks["is_binary"] = bool(np.all((matrix == 0) | (matrix == 1)))

        route_sums = matrix.sum(axis=0)
        checks["every_route_assigned"] = bool(np.all(route_sums == 1))
        unassigned = [self.routes[j].route_id for j, s in enumerate(route_sums) if s == 0]
        overassigned = [self.routes[j].route_id for j, s in enumerate(route_sums) if s > 1]

        vehicle_loads = matrix.sum(axis=1)
        double_booked = [
            v.vehicle_id for i, v in enumerate(self.vehicles) if vehicle_loads[i] > 1
        ]
        checks["no_double_booking"] = len(double_booked) == 0

        unavailable_used = [
            v.vehicle_id for i, v in enumerate(self.vehicles)
            if not v.available and vehicle_loads[i] > 0
        ]
        checks["no_unavailable_vehicles_used"] = len(unavailable_used) == 0

        capacity_violations = []
        for i, v in enumerate(self.vehicles):
            for j, r in enumerate(self.routes):
                if matrix[i, j] == 1 and v.max_payload_kg < r.required_payload_kg:
                    capacity_violations.append((v.vehicle_id, r.route_id))
        checks["no_capacity_violations"] = len(capacity_violations) == 0

        checks["no_nan_or_negative_cost"] = bool(
            not math.isnan(result.total_cost) and result.total_cost >= 0
        )
        # "sane bounds": cost shouldn't be anywhere near the hard-penalty magnitude
        checks["cost_in_sane_bounds"] = bool(result.total_cost < self.config.constraint_penalty)

        total_co2 = float(np.sum(matrix * self.co2_matrix))
        if self.config.enforce_carbon_hard_cap and self.config.carbon_budget_kg is not None:
            checks["within_carbon_budget"] = bool(total_co2 <= self.config.carbon_budget_kg + 1e-6)
        else:
            checks["within_carbon_budget"] = True  # no hard cap configured, nothing to violate

        checks["all_constraints_satisfied"] = bool(
            checks["no_double_booking"]
            and checks["no_unavailable_vehicles_used"]
            and checks["no_capacity_violations"]
            and checks["within_carbon_budget"]
        )

        # A partial assignment (fewer vehicles than routes) is acceptable —
        # only flag as invalid if hard constraints are violated.
        checks["is_valid"] = bool(
            checks["shape_correct"]
            and checks["is_binary"]
            and checks["no_double_booking"]
            and checks["no_unavailable_vehicles_used"]
            and checks["no_capacity_violations"]
            and checks["within_carbon_budget"]
            and checks["no_nan_or_negative_cost"]
        )

        checks["details"] = {
            "unassigned_routes": unassigned,
            "overassigned_routes": overassigned,
            "vehicles_double_booked": double_booked,
            "unavailable_vehicles_used": unavailable_used,
            "capacity_violations": capacity_violations,
            "total_co2_kg": round(total_co2, 2),
            "carbon_budget_kg": self.config.carbon_budget_kg,
        }
        return checks

    def to_assignment_list(self, result: AssignmentResult) -> List[Dict[str, object]]:
        """Turns the matrix into the locked Assignment output contract extended with uncertainty fields:
        [{"vehicle_id", "route_id", "predicted_fuel_l", "fuel_lower_l", "fuel_upper_l", "uncertainty_l", "risk_adjusted_fuel_l", "status"}, ...].
        `predicted_fuel_l` is pulled from the Prediction lookup for the
        chosen pair, not recomputed."""
        pairs = []
        rows, cols = np.where(result.assignment_matrix == 1)
        for i, j in zip(rows, cols):
            vehicle = self.vehicles[i]
            route = self.routes[j]
            pred = self._prediction_lookup.get((vehicle.vehicle_id, route.route_id))
            
            risk_fuel = pred.risk_adjusted_fuel_l if pred else None
            if pred and pred.uncertainty_l is not None:
                risk_fuel = round(pred.predicted_fuel_l + (self.config.risk_aversion_lambda * pred.uncertainty_l), 2)

            pairs.append({
                "vehicle_id": vehicle.vehicle_id,
                "route_id": route.route_id,
                "predicted_fuel_l": pred.predicted_fuel_l if pred else None,
                "fuel_lower_l": pred.fuel_lower_l if pred else None,
                "fuel_upper_l": pred.fuel_upper_l if pred else None,
                "uncertainty_l": pred.uncertainty_l if pred else None,
                "uncertainty_pct": pred.uncertainty_pct if pred else None,
                "risk_adjusted_fuel_l": risk_fuel,
                "status": "assigned",
            })
        return pairs

