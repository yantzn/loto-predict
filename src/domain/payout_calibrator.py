"""Empirical Anti-Popularity weight calibrator from actual pari-mutuel payouts.

抽選番号の出現確率は独立一様ですが、パリミュチュエル方式における「1口あたり実配当」は
購入者の人気バイアスによって系統的に変動します（例: 誕生日数字1〜31ばかり出た回は
4等・3等の実配当が理論値より大きく下落し、32以上が多い回は高騰する）。

このモジュールは、蓄積された「当選番号 × 実配当倍率（実配当 / 理論配当）」のペアから
正則化付き線形回帰（純Python Ridge回帰）で非人気ペナルティ重みを安全にキャリブレーションし、
DisjointEvConfig へ反映可能な AntiPopularityWeights を生成します。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from src.domain.strategies.disjoint_ev import (
    AntiPopularityWeights,
    extract_ticket_popularity_features,
)

# 理論中位配当（当選口数が数千口規模でノイズが小さく、人気度の温度計として最適）
THEORETICAL_MID_PAYOUT = {
    "loto6": ("4等相当", 6_800),
    "loto7": ("4等相当", 6_500),
}

CALIBRATION_FEATURE_KEYS = (
    "all_birthday",
    "month_zone_excess",
    "consec_pairs",
    "ap_severity",
    "grid10_line_excess",
    "grid10_diag_excess",
    "last_digit_excess",
    "low_sum_excess",
)


@dataclass(frozen=True)
class CalibrationResult:
    weights: AntiPopularityWeights
    sample_count: int
    calibrated: bool
    feature_effects: dict[str, float]


def _build_regression_vector(
    main_numbers: Sequence[int],
    lottery_type: str,
) -> list[float]:
    f = extract_ticket_popularity_features(main_numbers, lottery_type=lottery_type)
    month_limit = 2.0 if lottery_type == "loto6" else 3.0
    return [
        f["all_birthday"],
        max(0.0, f["month_zone_count"] - month_limit),
        max(0.0, f["consec_pairs"] - 1.0),
        f["ap_severity"],
        max(0.0, f["col10_max"] - 2.0) + max(0.0, f["row10_max"] - 3.0),
        max(0.0, f["diag10_max"] - 2.0),
        max(0.0, f["last_digit_max"] - 2.0),
        max(0.0, 0.75 - f["sum_ratio"]) / 0.15,
    ]


def _solve_linear_system(a: list[list[float]], b: list[float]) -> list[float]:
    """ガウス・ジョルダン法（部分ピボット選択付き）で小規模正方線形方程式 Ax = b を解く。"""
    n = len(b)
    mat = [list(row) + [b[i]] for i, row in enumerate(a)]

    for col in range(n):
        pivot_row = max(range(col, n), key=lambda r: abs(mat[r][col]))
        if abs(mat[pivot_row][col]) < 1e-12:
            continue
        mat[col], mat[pivot_row] = mat[pivot_row], mat[col]
        pivot = mat[col][col]
        for j in range(col, n + 1):
            mat[col][j] /= pivot
        for row in range(n):
            if row == col:
                continue
            factor = mat[row][col]
            for j in range(col, n + 1):
                mat[row][j] -= factor * mat[col][j]

    return [mat[i][n] for i in range(n)]


def fit_anti_popularity_weights_from_payouts(
    *,
    lottery_type: str,
    payout_records: Sequence[Mapping[str, Any]],
    min_samples: int = 30,
    ridge_alpha: float = 15.0,
    blend_strength: float = 0.50,
    base_weights: AntiPopularityWeights | None = None,
) -> CalibrationResult:
    """実配当データから非人気ペナルティ重みをベイズ縮小的に更新する。

    目的変数 y = log(理論中位配当 / 実中位配当):
      y > 0 は「実配当が理論値より低い（＝人気集中で山分けされた）」ことを意味するため、
      正の回帰係数を持つ特徴量ほど強いペナルティ重みへ反映される。
    """
    normalized = str(lottery_type).strip().lower()
    if normalized not in THEORETICAL_MID_PAYOUT:
        raise ValueError(f"unsupported lottery_type: {lottery_type}")

    defaults = base_weights or AntiPopularityWeights()
    tier_label, ref_payout = THEORETICAL_MID_PAYOUT[normalized]

    xs: list[list[float]] = []
    ys: list[float] = []

    for rec in payout_records:
        nums = rec.get("main_numbers")
        if not nums:
            continue
        actual_payout = rec.get("mid_tier_payout")
        if actual_payout is None and isinstance(rec.get("tier_payouts"), Mapping):
            actual_payout = rec["tier_payouts"].get(tier_label)
        if actual_payout is None or float(actual_payout) <= 0:
            continue
        ratio = ref_payout / float(actual_payout)
        y = max(-1.5, min(1.5, math.log(ratio)))
        xs.append(_build_regression_vector(nums, normalized))
        ys.append(y)

    if len(xs) < min_samples:
        return CalibrationResult(
            weights=defaults,
            sample_count=len(xs),
            calibrated=False,
            feature_effects={},
        )

    # 切片項を含めて Ridge 回帰: (X^T X + alpha * I_no_intercept) beta = X^T y
    dim = len(CALIBRATION_FEATURE_KEYS) + 1
    xtx = [[0.0] * dim for _ in range(dim)]
    xty = [0.0] * dim

    for row, y in zip(xs, ys):
        vec = [1.0, *row]
        for i in range(dim):
            xty[i] += vec[i] * y
            for j in range(dim):
                xtx[i][j] += vec[i] * vec[j]

    for i in range(1, dim):
        xtx[i][i] += ridge_alpha

    beta = _solve_linear_system(xtx, xty)
    effects = {
        key: round(beta[idx + 1], 6)
        for idx, key in enumerate(CALIBRATION_FEATURE_KEYS)
    }

    def _adjust(default_val: float, effect: float, scale: float = 1.0) -> float:
        # 実データで配当低下（effect > 0）が確認された特徴量のペナルティを増強し、
        # 過度な暴走を防ぐため既定値の 0.5x〜2.0x の安全域に収める。
        empirical = max(0.0, default_val + effect * scale)
        blended = (1.0 - blend_strength) * default_val + blend_strength * empirical
        return round(max(default_val * 0.5, min(default_val * 2.0, blended)), 4)

    calibrated_weights = AntiPopularityWeights(
        birthday_all_under_31=_adjust(defaults.birthday_all_under_31, effects["all_birthday"], 0.8),
        high_number_bonus=defaults.high_number_bonus,
        month_zone_cluster=_adjust(defaults.month_zone_cluster, effects["month_zone_excess"], 0.6),
        consecutive_run3=defaults.consecutive_run3,
        consecutive_pairs=_adjust(defaults.consecutive_pairs, effects["consec_pairs"], 0.5),
        arithmetic_progression=_adjust(defaults.arithmetic_progression, effects["ap_severity"], 0.6),
        last_digit_cluster=_adjust(defaults.last_digit_cluster, effects["last_digit_excess"], 0.5),
        grid10_line_cluster=_adjust(defaults.grid10_line_cluster, effects["grid10_line_excess"], 0.5),
        grid10_diagonal_cluster=_adjust(defaults.grid10_diagonal_cluster, effects["grid10_diag_excess"], 0.5),
        parity_extreme=defaults.parity_extreme,
        low_sum_bias=_adjust(defaults.low_sum_bias, effects["low_sum_excess"], 0.5),
        latest_echo=defaults.latest_echo,
        hot_cluster=defaults.hot_cluster,
        historical_exact_match=defaults.historical_exact_match,
    )

    return CalibrationResult(
        weights=calibrated_weights,
        sample_count=len(xs),
        calibrated=True,
        feature_effects=effects,
    )
