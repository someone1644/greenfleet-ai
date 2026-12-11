"""
GreenFleet AI - Trip operating cost
Single definition of a trip's operating cost, shared by the baseline
heuristic, the optimizer output and repricing, so all of them agree.
Kept free of other core imports to avoid circular imports.
"""

from typing import Optional

from backend.app.models.economics import FuelPricingConfig
from backend.app.models.vehicle import VehicleModel

from .config import settings

_DEFAULT_PRICING = FuelPricingConfig()


def assignment_operating_cost(
    vehicle: Optional[VehicleModel],
    distance_km: float,
    fuel_l: float,
    pricing: Optional[FuelPricingConfig] = None,
) -> float:
    """Operating cost of one trip in INR: fuel at the configured price for the
    vehicle's fuel type, plus the per-km non-fuel cost for its category."""
    cfg = pricing or _DEFAULT_PRICING
    fuel_type = vehicle.fuel_type if vehicle else "Diesel"
    v_type = vehicle.vehicle_type if vehicle else "Default"
    km_rate = settings.VEHICLE_TYPE_BASE_COST_PER_KM.get(
        v_type, settings.VEHICLE_TYPE_BASE_COST_PER_KM["Default"]
    )
    return round(fuel_l * cfg.get_price_for_fuel(fuel_type) + distance_km * km_rate, 2)
