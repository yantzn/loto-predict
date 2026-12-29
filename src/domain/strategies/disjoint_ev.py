"""Disjoint Covering + Anti-Popularity Pari-Mutuel EV Strategy (disjoint_ev_v1 / wheel_ev_v1).

独立試行であるロト6・ロト7において、数学的に改善可能な2つの軸を最適化します。
1. 5口合算の当選確率（少なくとも1口当たる確率）を最大化するため、口間の重複を
   原則ゼロ（完全非重複 Disjoint: LOTO6は30/43、7口時は42/43、LOTO7は35/37カバー）にし、
   枠数が数字総数を超える口数指定時は口間最大ペア重複を最小化する Covering Design を使う。
2. パリミュチュエル方式（山分け配当）での期待リターンを高めるため、誕生日レンジ（1〜31のみ）・
   誕生月日重複ゾーン（1〜12集中）・連番・等差数列・日本公式マークシート10列グリッド
   （行・列・斜めライン）・過去1等当選組合せ一致・直近Hot集中など、他の購入者と
   重複しやすい人気パターンを連続スコア（上限飽和なし）で回避する。
"""

from __future__ import annotations

import math
import random
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations

from src.domain.strategies.seed import stable_seed

Draw = Sequence[int]

BIRTHDAY_MAX = 31
MONTH_ZONE_MAX = 12


@dataclass(frozen=True)
class AntiPopularityWeights:
    """非人気（山分け回避）スコアの重み。実配当キャリブレータからの更新にも対応する。"""

    birthday_all_under_31: float = 0.55
    high_number_bonus: float = 0.08
    month_zone_cluster: float = 0.22
    consecutive_run3: float = 0.35
    consecutive_pairs: float = 0.14
    arithmetic_progression: float = 0.28
    last_digit_cluster: float = 0.22
    grid10_line_cluster: float = 0.18
    grid10_diagonal_cluster: float = 0.16
    parity_extreme: float = 0.22
    low_sum_bias: float = 0.18
    latest_echo: float = 0.06
    hot_cluster: float = 0.05
    historical_exact_match: float = 5.0


@dataclass(frozen=True)
class DisjointEvConfig:
    """Disjoint / Wheel ポートフォリオおよび非人気EV最適化の設定。"""

    mode: str = "disjoint"  # "disjoint" (当選回率最大化) or "wheel" (高分散・複数口同時狙い)
    candidate_sets: int = 240
    anchor_count: int = 2
    high_number_floor: int = 32
    max_latest_echo_per_ticket: int = 2
    max_hot_cluster_per_ticket: int | None = None
    anti_popularity_weights: AntiPopularityWeights = AntiPopularityWeights()


def build_default_disjoint_ev_config() -> DisjointEvConfig:
    return DisjointEvConfig(mode="disjoint")


def build_default_wheel_ev_config() -> DisjointEvConfig:
    return DisjointEvConfig(mode="wheel", anchor_count=2)


def _spec_for(lottery_type: str) -> tuple[int, int, int]:
    normalized = str(lottery_type).strip().lower()
    if normalized == "loto6":
        return 1, 43, 6
    if normalized == "loto7":
        return 1, 37, 7
    raise ValueError(f"unsupported lottery_type: {lottery_type}")


def _extract_crowd_sets(
    history: Sequence[Draw] | None,
    number_min: int,
    number_max: int,
) -> tuple[set[int], set[int], set[tuple[int, ...]]]:
    if not history:
        return set(), set(), set()

    latest_draw = {
        int(n) for n in history[0] if number_min <= int(n) <= number_max
    }
    counts: Counter[int] = Counter()
    historical_exact: set[tuple[int, ...]] = set()
    for index, draw in enumerate(history):
        valid = sorted({int(v) for v in draw if number_min <= int(v) <= number_max})
        if valid:
            historical_exact.add(tuple(valid))
        if index < 100:
            for n in valid:
                counts[n] += 1

    top_hot = {
        number
        for number, _ in sorted(
            counts.items(),
            key=lambda item: (-item[1], item[0]),
        )[:10]
    }
    return latest_draw, top_hot, historical_exact


def _max_consecutive_run(sorted_ticket: Sequence[int]) -> int:
    if not sorted_ticket:
        return 0
    best = 1
    current = 1
    for left, right in zip(sorted_ticket, sorted_ticket[1:]):
        if right - left == 1:
            current += 1
            if current > best:
                best = current
        else:
            current = 1
    return best


def _consecutive_pairs(sorted_ticket: Sequence[int]) -> int:
    return sum(
        1 for left, right in zip(sorted_ticket, sorted_ticket[1:]) if right - left == 1
    )


def _arithmetic_progression_severity(sorted_ticket: Sequence[int]) -> float:
    """等差数列（例: 5,10,15,20 や 3,6,9）など人間が好む規則パターンの強さを返す。"""
    num_set = set(sorted_ticket)
    ap3_count = 0
    has_ap4 = False

    for a, b in combinations(sorted_ticket, 2):
        step = b - a
        if step <= 1:
            continue
        if (b + step) in num_set:
            ap3_count += 1
            if (b + 2 * step) in num_set:
                has_ap4 = True

    severity = 0.0
    if has_ap4:
        severity += 1.0
    if ap3_count >= 2:
        severity += 0.45
    elif ap3_count == 1:
        severity += 0.18
    return severity


def extract_ticket_popularity_features(
    ticket: Sequence[int],
    *,
    lottery_type: str,
    latest_draw: set[int] | None = None,
    top_hot: set[int] | None = None,
    historical_exact: set[tuple[int, ...]] | None = None,
    high_number_floor: int = 32,
) -> dict[str, float]:
    """1口の組合せから、購入者人気度（山分けリスク）に関連する特徴量を抽出する。"""
    _, number_max, pick_count = _spec_for(lottery_type)
    ordered = sorted(int(n) for n in ticket)
    latest_set = latest_draw or set()
    hot_set = top_hot or set()
    hist_set = historical_exact or set()

    high_count = sum(1 for n in ordered if n >= high_number_floor)
    month_zone_count = sum(1 for n in ordered if n <= MONTH_ZONE_MAX)
    max_run = _max_consecutive_run(ordered)
    consec_pairs = _consecutive_pairs(ordered)
    ap_severity = _arithmetic_progression_severity(ordered)

    # 日本公式マークシートの10列グリッド（01-10, 11-20, 21-30, 31-40, 41-43/37）
    rows10 = [(n - 1) // 10 for n in ordered]
    cols10 = [(n - 1) % 10 for n in ordered]
    diag_down = [r - c for r, c in zip(rows10, cols10)]
    diag_up = [r + c for r, c in zip(rows10, cols10)]

    last_digit_max = max(Counter(n % 10 for n in ordered).values(), default=0)
    row10_max = max(Counter(rows10).values(), default=0)
    col10_max = max(Counter(cols10).values(), default=0)
    diag10_max = max(
        max(Counter(diag_down).values(), default=0),
        max(Counter(diag_up).values(), default=0),
    )

    odd_count = sum(1 for n in ordered if n % 2 == 1)
    expected_mean_sum = pick_count * (number_max + 1) / 2.0
    sum_ratio = sum(ordered) / expected_mean_sum if expected_mean_sum > 0 else 1.0

    latest_overlap = len(set(ordered) & latest_set) if latest_set else 0
    hot_overlap = len(set(ordered) & hot_set) if hot_set else 0
    is_historical_exact = 1.0 if tuple(ordered) in hist_set else 0.0

    return {
        "high_count": float(high_count),
        "all_birthday": 1.0 if high_count == 0 else 0.0,
        "month_zone_count": float(month_zone_count),
        "max_run": float(max_run),
        "consec_pairs": float(consec_pairs),
        "ap_severity": float(ap_severity),
        "last_digit_max": float(last_digit_max),
        "row10_max": float(row10_max),
        "col10_max": float(col10_max),
        "diag10_max": float(diag10_max),
        "odd_count": float(odd_count),
        "sum_ratio": float(sum_ratio),
        "latest_overlap": float(latest_overlap),
        "hot_overlap": float(hot_overlap),
        "is_historical_exact": is_historical_exact,
    }


def _raw_ticket_anti_popularity_score(
    ticket: Sequence[int],
    *,
    lottery_type: str,
    latest_draw: set[int] | None = None,
    top_hot: set[int] | None = None,
    historical_exact: set[tuple[int, ...]] | None = None,
    config: DisjointEvConfig | None = None,
) -> float:
    """上限飽和しない連続スコアを算出し、240候補間の微小差まで厳密に識別する。"""
    cfg = config or build_default_disjoint_ev_config()
    w = cfg.anti_popularity_weights
    _, _, pick_count = _spec_for(lottery_type)
    f = extract_ticket_popularity_features(
        ticket,
        lottery_type=lottery_type,
        latest_draw=latest_draw,
        top_hot=top_hot,
        historical_exact=historical_exact,
        high_number_floor=cfg.high_number_floor,
    )

    raw = 0.0

    # 1. 誕生日レンジ（1〜31）回避 ＆ 32以上の高数字配分ボーナス（飽和なし）
    high_count = int(f["high_count"])
    if high_count == 0:
        raw -= w.birthday_all_under_31
    else:
        # 1〜3個（LOTO6は2〜3個、LOTO7は1〜2個）まで滑らかに加点、過剰偏重は減点
        ideal_high = 2.5 if lottery_type == "loto6" else 1.5
        raw += w.high_number_bonus * min(high_count, 3) - 0.03 * abs(high_count - ideal_high)
        if high_count >= 5:
            raw -= 0.14

    # 2. 誕生月・日重複ゾーン（1〜12）への集中ペナルティ
    month_limit = 2 if lottery_type == "loto6" else 3
    if f["month_zone_count"] > month_limit:
        raw -= w.month_zone_cluster * (f["month_zone_count"] - month_limit)
    elif f["month_zone_count"] <= 1:
        raw += 0.03

    # 3. 連番パターン回避
    if f["max_run"] >= 3:
        raw -= w.consecutive_run3 * (f["max_run"] - 2)
    if f["consec_pairs"] >= 2:
        raw -= w.consecutive_pairs * (f["consec_pairs"] - 1)
    elif f["consec_pairs"] == 0:
        raw += 0.02

    # 4. 等差数列パターン回避
    raw -= w.arithmetic_progression * f["ap_severity"]

    # 5. 日本公式マークシート10列グリッド（10番台行・斜め）＆下一桁（＝列）偏りの回避
    # 注: (n - 1) % 10 は n % 10 と数学的に完全等価のため、二重計上を避け
    # last_digit_max のみで下一桁／同一列クラスタを評価し、grid10_line_cluster は
    # 独立な行方向（10番台集中: 01-10, 11-20 等）のみに適用する。
    if f["last_digit_max"] >= 3:
        raw -= w.last_digit_cluster * (f["last_digit_max"] - 2)
    if f["row10_max"] >= 4:
        raw -= w.grid10_line_cluster * (f["row10_max"] - 3)
    if f["diag10_max"] >= 3:
        raw -= w.grid10_diagonal_cluster * (f["diag10_max"] - 2)

    # 6. 全偶奇・極端な低合計（誕生日集中）回避
    odd_count = int(f["odd_count"])
    if odd_count == 0 or odd_count == pick_count:
        raw -= w.parity_extreme
    elif odd_count in {1, pick_count - 1}:
        raw -= w.parity_extreme * 0.30

    if f["sum_ratio"] < 0.72:
        raw -= w.low_sum_bias * ((0.72 - f["sum_ratio"]) / 0.15 + 0.5)
    elif 0.95 <= f["sum_ratio"] <= 1.25:
        # 平均〜やや高め（32以上を適度に含む非人気帯）に微加点
        raw += 0.03

    # 7. 前回当選数字・公開Hot上位の単一口への集中回避
    # LOTO6（6個選択）ではTop10中3個以上、LOTO7（7個選択）では4個以上を過集中とみなす
    hot_limit = (
        cfg.max_hot_cluster_per_ticket
        if cfg.max_hot_cluster_per_ticket is not None
        else (2 if lottery_type == "loto6" else 3)
    )
    if f["latest_overlap"] > cfg.max_latest_echo_per_ticket:
        raw -= w.latest_echo * (f["latest_overlap"] - cfg.max_latest_echo_per_ticket)
    if f["hot_overlap"] > hot_limit:
        raw -= w.hot_cluster * (f["hot_overlap"] - hot_limit)

    # 8. 過去1等当選組合せそのものの丸コピー一致回避
    if f["is_historical_exact"] > 0:
        raw -= w.historical_exact_match

    return raw


def _raw_to_unit_score(raw: float) -> float:
    """連続 raw スコアを飽和しにくい 0.0〜1.0 指標へ単調変換する。"""
    # raw=0.25 付近の優良口が ~0.93〜0.97、raw=0.0 が ~0.82、raw=-0.8 が ~0.35 に写像される
    value = 1.0 / (1.0 + math.exp(-3.0 * (raw + 0.52)))
    return round(max(0.0, min(1.0, value)), 6)


def score_ticket_anti_popularity(
    ticket: Sequence[int],
    *,
    lottery_type: str,
    latest_draw: set[int] | None = None,
    top_hot: set[int] | None = None,
    historical_exact: set[tuple[int, ...]] | None = None,
    config: DisjointEvConfig | None = None,
) -> float:
    """1口の非人気スコアを 0.0〜1.0 で算出する（高いほど山分けリスクが低く、上限飽和しにくい）。"""
    raw = _raw_ticket_anti_popularity_score(
        ticket,
        lottery_type=lottery_type,
        latest_draw=latest_draw,
        top_hot=top_hot,
        historical_exact=historical_exact,
        config=config,
    )
    return _raw_to_unit_score(raw)


def _raw_portfolio_anti_popularity_score(
    tickets: Sequence[Sequence[int]],
    *,
    lottery_type: str,
    latest_draw: set[int] | None = None,
    top_hot: set[int] | None = None,
    historical_exact: set[tuple[int, ...]] | None = None,
    config: DisjointEvConfig | None = None,
) -> float:
    if not tickets:
        return -10.0
    raws = [
        _raw_ticket_anti_popularity_score(
            ticket,
            lottery_type=lottery_type,
            latest_draw=latest_draw,
            top_hot=top_hot,
            historical_exact=historical_exact,
            config=config,
        )
        for ticket in tickets
    ]
    return (sum(raws) / len(raws)) * 0.70 + min(raws) * 0.30


def score_portfolio_anti_popularity(
    tickets: Sequence[Sequence[int]],
    *,
    lottery_type: str,
    latest_draw: set[int] | None = None,
    top_hot: set[int] | None = None,
    historical_exact: set[tuple[int, ...]] | None = None,
    config: DisjointEvConfig | None = None,
) -> float:
    """ポートフォリオ全体の非人気スコア（0.0〜1.0、平均＋最低口底上げ）を返す。"""
    if not tickets:
        return 0.0
    raw = _raw_portfolio_anti_popularity_score(
        tickets,
        lottery_type=lottery_type,
        latest_draw=latest_draw,
        top_hot=top_hot,
        historical_exact=historical_exact,
        config=config,
    )
    return _raw_to_unit_score(raw)


def _sample_disjoint_partition(
    *,
    number_min: int,
    number_max: int,
    pick_count: int,
    prediction_count: int,
    high_floor: int,
    rng: random.Random,
    stratify_high: bool = True,
) -> list[list[int]]:
    """口間重複ゼロ（収まらない場合は最小ペア重複 Covering Design）のパーティションを生成する。"""
    all_numbers = list(range(number_min, number_max + 1))
    total_slots = prediction_count * pick_count

    if total_slots <= len(all_numbers):
        high_nums = [n for n in all_numbers if n >= high_floor]
        low_nums = [n for n in all_numbers if n < high_floor]
        rng.shuffle(high_nums)
        rng.shuffle(low_nums)

        if stratify_high and len(high_nums) >= prediction_count:
            # 各口に少なくとも1つ非誕生日数字（>=32）を重複なしで配置し、
            # 残りの高数字は通常プールへ戻して均等シャッフルする。
            assigned_high = high_nums[:prediction_count]
            remainder_pool = high_nums[prediction_count:] + low_nums
            rng.shuffle(remainder_pool)
            need_rest = pick_count - 1
            tickets: list[list[int]] = []
            cursor = 0
            for idx in range(prediction_count):
                chunk = [assigned_high[idx]] + remainder_pool[cursor : cursor + need_rest]
                cursor += need_rest
                tickets.append(sorted(chunk))
            return tickets

        rng.shuffle(all_numbers)
        return [
            sorted(all_numbers[i * pick_count : (i + 1) * pick_count])
            for i in range(prediction_count)
        ]

    # prediction_count * pick_count > max_number の場合（例: LOTO7 6口+ / LOTO6 8口+）:
    # まず収まる分だけ完全非重複ブロックを作り、残りの口は
    # 「最大ペア重複 → 重複二乗和 → 数字使用回数」を最小化する Covering Design で構成する。
    base_disjoint_count = len(all_numbers) // pick_count
    tickets = _sample_disjoint_partition(
        number_min=number_min,
        number_max=number_max,
        pick_count=pick_count,
        prediction_count=base_disjoint_count,
        high_floor=high_floor,
        rng=rng,
        stratify_high=stratify_high,
    )
    usage: Counter[int] = Counter({n: 0 for n in all_numbers})
    seen: set[tuple[int, ...]] = set()
    for ticket in tickets:
        seen.add(tuple(ticket))
        for n in ticket:
            usage[n] += 1

    while len(tickets) < prediction_count:
        ticket_sets = [set(t) for t in tickets]
        unused = [n for n in all_numbers if usage[n] == 0]
        high_pool = [n for n in all_numbers if n >= high_floor]

        best_candidate: tuple[int, ...] | None = None
        best_cost: tuple[int, int, int] | None = None

        for _ in range(36):
            chosen: list[int] = []
            if unused:
                shuffled_unused = list(unused)
                rng.shuffle(shuffled_unused)
                chosen.extend(shuffled_unused[:pick_count])

            if stratify_high and not any(n >= high_floor for n in chosen) and len(chosen) < pick_count:
                available_high = [n for n in high_pool if n not in chosen]
                if available_high:
                    min_h_usage = min(usage[n] for n in available_high)
                    least_used_high = [n for n in available_high if usage[n] == min_h_usage]
                    chosen.append(rng.choice(least_used_high))

            remaining_need = pick_count - len(chosen)
            if remaining_need > 0:
                chosen_set = set(chosen)
                candidates_pool = [n for n in all_numbers if n not in chosen_set]
                # 使用回数が少ない数字を優先しつつランダムサンプリング
                candidates_pool.sort(key=lambda n: (usage[n], rng.random()))
                # 最小使用回数帯＋余裕帯から選ぶことで多様な低ペア重複候補を作る
                tier_size = min(len(candidates_pool), max(remaining_need * 2, remaining_need + 4))
                chosen.extend(rng.sample(candidates_pool[:tier_size], remaining_need))

            cand = tuple(sorted(chosen))
            if cand in seen:
                continue
            cand_set = set(cand)
            overlaps = [len(cand_set & existing) for existing in ticket_sets]
            cost = (
                max(overlaps, default=0),
                sum(ov * ov for ov in overlaps),
                sum(usage[n] for n in cand),
            )
            if best_cost is None or cost < best_cost:
                best_cost = cost
                best_candidate = cand

        if best_candidate is None:
            cand = tuple(sorted(rng.sample(all_numbers, pick_count)))
            while cand in seen:
                cand = tuple(sorted(rng.sample(all_numbers, pick_count)))
            best_candidate = cand

        seen.add(best_candidate)
        tickets.append(list(best_candidate))
        for n in best_candidate:
            usage[n] += 1

    return tickets


def _sample_wheel_partition(
    *,
    number_min: int,
    number_max: int,
    pick_count: int,
    prediction_count: int,
    anchor_count: int,
    high_floor: int,
    rng: random.Random,
) -> list[list[int]]:
    """高分散・複数口同時当選狙いの軸数字ホイール構成を生成する。"""
    all_numbers = list(range(number_min, number_max + 1))
    effective_anchors = max(1, min(anchor_count, pick_count - 1))
    high_nums = [n for n in all_numbers if n >= high_floor]
    low_nums = [n for n in all_numbers if n < high_floor]
    rng.shuffle(high_nums)
    rng.shuffle(low_nums)

    # 軸数字に必ず1つ >=32 を含め、山分けリスクを低減する
    anchors = [high_nums[0]] + (high_nums[1:] + low_nums)[: effective_anchors - 1]
    anchor_set = set(anchors)
    rest = [n for n in all_numbers if n not in anchor_set]
    rng.shuffle(rest)

    need = pick_count - effective_anchors
    tickets: list[list[int]] = []
    seen: set[tuple[int, ...]] = set()
    cursor = 0
    for _ in range(prediction_count):
        if cursor + need <= len(rest):
            chunk = rest[cursor : cursor + need]
            cursor += need
        else:
            rng.shuffle(rest)
            chunk = rest[:need]
            cursor = need
        candidate = tuple(sorted(anchors + chunk))
        attempts = 0
        while candidate in seen and attempts < 50:
            attempts += 1
            candidate = tuple(sorted(anchors + rng.sample(rest, need)))
        seen.add(candidate)
        tickets.append(list(candidate))
    return tickets


class DisjointEvStrategy:
    """完全非重複カバレッジ＋パリミュチュエル非人気EV最適化戦略。"""

    def __init__(self, config: DisjointEvConfig | None = None) -> None:
        self.config = config or build_default_disjoint_ev_config()

    def generate_predictions(
        self,
        *,
        lottery_type: str,
        prediction_count: int,
        seed: int = 0,
        history: Sequence[Draw] | None = None,
        target_draw: int = 0,
        history_limit: int = 0,
    ) -> list[list[int]]:
        if prediction_count <= 0:
            raise ValueError("prediction_count must be greater than 0")

        number_min, number_max, pick_count = _spec_for(lottery_type)
        latest_draw, top_hot, historical_exact = _extract_crowd_sets(
            history, number_min, number_max
        )
        rng = random.Random(
            stable_seed(
                f"disjoint_ev_v1:{self.config.mode}",
                lottery_type,
                target_draw,
                history_limit,
                seed,
            )
        )

        best_tickets: list[list[int]] | None = None
        best_raw_score = float("-inf")

        attempts = max(1, int(self.config.candidate_sets))
        for _ in range(attempts):
            if self.config.mode == "wheel":
                candidate = _sample_wheel_partition(
                    number_min=number_min,
                    number_max=number_max,
                    pick_count=pick_count,
                    prediction_count=prediction_count,
                    anchor_count=self.config.anchor_count,
                    high_floor=self.config.high_number_floor,
                    rng=rng,
                )
            else:
                candidate = _sample_disjoint_partition(
                    number_min=number_min,
                    number_max=number_max,
                    pick_count=pick_count,
                    prediction_count=prediction_count,
                    high_floor=self.config.high_number_floor,
                    rng=rng,
                    stratify_high=True,
                )

            raw_portfolio_score = _raw_portfolio_anti_popularity_score(
                candidate,
                lottery_type=lottery_type,
                latest_draw=latest_draw,
                top_hot=top_hot,
                historical_exact=historical_exact,
                config=self.config,
            )
            if raw_portfolio_score > best_raw_score:
                best_raw_score = raw_portfolio_score
                best_tickets = candidate

        assert best_tickets is not None
        return best_tickets


def generate_uniform_random_predictions(
    *,
    lottery_type: str,
    prediction_count: int,
    seed: int = 0,
    target_draw: int = 0,
    history_limit: int = 0,
) -> list[list[int]]:
    """バックテスト比較用の純粋な独立一様ランダムベースライン。"""
    if prediction_count <= 0:
        raise ValueError("prediction_count must be greater than 0")
    number_min, number_max, pick_count = _spec_for(lottery_type)
    all_numbers = list(range(number_min, number_max + 1))
    rng = random.Random(
        stable_seed("uniform_random", lottery_type, target_draw, history_limit, seed)
    )
    tickets: list[list[int]] = []
    seen: set[tuple[int, ...]] = set()
    while len(tickets) < prediction_count:
        cand = tuple(sorted(rng.sample(all_numbers, pick_count)))
        if cand in seen:
            continue
        seen.add(cand)
        tickets.append(list(cand))
    return tickets


def generate_disjoint_random_predictions(
    *,
    lottery_type: str,
    prediction_count: int,
    seed: int = 0,
    target_draw: int = 0,
    history_limit: int = 0,
) -> list[list[int]]:
    """バックテスト比較用の非人気補正なし完全非重複ベースライン。"""
    if prediction_count <= 0:
        raise ValueError("prediction_count must be greater than 0")
    number_min, number_max, pick_count = _spec_for(lottery_type)
    rng = random.Random(
        stable_seed("disjoint_random", lottery_type, target_draw, history_limit, seed)
    )
    return _sample_disjoint_partition(
        number_min=number_min,
        number_max=number_max,
        pick_count=pick_count,
        prediction_count=prediction_count,
        high_floor=BIRTHDAY_MAX + 1,
        rng=rng,
        stratify_high=False,
    )
