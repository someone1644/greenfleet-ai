"""
GreenFleet AI — Optimisation entry point
=========================================

Owner: Person 3 (Quantum Optimisation)
File:  backend/app/core/optimizer.py

Success condition: given predicted vehicle-route fuel values, produce valid
vehicle-route assignments.

This is the single function the rest of the team should call — it hides the
solver choice (Simulated Annealing vs. exact MILP/Hungarian, both in
`quantum_optimizer.py`) and the verification step behind one call, so
callers never need to know about `QuantumInspiredOptimizer` internals.
"""

from __future__ import annotations

import logging
from typing import Dict, List, Optional

from .quantum_optimizer import (
    AssignmentResult,
    OptimizationConfig,
    Prediction,
    QuantumInspiredOptimizer,
    Route,
    Vehicle,
)

logger = logging.getLogger(__name__)


def optimize_routes_detailed(
    vehicles: List[Vehicle],
    routes: List[Route],
    predictions: List[Prediction],
    config: Optional[OptimizationConfig] = None,
    method: str = "quantum_inspired",
) -> Dict[str, object]:
    """Like `optimize_routes`, but also returns the verification checks and
    the solver that actually produced the result:
    {"assignments": [...], "verification": {...}, "method": str}."""
    optimizer = QuantumInspiredOptimizer(vehicles, routes, predictions, config)

    result: AssignmentResult
    if method == "quantum_inspired":
        result = optimizer.solve_simulated_annealing()
        verification = optimizer.verify_solution(result)
        if not verification["is_valid"]:
            result = optimizer.solve_classical_baseline()
    elif method in ("classical_baseline", "milp"):
        result = optimizer.solve_classical_baseline()
    elif method == "hungarian":
        result = optimizer._solve_hungarian()
    elif method == "simulated_annealing":
        result = optimizer.solve_simulated_annealing()
    else:
        raise ValueError(f"Unknown method: {method!r}")

    verification = optimizer.verify_solution(result)
    if not verification["is_valid"]:
        logger.warning(
            "Optimizer returned a solution that breaks a hard constraint (%s): %s",
            result.method,
            verification["details"],
        )
    elif not verification["every_route_assigned"]:
        logger.info(
            "Optimizer left routes unassigned (%s): %s",
            result.method,
            verification["details"]["unassigned_routes"],
        )

    return {
        "assignments": optimizer.to_assignment_list(result),
        "verification": verification,
        "method": result.method,
    }


def optimize_routes(
    vehicles: List[Vehicle],
    routes: List[Route],
    predictions: List[Prediction],
    config: Optional[OptimizationConfig] = None,
    method: str = "quantum_inspired",
) -> List[Dict[str, object]]:
    """
    Given predicted vehicle-route fuel values, produce valid vehicle-route
    assignments: [{"vehicle_id", "route_id", "predicted_fuel_l", "status"}, ...].

    Routes that cannot be served (more routes than usable vehicles, or a hard
    carbon cap) are left out of the list. Use `optimize_routes_detailed` to
    get the verification checks and the solver actually used.
    """
    return optimize_routes_detailed(vehicles, routes, predictions, config, method)["assignments"]
