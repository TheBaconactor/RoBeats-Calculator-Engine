"""Single-song priors for a line and the correction when a loadout supplies its actual gem gap."""

import numpy as np

from gear_optimizer.core.jit_setup import jit

from .loadouts import PRIMARY, _gem_gap, _plain_score

# Conditional logit coefficients, trained on the first 12 dev charts of score_reverse_benchmark
# (seed 20261106, one repeat, L2 penalty 10). Rows cover low, middle and high score / chart ceiling.
_WEIGHTS = np.array([
    [
        -0.5938744707364901, -0.4409119850842686, 0.06749883014918034, -0.04018719585601505, 0.05705370026330553,
        -0.8273992653948341, 0.0840485988281326, 0.021317108863877637, 0.0643347554103434, -0.04559659568764006,
        -0.10978210537297758, 0.1518377203619188, 0.0069019783120164045, -0.2659389527032865, 0.04132544699065739,
        0.07667406357310448, -0.11731814763372735, 0.13458680913424562, -0.21675099985536353, 0.047001314169429764,
        -0.12489642697556055, 0.04831437099344605, 0.10027398429264424, -0.17133299581940012, -0.41396469038818945,
        -0.04724826459170952, -0.031325860025415944, 0.1818471049388409, -0.2178506496222013, -0.1662628241594474,
        0.0495631295347559, -0.15382765451894095, 0.006830811783031529, -0.13140647351128307, 0.2726925462710009,
        0.018918200569341122, -0.13997840783596283, 0.08346256833446368, -0.08199352051366497, -0.08225046671766659,
    ],
    [
        -0.2783116962289828, -0.1950702169282975, -0.14392883753345262, -0.21908435444847812, 0.03757989245175906,
        -0.1824657104870695, 0.026644917111100785, -0.1928230365817077, -0.12735967048536842, -0.1281383051726508,
        -0.12318052303573103, -0.24195481971014135, -0.10006938132791514, -0.24614771616417105, -0.1459108878795789,
        -0.061256880197663746, -0.09946729909282435, 0.12147022479448201, -0.07439427346429688, 0.024392984699984188,
        -0.14361314550960694, -0.16121528025257414, 0.035238202766568465, -0.11161915423597453, -0.30886882944826916,
        -0.15512854271494175, -0.06800754533782535, 0.0913288107054669, -0.058225004085129504, -0.2159260643402763,
        0.03814651086815428, -0.03744415045957172, 0.05537621052038354, -0.03869432909444229, 0.04518414168439854,
        -0.33343125192489403, -0.09286479401340321, 0.07828154471621747, -0.10063094017221252, -0.07820352268751182,
    ],
    [
        -0.4325030520561952, -0.2980281733582177, -0.3760437090542595, -0.27795001715806084, -0.09900621582583267,
        -0.10167651451650098, -0.03135510723291729, -0.34775072391474404, -0.3258371058083759, -0.2680640360585802,
        -0.1859339229314341, -0.6345296427865049, -0.33234743201983824, -0.6035104360482607, -0.5750605139134202,
        -0.24167418215289418, 0.11250359812536026, 0.017133226192197905, 0.11252038620589254, 0.5507664787370782,
        -0.0801329968342665, 0.2279707060646803, -0.10713254970229426, 0.22894565094386662, -0.23895730256956382,
        0.051764597331231975, 0.011626887585340587, -0.004617546584044964, 0.0696987243911954, -0.08299961219586081,
        -0.07296643249563488, 0.033072034389208395, 0.03233499963438825, 0.029584959974439932, 0.22881881942209234,
        0.16631210456434511, 0.017020091989577758, -0.22312483690136475, -0.021631618719620996, 0.1278634554273405,
    ],
])


@jit()
def gap_cost(plays, gaps, greats):
    """A typical play near chart time or a planned run with very little room to improve gems."""
    return np.minimum(plays + (100.0 if greats else 200.0) * gaps, 1.0 + 1000.0 * gaps)


@jit()
def _moves(stats, gems, trial, tables, features):
    """How much moving 1, 2, 3 or 5 gems could improve this line, per gem in parts per thousand."""
    score = _plain_score(stats, *tables)
    total = fever_total = fever_best = improvements = 0.0
    for i, count in enumerate((1, 2, 3, 5)):
        best = 0.0
        for src in range(PRIMARY + 1):
            if src < PRIMARY and stats[src] < gems[src, src] * count:
                continue
            for dst in range(PRIMARY + 1):
                if src == dst:
                    continue
                for d in range(7):
                    trial[d] = stats[d] + count * (gems[dst, d] - gems[src, d])
                gain = _plain_score(trial, *tables) - score
                if gain > 0:
                    per_gem = gain * 1000.0 / score / count
                    best = max(best, per_gem)
                    total += np.log1p(per_gem) / 30.0
                    improvements += 0.05
                    if src >= 2:
                        fever_best = max(fever_best, per_gem)
                        fever_total += np.log1p(per_gem) / 20.0
        features[7 + i] = np.log1p(best)
    features[11], features[12], features[13], features[14] = total, np.log1p(fever_best), fever_total, improvements


@jit()
def line_costs(lines, gems, tables, plays, greats, power, height):
    """Walk the likeliest lines first. The offset keeps the fitted prior when a real gem gap replaces the estimate."""
    stats = np.empty(7, np.int64)
    trial = np.empty_like(stats)
    held = np.zeros(len(gems), np.int64)
    held[2 : PRIMARY + 1] = 1
    middle = min(max((height - 0.15) * 6.0, 0.0), 1.0)
    top = min(max((height - 0.5) * 4.0, 0.0), 1.0)
    weights = (1 - middle) * _WEIGHTS[0] + (middle - top) * _WEIGHTS[1] + top * _WEIGHTS[2]
    features = np.empty(len(weights))
    costs, offsets = np.empty(len(lines)), np.zeros(len(lines))
    for i, row in enumerate(lines):
        gap = 0.008  # Unknown Perfect Points without Gear Power.
        if row[7] >= 0:
            stats[0], stats[1:5] = row[7], row[1:5]
            stats[5], stats[6] = 0, row[5] - int(tables[3][row[7]])
            gap = _gem_gap(stats, gems, held, PRIMARY, trial, tables)
        initial = gap_cost(plays[i], gap, greats)
        costs[i] = initial
        if greats or power <= 0:
            continue
        color = (2.0 * stats[6] / power - 0.5) * 5.0
        features[0], features[1] = min(plays[i], 3.0), plays[i] > 0
        features[2], features[3] = np.log1p(initial), min(initial, 6.0) / 3.0
        features[4], features[5], features[6] = color, color * color, np.log1p(stats[6] / 50.0)
        _moves(stats, gems, trial, tables, features)
        for j in range(5):  # CM, FM, FT, FF, PP
            stat = stats[(j + 1) % 5]
            deviation = (stat - min(power / 55.0, 72.0)) / 25.0
            features[15 + j], features[20 + j] = deviation, deviation * deviation
            features[25 + j], features[30 + j] = abs(deviation), np.log1p(stat)
        features[35], features[36] = abs(stats[3] - stats[4]) / 20.0, abs(stats[1] - stats[2]) / 20.0
        features[37], features[38] = stats[0] < 60, 60 <= stats[0] <= 90
        features[39] = (max(stats[:5]) - min(stats[:5])) / 30.0
        costs[i] = 0.0
        for j in range(len(weights)):
            costs[i] -= features[j] * weights[j]
        offsets[i] = costs[i] - initial
    return costs, offsets, top if not greats and power > 0 else 1.0


def select_lines(costs: np.ndarray, changed: np.ndarray, updated: np.ndarray, penalty: float, limit: int) -> tuple[np.ndarray, np.ndarray]:
    """Stable prefix of ordered costs after updating distinct, ascending line indices.
    With D updates, the first K+D contain at least K unchanged lines unless the list ends.
    Only the changed lines beyond that prefix can still enter the top K."""
    stop = min(limit + len(changed), len(costs))
    split = np.searchsorted(changed, stop)
    candidates = np.concatenate((np.arange(stop), changed[split:]))
    final = costs[candidates] + penalty
    final[changed[:split]], final[stop:] = updated[:split], updated[split:]
    order = np.argsort(final, kind="stable")[:limit]
    return candidates[order], final[order]
