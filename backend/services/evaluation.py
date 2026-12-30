"""Label-based metrics; no LLM judge is treated as ground truth."""
import math
from decimal import Decimal, InvalidOperation


def retrieval_metrics(ids, relevant, k=6):
    gold = set(relevant)
    selected = list(dict.fromkeys(ids))[:k]
    if not gold:
        return {'recall_at_k': None, 'mrr_at_k': None, 'ndcg_at_k': None}
    gains = [int(identifier in gold) for identifier in selected]
    dcg = sum(gain / math.log2(rank + 2) for rank, gain in enumerate(gains))
    ideal = sum(1 / math.log2(rank + 2) for rank in range(min(k, len(gold))))
    return {'recall_at_k': len(gold & set(selected)) / len(gold),
            'mrr_at_k': next((1 / rank for rank, gain in enumerate(gains, 1) if gain), 0),
            'ndcg_at_k': dcg / ideal if ideal else 0}


def numeric_equal(actual, expected, *, absolute='0.000001', relative='0.0001'):
    try:
        a, e = Decimal(str(actual)), Decimal(str(expected))
        return a.is_finite() and e.is_finite() and abs(a - e) <= max(Decimal(absolute), abs(e) * Decimal(relative))
    except (InvalidOperation, TypeError, ValueError):
        return False


def wilson(successes, total):
    if total == 0:
        return None
    z = 1.959963984540054
    p, z2 = successes / total, z * z
    center = (p + z2 / (2 * total)) / (1 + z2 / total)
    half = z * math.sqrt(p * (1 - p) / total + z2 / (4 * total * total)) / (1 + z2 / total)
    return [max(0, center - half), min(1, center + half)]
