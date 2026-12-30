"""Pure helpers for previewing work-center width allocation."""

import math
from decimal import Decimal, ROUND_HALF_UP


def _non_negative(value):
    try:
        return max(float(value or 0.0), 0.0)
    except (TypeError, ValueError):
        return 0.0


def compute_width_capacity(*, useful_width_cm, allocations=()):
    """Return occupied, available and utilization values for a width layout.

    Each allocation is a mapping containing ``width_cm`` and ``lanes``. This
    intentionally models only physical width; production compatibility and
    shift duration belong to later planning phases.
    """
    useful_width = _non_negative(useful_width_cm)
    occupied_width = sum(
        _non_negative(allocation.get("width_cm"))
        * max(int(_non_negative(allocation.get("lanes"))), 0)
        for allocation in allocations
    )
    free_width = max(useful_width - occupied_width, 0.0)
    excess_width = max(occupied_width - useful_width, 0.0)
    utilization = (
        occupied_width / useful_width * 100.0 if useful_width > 0 else 0.0
    )
    return {
        "useful_width_cm": useful_width,
        "occupied_width_cm": occupied_width,
        "free_width_cm": free_width,
        "excess_width_cm": excess_width,
        "utilization_percentage": utilization,
        "over_capacity": excess_width > 0,
    }


def compute_reprocess_results(
    *,
    fixed_trim_width_cm,
    free_width_cm,
    grammage_g_m2,
    meters_per_roll,
    roll_quantity,
):
    """Build the estimated reprocess outputs for one width layout.

    The fixed trim is physically collected on both sides of the shaft, so it
    is represented as two independent result lines.  The unused useful width
    is a third result when there is any space left.  Quantities are expressed
    in kilograms using the fabric area and the common grammage selected on the
    capacity proposal.
    """
    fixed_trim = _non_negative(fixed_trim_width_cm)
    free_width = _non_negative(free_width_cm)
    grammage = _non_negative(grammage_g_m2)
    meters = _non_negative(meters_per_roll)
    rolls = _non_negative(roll_quantity)

    def _result(result_type, label, width_cm):
        weight_kg = grammage * width_cm * meters * rolls / 100000.0
        return {
            "result_type": result_type,
            "label": label,
            "width_cm": width_cm,
            "roll_quantity": rolls,
            "meters_per_roll": meters,
            "grammage_g_m2": grammage,
            "estimated_weight_kg": weight_kg,
        }

    results = []
    if fixed_trim:
        side_width = fixed_trim / 2.0
        results.extend(
            (
                _result("fixed_left", "Refile fijo izquierdo", side_width),
                _result("fixed_right", "Refile fijo derecho", side_width),
            )
        )
    if free_width:
        results.append(_result("free", "Ancho útil sobrante", free_width))
    return results


def shaft_runs(roll_quantities, lanes):
    """Estimate runs from the busiest order and its rolls per run."""
    return max(
        (
            math.ceil(_non_negative(quantity) / max(int(bands), 1))
            for quantity, bands in zip(roll_quantities, lanes)
        ),
        default=0,
    )


def capacity_consumption_weights(widths, lanes, *, by_weight, reprocess_width):
    """Fabric shares follow the shaft layout; discrete materials follow bands."""
    if by_weight:
        return list(widths) + [reprocess_width]
    return list(lanes) + [0.0]


def maximum_lanes(*, useful_width_cm, product_width_cm):
    """Return how many equal-width product lanes fit in the useful width."""
    useful_width = _non_negative(useful_width_cm)
    product_width = _non_negative(product_width_cm)
    return int(math.floor(useful_width / product_width)) if product_width else 0


def has_required_attribute_values(product_value_ids, required_value_ids):
    """Return whether a variant contains every required attribute value."""
    product_values = set(product_value_ids or ())
    required_values = set(required_value_ids or ())
    return bool(required_values) and required_values.issubset(product_values)


def prorate_quantity(total_quantity, weights, *, rounding=None):
    """Split a quantity, optionally in multiples of the unit's rounding."""
    total = _non_negative(total_quantity)
    normalized_weights = [_non_negative(weight) for weight in weights]
    weight_total = sum(normalized_weights)
    if not normalized_weights:
        return []
    if not weight_total:
        return [0.0] * len(normalized_weights)

    if rounding:
        step = Decimal(str(rounding))
        units = (Decimal(str(total)) / step).to_integral_value(rounding=ROUND_HALF_UP)
        decimal_weights = [Decimal(str(weight)) for weight in normalized_weights]
        decimal_total = sum(decimal_weights)
        exact_shares = [units * weight / decimal_total for weight in decimal_weights]
        whole_shares = [int(share) for share in exact_shares]
        by_remainder = sorted(
            range(len(exact_shares)),
            key=lambda index: exact_shares[index] - whole_shares[index],
            reverse=True,
        )
        for index in by_remainder[: int(units) - sum(whole_shares)]:
            whole_shares[index] += 1
        return [float(share * step) for share in whole_shares]

    result = []
    remaining = total
    last_recipient = max(index for index, weight in enumerate(normalized_weights) if weight)
    for index, weight in enumerate(normalized_weights):
        quantity = (
            remaining
            if index == last_recipient
            else total * weight / weight_total
        )
        result.append(quantity)
        remaining -= quantity
    return result


def compute_quantity_allocation(
    *,
    available_quantity,
    quantity_to_process=0.0,
    allocation_percentage=100.0,
):
    """Return a transparent quantity split for one manufacturing order.

    ``quantity_to_process`` is authoritative when it is greater than zero.
    The percentage remains as a convenient fallback for simulations created
    before the executable quantity field existed.
    """
    available = _non_negative(available_quantity)
    requested = _non_negative(quantity_to_process)
    if not requested:
        percentage = _non_negative(allocation_percentage)
        requested = available * percentage / 100.0
    percentage = requested / available * 100.0 if available else 0.0
    return {
        "available_quantity": available,
        "quantity_to_process": requested,
        "remaining_quantity": max(available - requested, 0.0),
        "allocation_percentage": percentage,
        "is_partial": 0.0 < requested < available,
        "overallocated": requested > available,
    }
