"""Statistical uniformity / drift monitor for LOTO6 & LOTO7 draws.

直近履歴（既定200回、最低100回以上）に対して有限母集団補正付きカイ二乗一様性検定と
ボンフェローニ多重比較補正付きの番号別Z値チェックを実施し、統計的有意な偏り
（p < 0.01 または多重比較補正後 |z| >= z_bonferroni）が発生した場合のみアラートを返します。
平常時（一様分布と整合）はアラートを出さず過学習を防ぎます。
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

Draw = Sequence[int]


@dataclass(frozen=True)
class DriftReport:
    lottery_type: str
    draw_count: int
    chi2_stat: float
    degrees_of_freedom: int
    p_value: float
    max_abs_z: float
    outlier_numbers: list[tuple[int, float]]
    alert_triggered: bool
    summary_text: str | None
    z_threshold_used: float = 0.0


def _normal_upper_quantile(upper_tail_p: float) -> float:
    """標準正規分布の上側確率 p に対する分位点 z を二分法（erfcベース）で高精度に求める。"""
    p = max(1e-12, min(0.5, upper_tail_p))
    lo, hi = 0.0, 8.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        tail = 0.5 * math.erfc(mid / math.sqrt(2.0))
        if tail > p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _chi2_survival_function(x: float, df: int) -> float:
    """正規化上部不完全ガンマ関数 Q(df/2, x/2) による正確なカイ二乗上側確率。"""
    if df <= 0:
        return 1.0
    a = df / 2.0
    z = x / 2.0
    if z <= 0.0:
        return 1.0

    if z < a + 1.0:
        term = 1.0 / a
        total = term
        for n in range(1, 1000):
            term *= z / (a + n)
            total += term
            if abs(term) <= 1e-14 * abs(total):
                break
        p_lower = total * math.exp(-z + a * math.log(z) - math.lgamma(a))
        return max(0.0, min(1.0, 1.0 - p_lower))

    fpmin = 1e-300
    b = z + 1.0 - a
    c = 1.0 / fpmin
    d = 1.0 / b
    h = d
    for i in range(1, 1000):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < fpmin:
            d = fpmin
        c = b + an / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-14:
            break
    q_upper = math.exp(-z + a * math.log(z) - math.lgamma(a)) * h
    return max(0.0, min(1.0, q_upper))


def evaluate_draw_uniformity_drift(
    *,
    lottery_type: str,
    draws: Sequence[Draw],
    min_draws: int = 100,
    max_draws: int | None = 200,
    p_value_threshold: float = 0.01,
    z_threshold: float | None = None,
) -> DriftReport:
    normalized = str(lottery_type).strip().lower()
    if normalized == "loto6":
        n_total, k_pick = 43, 6
    elif normalized == "loto7":
        n_total, k_pick = 37, 7
    else:
        raise ValueError(f"unsupported lottery_type: {lottery_type}")

    window_draws = list(draws[:max_draws]) if (max_draws is not None and max_draws > 0) else list(draws)
    draw_count = len(window_draws)
    df = n_total - 1
    # 未指定時は家族単位の有意水準 p_value_threshold を N 番号でボンフェローニ補正する
    # （LOTO6: N=43, alpha=0.01 -> z≈3.68 / LOTO7: N=37, alpha=0.01 -> z≈3.64）。
    effective_z_threshold = (
        float(z_threshold)
        if z_threshold is not None
        else _normal_upper_quantile(p_value_threshold / (2.0 * n_total))
    )
    if draw_count < min_draws:
        return DriftReport(
            lottery_type=normalized,
            draw_count=draw_count,
            chi2_stat=0.0,
            degrees_of_freedom=df,
            p_value=1.0,
            max_abs_z=0.0,
            outlier_numbers=[],
            alert_triggered=False,
            summary_text=None,
            z_threshold_used=round(effective_z_threshold, 4),
        )

    counts: Counter[int] = Counter()
    for draw in window_draws:
        for num in {int(v) for v in draw}:
            if 1 <= num <= n_total:
                counts[num] += 1

    p_hit = k_pick / n_total
    expected = draw_count * p_hit
    raw_chi2 = sum(((counts[n] - expected) ** 2) / expected for n in range(1, n_total + 1))
    # 非復元抽出（1回で重複なくK個引く）の有限母集団分散補正係数 (N-1)/(N-K)
    adj_chi2 = raw_chi2 * (n_total - 1) / (n_total - k_pick)
    p_value = _chi2_survival_function(adj_chi2, df)

    std_per_num = math.sqrt(draw_count * p_hit * (1.0 - p_hit))
    z_scores = [
        (n, (counts[n] - expected) / std_per_num if std_per_num > 0 else 0.0)
        for n in range(1, n_total + 1)
    ]
    outliers = sorted(
        [(n, round(z, 2)) for n, z in z_scores if abs(z) >= effective_z_threshold],
        key=lambda item: -abs(item[1]),
    )
    max_abs_z = max((abs(z) for _, z in z_scores), default=0.0)
    alert = (p_value < p_value_threshold) or bool(outliers)

    summary_text: str | None = None
    if alert:
        outlier_str = (
            ", ".join(f"{n}({z:+.1f}σ)" for n, z in outliers[:5])
            if outliers
            else "全体分布の偏り"
        )
        summary_text = (
            f"⚠統計偏り検知（直近{draw_count}回: p={p_value:.4f}, 注目={outlier_str}）"
        )

    return DriftReport(
        lottery_type=normalized,
        draw_count=draw_count,
        chi2_stat=round(adj_chi2, 4),
        degrees_of_freedom=df,
        p_value=round(p_value, 6),
        max_abs_z=round(max_abs_z, 4),
        outlier_numbers=outliers,
        alert_triggered=alert,
        summary_text=summary_text,
        z_threshold_used=round(effective_z_threshold, 4),
    )
