"""Paired high/low point, variance, and joint interval evaluation."""
import numpy as np
from scipy.special import xlogy
from scipy.stats import chi2

from research.range_models import COVERAGE, FLOOR, QUANTILES


def coverage_tests(covered):
    misses = np.asarray(~covered, dtype=int)

    def likelihood(values, probability):
        hits = values.sum()
        return xlogy(hits, probability) + xlogy(len(values) - hits, 1 - probability)

    null = likelihood(misses, 1 - COVERAGE)
    fitted = likelihood(misses, misses.mean())
    prior, current = misses[:-1], misses[1:]
    transition_groups = [current[prior == state] for state in (0, 1)]
    independent = None
    if all(group.size for group in transition_groups):
        conditional = sum(likelihood(group, group.mean()) for group in transition_groups)
        independent = float(chi2.sf(max(0, 2 * (conditional - likelihood(current, current.mean()))), 1))
    return {"kupiec_p": float(chi2.sf(max(0, 2 * (fitted - null)), 1)),
            "christoffersen_independence_p": independent}


def loss_vectors(frame, baseline=False):
    prefix = "baseline" if baseline else "model"
    low = frame[f"{prefix}_interval_low"]
    high = frame[f"{prefix}_interval_high"]
    predicted_var = frame.baseline_variance if baseline else frame.sigma_forecast ** 2
    ratio = frame.actual_variance.clip(lower=FLOOR) / predicted_var.clip(lower=FLOOR)
    penalty = (2 / (1 - COVERAGE)) * ((low - frame.actual_low).clip(lower=0)
                                     + (frame.actual_high - high).clip(lower=0))
    values = {"qlike": ratio - np.log(ratio) - 1,
              "interval_score": (high - low + penalty) / frame.anchor,
              "mean_width": (high - low) / frame.anchor}
    for field in ("low", "high"):
        points = frame[f"baseline_{field}" if baseline else f"{field}_q50"]
        error = abs(points - frame[f"actual_{field}"])
        values[f"{field}_mae_points"] = error
        values[f"{field}_mae"] = error / frame.anchor
    return values, (frame.actual_low >= low) & (frame.actual_high <= high)


def evaluate(frame):
    if frame.empty:
        return {"sessions": 0, "gate": "insufficient_data"}
    base, base_covered = loss_vectors(frame, baseline=True)
    model, covered = loss_vectors(frame)
    size = len(frame)
    generator = np.random.default_rng(225)
    starts = generator.integers(0, size, size=(4000, (size + 9) // 10))
    indices = ((starts[:, :, None] + np.arange(10)) % size).reshape(4000, -1)[:, :size]
    improvement = {}
    for key in ("qlike", "interval_score", "high_mae", "low_mae"):
        difference = (base[key] - model[key]).to_numpy()
        improvement[key] = {
            "mean": float(difference.mean()),
            "ci95": np.quantile(difference[indices].mean(axis=1), [.025, .975]).tolist(),
        }
    stats = coverage_tests(covered)
    criteria = {
        "higher_point_accuracy": improvement["high_mae"]["mean"] > 0 and improvement["low_mae"]["mean"] > 0,
        "qlike_improved": improvement["qlike"]["ci95"][0] > 0,
        "interval_score_improved": improvement["interval_score"]["ci95"][0] > 0,
        "coverage_in_target": .77 <= covered.mean() <= .83,
        "kupiec_passed": stats["kupiec_p"] > .05,
    }
    pinball = {}
    for field in ("low", "high"):
        for q in QUANTILES:
            column = f"{field}_q{round(q * 100)}"
            if column not in frame:
                continue
            error = (frame[f"actual_{field}"] - frame[column]) / frame.anchor
            pinball[column] = float(np.maximum(q * error, (q - 1) * error).mean())
    actual_log_sigma = np.log(frame.actual_variance.clip(lower=FLOOR)) / 2
    residual = actual_log_sigma - np.log(frame.sigma_forecast)
    total = ((actual_log_sigma - actual_log_sigma.mean()) ** 2).sum()
    return {
        "sessions": size,
        "from": str(frame.index[0].date()), "through": str(frame.index[-1].date()),
        "model": {**{key: float(value.mean()) for key, value in model.items()},
                  "coverage": float(covered.mean()), "covered_count": int(covered.sum()),
                  **stats, "pinball": pinball,
                  "log_vol_r2": float(1 - (residual ** 2).sum() / total) if total else None},
        "baseline": {**{key: float(value.mean()) for key, value in base.items()},
                     "coverage": float(base_covered.mean()), "covered_count": int(base_covered.sum()),
                     **coverage_tests(base_covered)},
        "paired_improvement": improvement,
        "criteria": {key: bool(value) for key, value in criteria.items()},
        "gate": "passed" if all(criteria.values()) else "failed",
    }
