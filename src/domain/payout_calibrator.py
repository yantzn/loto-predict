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
from collections import Counter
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
    "grid10_row_excess",
    "grid10_diag_excess",
    "last_digit_excess",
    "low_sum_excess",
    "latest_echo_excess",
    "hot_cluster_excess",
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
    *,
    latest_draw: set[int] | None = None,
    top_hot: set[int] | None = None,
) -> list[float]:
    f = extract_ticket_popularity_features(
        main_numbers,
        lottery_type=lottery_type,
        latest_draw=latest_draw,
        top_hot=top_hot,
    )
    month_limit = 2.0 if lottery_type == "loto6" else 3.0
    hot_limit = 2.0 if lottery_type == "loto6" else 3.0
    return [
        f["all_birthday"],
        max(0.0, f["month_zone_count"] - month_limit),
        max(0.0, f["consec_pairs"] - 1.0),
        f["ap_severity"],
        # row10_max のみを使い、last_digit_max (= col10_max) との多重共線性を排除する
        max(0.0, f["row10_max"] - 3.0),
        max(0.0, f["diag10_max"] - 2.0),
        max(0.0, f["last_digit_max"] - 2.0),
        max(0.0, 0.75 - f["sum_ratio"]) / 0.15,
        max(0.0, f["latest_overlap"] - 2.0) if latest_draw else 0.0,
        max(0.0, f["hot_overlap"] - hot_limit) if top_hot else 0.0,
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

    # draw_no があるレコードは昇順に並べ、直前回との重複（latest_echo）および
    # 直近最大100回の頻出上位10個（hot_cluster）の配当影響もリークなしで学習する。
    numbered_records: list[tuple[int | None, Mapping[str, Any]]] = []
    for rec in payout_records:
        raw_draw_no = rec.get("draw_no")
        draw_no_int = int(raw_draw_no) if raw_draw_no is not None else None
        numbered_records.append((draw_no_int, rec))
    if all(item[0] is not None for item in numbered_records):
        numbered_records.sort(key=lambda item: int(item[0] or 0))

    prev_draw_no: int | None = None
    prev_nums: set[int] | None = None
    rolling_history: list[list[int]] = []

    for draw_no_int, rec in numbered_records:
        nums = rec.get("main_numbers")
        if not nums:
            continue
        int_nums = [int(n) for n in nums]

        latest_set: set[int] | None = None
        if draw_no_int is not None and prev_draw_no is not None and draw_no_int == prev_draw_no + 1:
            latest_set = prev_nums

        hot_set: set[int] | None = None
        if draw_no_int is not None and len(rolling_history) >= 20:
            counts: Counter[int] = Counter()
            for past in rolling_history[-100:]:
                for v in past:
                    counts[v] += 1
            hot_set = {
                n for n, _ in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:10]
            }

        actual_payout = rec.get("mid_tier_payout")
        if actual_payout is None and isinstance(rec.get("tier_payouts"), Mapping):
            actual_payout = rec["tier_payouts"].get(tier_label)
        if actual_payout is not None and float(actual_payout) > 0:
            ratio = ref_payout / float(actual_payout)
            y = max(-1.5, min(1.5, math.log(ratio)))
            xs.append(
                _build_regression_vector(
                    int_nums,
                    normalized,
                    latest_draw=latest_set,
                    top_hot=hot_set,
                )
            )
            ys.append(y)

        if draw_no_int is not None:
            prev_draw_no = draw_no_int
            prev_nums = set(int_nums)
            rolling_history.append(int_nums)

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

    def _adjust(
        default_val: float,
        effect: float,
        scale: float = 1.0,
        *,
        min_ratio: float = 0.5,
        max_ratio: float = 2.0,
        negative_scale: float | None = None,
    ) -> float:
        # 実データで配当低下（effect > 0）が確認された特徴量のペナルティを増強し、
        # 逆に実配当が高い側（effect < 0）へ振れた特徴量は min_ratio まで滑らかに縮小する。
        eff_scale = (
            negative_scale
            if (effect < 0.0 and negative_scale is not None)
            else scale
        )
        raw_target = default_val + effect * eff_scale
        blended = (1.0 - blend_strength) * default_val + blend_strength * raw_target
        return round(max(default_val * min_ratio, min(default_val * max_ratio, blended)), 4)

    calibrated_weights = AntiPopularityWeights(
        birthday_all_under_31=_adjust(defaults.birthday_all_under_31, effects["all_birthday"], 0.8),
        high_number_bonus=defaults.high_number_bonus,
        month_zone_cluster=_adjust(defaults.month_zone_cluster, effects["month_zone_excess"], 0.6),
        consecutive_run3=defaults.consecutive_run3,
        # 日本の実配当で逆効果（高配当寄り）と出やすい構造特徴は 0.0 まで縮小を許容する
        consecutive_pairs=_adjust(
            defaults.consecutive_pairs,
            effects["consec_pairs"],
            0.5,
            min_ratio=0.0,
            negative_scale=2.5,
        ),
        arithmetic_progression=_adjust(defaults.arithmetic_progression, effects["ap_severity"], 0.6),
        last_digit_cluster=_adjust(
            defaults.last_digit_cluster,
            effects["last_digit_excess"],
            0.5,
            min_ratio=0.0,
            negative_scale=2.0,
        ),
        grid10_line_cluster=_adjust(
            defaults.grid10_line_cluster,
            effects["grid10_row_excess"],
            0.5,
            min_ratio=0.0,
            negative_scale=2.5,
        ),
        grid10_diagonal_cluster=_adjust(
            defaults.grid10_diagonal_cluster,
            effects["grid10_diag_excess"],
            0.5,
            min_ratio=0.0,
            negative_scale=2.0,
        ),
        parity_extreme=defaults.parity_extreme,
        low_sum_bias=_adjust(defaults.low_sum_bias, effects["low_sum_excess"], 0.5),
        # latest_echo / hot_cluster は方向性が未実証のため、実配当で効果がなければ 0.0 まで縮小許容
        latest_echo=_adjust(
            defaults.latest_echo,
            effects["latest_echo_excess"],
            0.4,
            min_ratio=0.0,
            max_ratio=2.5,
            negative_scale=2.0,
        ),
        hot_cluster=_adjust(
            defaults.hot_cluster,
            effects["hot_cluster_excess"],
            0.4,
            min_ratio=0.0,
            max_ratio=2.5,
            negative_scale=2.0,
        ),
        historical_exact_match=defaults.historical_exact_match,
    )

    return CalibrationResult(
        weights=calibrated_weights,
        sample_count=len(xs),
        calibrated=True,
        feature_effects=effects,
    )
