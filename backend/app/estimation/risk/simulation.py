"""Deterministic Decimal Monte Carlo aggregation for package and shared risk."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Context, Decimal, DecimalException, InvalidOperation, ROUND_HALF_EVEN, localcontext
from typing import Literal

from app.estimation.engine.errors import EstimationError
from app.estimation.risk.catalog_loader import RiskPolicy
from app.estimation.risk.schemas import PackageUncertainty, RiskModelInput

SIMULATION_CONTEXT = Context(prec=50, rounding=ROUND_HALF_EVEN)
MASK64 = 2**64 - 1
TWO65 = Decimal(2**65)
ZERO = Decimal(0)
ONE = Decimal(1)
PERCENTILES = (50, 70, 80)


def _invalid(message: str) -> EstimationError:
    return EstimationError(message, status="needs_review")


def _decimal(value: Decimal | str | int, label: str) -> Decimal:
    if isinstance(value, float):
        raise _invalid(f"{label} is an ambiguous binary float; use an explicit Decimal")
    if isinstance(value, bool) or not isinstance(value, (Decimal, str, int)):
        raise _invalid(f"{label} must be an explicit decimal")
    try:
        result = value if isinstance(value, Decimal) else Decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise _invalid(f"{label} must be a decimal") from exc
    if not result.is_finite():
        raise _invalid(f"{label} must be finite")
    return result


class SplitMix64:
    """The 64-bit SplitMix generator, with open-interval midpoint uniforms."""

    def __init__(self, seed: int):
        if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= MASK64:
            raise _invalid("SplitMix64 seed must be an unsigned 64-bit integer")
        self.state = seed

    def next_uint64(self) -> int:
        self.state = (self.state + 0x9E3779B97F4A7C15) & MASK64
        value = self.state
        value = ((value ^ (value >> 30)) * 0xBF58476D1CE4E5B9) & MASK64
        value = ((value ^ (value >> 27)) * 0x94D049BB133111EB) & MASK64
        return value ^ (value >> 31)

    def next(self) -> int:
        return self.next_uint64()

    def uniform(self) -> Decimal:
        with localcontext(SIMULATION_CONTEXT):
            return Decimal(2 * self.next_uint64() + 1) / TWO65


def inverse_normal_cdf(uniform: Decimal) -> Decimal:
    """Acklam's published inverse-standard-normal approximation in Decimal arithmetic."""
    with localcontext(SIMULATION_CONTEXT):
        try:
            probability = _decimal(uniform, "normal uniform")
        except EstimationError as exc:
            raise _invalid("normal uniform must be finite and strictly between zero and one") from exc
        if not ZERO < probability < ONE:
            raise _invalid("normal uniform must be strictly between zero and one")
        a = tuple(Decimal(value) for value in (
            "-3.969683028665376e+01", "2.209460984245205e+02", "-2.759285104469687e+02",
            "1.383577518672690e+02", "-3.066479806614716e+01", "2.506628277459239e+00",
        ))
        b = tuple(Decimal(value) for value in (
            "-5.447609879822406e+01", "1.615858368580409e+02", "-1.556989798598866e+02",
            "6.680131188771972e+01", "-1.328068155288572e+01",
        ))
        c = tuple(Decimal(value) for value in (
            "-7.784894002430293e-03", "-3.223964580411365e-01", "-2.400758277161838e+00",
            "-2.549732539343734e+00", "4.374664141464968e+00", "2.938163982698783e+00",
        ))
        d = tuple(Decimal(value) for value in (
            "7.784695709041462e-03", "3.224671290700398e-01", "2.445134137142996e+00",
            "3.754408661907416e+00",
        ))
        try:
            lower = Decimal("0.02425")
            if probability < lower:
                q = (-2 * probability.ln()).sqrt()
                result = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
                    (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1
                )
            elif probability > 1 - lower:
                q = (-2 * (1 - probability).ln()).sqrt()
                result = -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
                    (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1
                )
            else:
                q = probability - Decimal("0.5")
                r = q * q
                result = (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
                    ((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1
                )
        except DecimalException as exc:
            raise _invalid("inverse-normal arithmetic is outside the supported decimal range") from exc
        if not result.is_finite():
            raise _invalid("inverse-normal arithmetic produced a nonfinite result")
        return +result


def quantile(sorted_values: list[Decimal], percentile: int | Decimal) -> Decimal:
    """sorted_linear.v1: linear interpolation at (n - 1) * percentile / 100."""
    if not sorted_values:
        raise _invalid("quantile requires at least one sample")
    with localcontext(SIMULATION_CONTEXT):
        probability = _decimal(percentile, "quantile percentile")
        if not ZERO <= probability <= Decimal(100):
            raise _invalid("quantile percentile must be between zero and one hundred")
        position = Decimal(len(sorted_values) - 1) * probability / Decimal(100)
        lower = int(position)
        upper = min(lower + 1, len(sorted_values) - 1)
        fraction = position - lower
        return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * fraction


def _split_sigmas(p10: Decimal, p90: Decimal) -> tuple[Decimal, Decimal]:
    z90 = inverse_normal_cdf(Decimal("0.9"))
    return -p10.ln() / z90, p90.ln() / z90


def _split_multiplier(normal: Decimal, down_sigma: Decimal, up_sigma: Decimal) -> Decimal:
    return (normal * (up_sigma if normal >= 0 else down_sigma)).exp()


def split_lognormal_multiplier(normal: Decimal, p10: Decimal, p90: Decimal) -> Decimal:
    with localcontext(SIMULATION_CONTEXT):
        z = _decimal(normal, "split-lognormal normal")
        low = _decimal(p10, "split-lognormal P10")
        high = _decimal(p90, "split-lognormal P90")
        if not ZERO < low < ONE < high:
            raise _invalid("split-lognormal requires 0 < P10 < 1 < P90")
        try:
            down, up = _split_sigmas(low, high)
            result = _split_multiplier(z, down, up)
        except DecimalException as exc:
            raise _invalid("split-lognormal arithmetic is outside the supported decimal range") from exc
        if not result.is_finite():
            raise _invalid("split-lognormal arithmetic produced a nonfinite multiplier")
        return result


def triangular_inverse_cdf(uniform: Decimal, low: Decimal, mode: Decimal, high: Decimal) -> Decimal:
    with localcontext(SIMULATION_CONTEXT):
        probability = _decimal(uniform, "triangular uniform")
        lower = _decimal(low, "triangular low")
        modal = _decimal(mode, "triangular mode")
        upper = _decimal(high, "triangular high")
        if not ZERO <= probability <= ONE:
            raise _invalid("triangular uniform must be between zero and one")
        if not ZERO <= lower <= modal <= upper:
            raise _invalid("triangular impact must satisfy 0 <= low <= mode <= high")
        if lower == upper:
            return lower
        try:
            width = upper - lower
            threshold = (modal - lower) / width
            if probability < threshold:
                result = lower + (probability * width * (modal - lower)).sqrt()
            else:
                result = upper - ((1 - probability) * width * (upper - modal)).sqrt()
        except DecimalException as exc:
            raise _invalid("triangular arithmetic is outside the supported decimal range") from exc
        return +result


@dataclass(frozen=True)
class SimulationResult:
    line_samples: dict[str, list[Decimal]]
    total_samples: list[Decimal]
    totals: dict[int, Decimal]
    allocation_weights: dict[str, Decimal]
    batch_statistics: dict[int, dict[str, list[Decimal] | Decimal]]
    converged: bool
    algorithm: str
    trials: int
    seed: int
    use_status: Literal["committed", "scenario_only"] = "committed"
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class _PackageSampler:
    base: Decimal
    uncertainty: PackageUncertainty
    down_sigma: Decimal = ZERO
    up_sigma: Decimal = ZERO
    independent_scale: Decimal = ONE


def _validate_inputs(
    base_by_line: dict[str, Decimal], line_package: dict[str, str], model: RiskModelInput, policy: RiskPolicy,
) -> tuple[int, int, list[str], dict[str, Decimal]]:
    if policy.algorithm != "splitmix64-acklam-v1":
        raise _invalid(f"unsupported Monte Carlo algorithm: {policy.algorithm}")
    if policy.quantile_rule != "sorted_linear.v1":
        raise _invalid(f"unsupported Monte Carlo quantile rule: {policy.quantile_rule}")
    if policy.convergence_rule != "ten_batch_relative_spread.v1":
        raise _invalid(f"unsupported Monte Carlo convergence rule: {policy.convergence_rule}")
    if policy.allocation_rule != "variance_contribution.v1":
        raise _invalid(f"unsupported Monte Carlo allocation rule: {policy.allocation_rule}")
    trials = policy.default_trials if model.trials is None else model.trials
    if isinstance(trials, bool) or not isinstance(trials, int) or trials <= 0 or trials > policy.max_trials:
        raise _invalid(f"Monte Carlo trials must be between 1 and {policy.max_trials}")
    if trials % policy.convergence_batches:
        raise _invalid(f"Monte Carlo trials must be divisible by {policy.convergence_batches}")
    seed = 0 if model.seed is None else model.seed
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= MASK64:
        raise _invalid("Monte Carlo seed must be an unsigned 64-bit integer")
    lines = sorted(base_by_line)
    if not lines or set(line_package) != set(lines):
        raise _invalid("line_package must map every base line exactly once")
    model_packages = {entry.package_id for entry in model.packages}
    line_packages = set(line_package.values())
    if model_packages != line_packages:
        missing = sorted(line_packages - model_packages)
        unknown = sorted(model_packages - line_packages)
        detail = []
        if missing:
            detail.append("missing package uncertainty: " + ", ".join(missing))
        if unknown:
            detail.append("unknown package uncertainty: " + ", ".join(unknown))
        raise _invalid("; ".join(detail))
    package_bases: dict[str, Decimal] = {}
    for line in lines:
        base = _decimal(base_by_line[line], f"base hours for {line}")
        if base < 0:
            raise _invalid(f"base hours for {line} must be nonnegative")
        package = line_package[line]
        package_bases[package] = package_bases.get(package, ZERO) + base
    if any(base <= 0 for base in package_bases.values()):
        raise _invalid("every simulated package must have positive adjusted base hours")
    return trials, seed, lines, package_bases


def _samplers(model: RiskModelInput, package_bases: dict[str, Decimal]) -> dict[str, _PackageSampler]:
    samplers = {}
    for uncertainty in sorted(model.packages, key=lambda entry: entry.package_id):
        if uncertainty.distribution == "point_mass":
            samplers[uncertainty.package_id] = _PackageSampler(package_bases[uncertainty.package_id], uncertainty)
            continue
        assert uncertainty.p10 is not None and uncertainty.p90 is not None
        down, up = _split_sigmas(uncertainty.p10, uncertainty.p90)
        independent_scale = (ONE - uncertainty.loading * uncertainty.loading).sqrt()
        samplers[uncertainty.package_id] = _PackageSampler(
            package_bases[uncertainty.package_id], uncertainty, down, up, independent_scale,
        )
    return samplers


def _simulate_trials(
    base_by_line: dict[str, Decimal], line_package: dict[str, str], model: RiskModelInput, trials: int, seed: int,
    package_bases: dict[str, Decimal],
) -> tuple[list[Decimal], dict[str, list[Decimal]]]:
    """Draw drivers, packages, then events; every event consumes occurrence and impact uniforms in that order."""
    lines = sorted(base_by_line)
    samplers = _samplers(model, package_bases)
    rng = SplitMix64(seed)
    driver_ids = sorted(entry.driver_id for entry in model.drivers)
    package_ids = sorted(samplers)
    events = sorted(model.events, key=lambda entry: entry.risk_id)
    line_samples = {line: [] for line in lines}
    total_samples = []
    for _ in range(trials):
        shared = {driver_id: inverse_normal_cdf(rng.uniform()) for driver_id in driver_ids}
        package_hours = {}
        for package_id in package_ids:
            sampler = samplers[package_id]
            uncertainty = sampler.uncertainty
            if uncertainty.distribution == "point_mass":
                package_hours[package_id] = sampler.base
                continue
            independent = inverse_normal_cdf(rng.uniform())
            shared_normal = shared[uncertainty.driver_id] if uncertainty.driver_id is not None else ZERO
            normal = uncertainty.loading * shared_normal + sampler.independent_scale * independent
            package_hours[package_id] = sampler.base * _split_multiplier(normal, sampler.down_sigma, sampler.up_sigma)
        for risk in events:
            occurs = rng.uniform() < risk.probability
            impact_uniform = rng.uniform()
            if not occurs or risk.overlap == "included_baseline":
                continue
            impact = triangular_inverse_cdf(impact_uniform, risk.low_hours, risk.mode_hours, risk.high_hours)
            for allocation in risk.allocations:
                package_hours[allocation.package_id] += impact * allocation.share
        for allowance in model.allowances:
            for allocation in allowance.allocations:
                package_hours[allocation.package_id] += allowance.hours * allocation.share
        trial_lines = {}
        for line in lines:
            package_id = line_package[line]
            value = package_hours[package_id] * base_by_line[line] / package_bases[package_id]
            trial_lines[line] = value
            line_samples[line].append(value)
        total_samples.append(sum((trial_lines[line] for line in lines), ZERO))
    return total_samples, line_samples


def _exact_shares(values: dict[str, Decimal], lines: list[str]) -> dict[str, Decimal]:
    result = {}
    running = ZERO
    for line in lines[:-1]:
        result[line] = values[line]
        running += values[line]
    result[lines[-1]] = ONE - running
    return result


def _allocation_weights(
    line_samples: dict[str, list[Decimal]], total_samples: list[Decimal], base_by_line: dict[str, Decimal],
) -> dict[str, Decimal]:
    lines = sorted(line_samples)
    count = len(total_samples)
    total_mean = sum(total_samples, ZERO) / count
    total_variance = sum(((value - total_mean) ** 2 for value in total_samples), ZERO) / count
    if total_variance == 0:
        base_total = sum(base_by_line.values(), ZERO)
        return _exact_shares({line: base_by_line[line] / base_total for line in lines}, lines)
    contributions = {}
    for line in lines:
        samples = line_samples[line]
        mean = sum(samples, ZERO) / count
        covariance_to_total = sum(
            ((sample - mean) * (total - total_mean) for sample, total in zip(samples, total_samples)), ZERO,
        ) / count
        contributions[line] = covariance_to_total / total_variance
    return _exact_shares(contributions, lines)


def _convergence_statistics(
    total_samples: list[Decimal], totals: dict[int, Decimal], policy: RiskPolicy,
) -> tuple[dict[int, dict[str, list[Decimal] | Decimal]], bool]:
    with localcontext(SIMULATION_CONTEXT):
        width = len(total_samples) // policy.convergence_batches
        batches = [total_samples[index * width:(index + 1) * width] for index in range(policy.convergence_batches)]
        statistics: dict[int, dict[str, list[Decimal] | Decimal]] = {}
        converged = True
        for percentile in PERCENTILES:
            batch_quantiles = [quantile(sorted(batch), percentile) for batch in batches]
            spread = max(batch_quantiles) - min(batch_quantiles)
            denominator = abs(totals[percentile])
            if denominator == 0:
                raise _invalid("convergence relative spread is undefined for a zero aggregate quantile")
            relative_spread = spread / denominator
            statistics[percentile] = {"batch_quantiles": batch_quantiles, "relative_spread": relative_spread}
            converged &= relative_spread <= policy.convergence_threshold
        return statistics, converged


def simulate(
    base_by_line: dict[str, Decimal], line_package: dict[str, str], model: RiskModelInput, policy: RiskPolicy,
) -> SimulationResult:
    """Simulate canonical trial/driver/package/event draws and aggregate from identical trial lines."""
    with localcontext(SIMULATION_CONTEXT):
        trials, seed, _, package_bases = _validate_inputs(base_by_line, line_package, model, policy)
        try:
            total_samples, line_samples = _simulate_trials(base_by_line, line_package, model, trials, seed, package_bases)
            sorted_totals = sorted(total_samples)
            totals = {percentile: quantile(sorted_totals, percentile) for percentile in PERCENTILES}
            weights = _allocation_weights(line_samples, total_samples, base_by_line)
            statistics, converged = _convergence_statistics(total_samples, totals, policy)
        except DecimalException as exc:
            raise _invalid("Monte Carlo arithmetic is outside the supported decimal range") from exc
        warnings = tuple(
            f"unknown_risk_overlap:{risk.risk_id}" for risk in sorted(model.events, key=lambda entry: entry.risk_id)
            if risk.overlap == "unknown"
        )
        if not converged:
            warnings += ("simulation_not_converged",)
        return SimulationResult(
            line_samples=line_samples,
            total_samples=total_samples,
            totals=totals,
            allocation_weights=weights,
            batch_statistics=statistics,
            converged=converged,
            algorithm=policy.algorithm,
            trials=trials,
            seed=seed,
            use_status="scenario_only" if warnings else "committed",
            warnings=warnings,
        )
