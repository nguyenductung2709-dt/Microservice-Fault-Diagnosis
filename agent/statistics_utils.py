"""Case-level uncertainty for small evaluations.

Repeated runs of one case are correlated, so intervals resample cases, not runs:
each case contributes the mean of its runs. With a dozen cases these intervals
are wide; that width is the honest uncertainty.
"""

import random


def case_scores(rows, outcome):
    """Mean outcome per case for rows where outcome(row) is True/False (None rows are skipped)."""
    by_case = {}
    for row in rows:
        value = outcome(row)
        if value is not None:
            by_case.setdefault(row['case'], []).append(1.0 if value else 0.0)
    return {case: sum(values) / len(values) for case, values in by_case.items()}


def bootstrap_mean_ci(scores, samples=5000, seed=0, level=.95):
    """Mean of per-case scores with a percentile bootstrap interval over cases."""
    values = list(scores.values()) if isinstance(scores, dict) else list(scores)
    if not values:
        return None
    rng = random.Random(seed)
    means = sorted(sum(rng.choice(values) for _ in values) / len(values) for _ in range(samples))
    tail = (1 - level) / 2
    return {'mean': sum(values) / len(values), 'low': means[int(tail * samples)],
            'high': means[min(samples - 1, int((1 - tail) * samples))], 'cases': len(values)}


def paired_difference(first, second, samples=5000, seed=0, level=.95):
    """Mean per-case difference (first - second) over shared cases, with a bootstrap interval and win counts."""
    shared = sorted(set(first) & set(second))
    if not shared:
        return None
    differences = [first[case] - second[case] for case in shared]
    result = bootstrap_mean_ci(differences, samples, seed, level)
    result.update(first_better=sum(d > 0 for d in differences), second_better=sum(d < 0 for d in differences),
                  ties=sum(d == 0 for d in differences))
    return result
