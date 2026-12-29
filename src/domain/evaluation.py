"""Post-draw prediction evaluation and LINE feedback formatting (Phase 3).

確定した当選番号と過去の予想結果（prediction_runs）を突合し、
一致個数・当選等級・理論概算配当・ROI・カバー率を算出します。
また、キャリーオーバー通知と前回結果フィードバック用のテキスト整形も提供します。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import combinations
from typing import Any

from src.evaluation.prize_tables import payout_for_prize_label, prize_table_for_draw

TICKET_COST = {
    "loto6": 200,
    "loto7": 300,
}

CARRYOVER_HIGH_EV_THRESHOLD = {
    "loto6": 300_000_000,   # 3億円以上
    "loto7": 1_000_000_000, # 10億円以上
}

PRIZE_RANK_ORDER = {
    "1等相当": 1,
    "2等相当": 2,
    "3等相当": 3,
    "4等相当": 4,
    "5等相当": 5,
    "6等相当": 6,
    "該当なし": 99,
}


@dataclass(frozen=True)
class TicketEvaluation:
    prediction_index: int
    numbers: list[int]
    main_match: int
    bonus_match: int
    prize_label: str
    estimated_payout: int


@dataclass(frozen=True)
class RunEvaluation:
    execution_id: str
    lottery_type: str
    draw_no: int
    draw_date: str
    ticket_count: int
    winning_ticket_count: int
    best_main_match: int
    best_bonus_match: int
    best_prize: str
    total_cost: int
    estimated_payout: int
    roi: float
    unique_coverage: int
    avg_pairwise_overlap: float
    ticket_evaluations: list[TicketEvaluation]
    evaluated_at: str
    strategy: str | None = None
    payout_source: str = "estimated"

    def to_storage_row(self) -> dict[str, Any]:
        return {
            "execution_id": self.execution_id,
            "lottery_type": self.lottery_type,
            "draw_no": self.draw_no,
            "draw_date": self.draw_date,
            "strategy": self.strategy,
            "payout_source": self.payout_source,
            "ticket_count": self.ticket_count,
            "winning_ticket_count": self.winning_ticket_count,
            "best_main_match": self.best_main_match,
            "best_bonus_match": self.best_bonus_match,
            "best_prize": self.best_prize,
            "total_cost": self.total_cost,
            "estimated_payout": self.estimated_payout,
            "roi": round(self.roi, 6),
            "unique_coverage": self.unique_coverage,
            "avg_pairwise_overlap": round(self.avg_pairwise_overlap, 4),
            "evaluated_at": self.evaluated_at,
        }


def judge_prize_label(lottery_type: str, main_match: int, bonus_match: int) -> str:
    normalized = str(lottery_type).strip().lower()
    if normalized == "loto6":
        if main_match == 6:
            return "1等相当"
        if main_match == 5 and bonus_match >= 1:
            return "2等相当"
        if main_match == 5:
            return "3等相当"
        if main_match == 4:
            return "4等相当"
        if main_match == 3:
            return "5等相当"
        return "該当なし"

    if normalized == "loto7":
        if main_match == 7:
            return "1等相当"
        if main_match == 6 and bonus_match >= 1:
            return "2等相当"
        if main_match == 6:
            return "3等相当"
        if main_match == 5:
            return "4等相当"
        if main_match == 4:
            return "5等相当"
        if main_match == 3 and bonus_match >= 1:
            return "6等相当"
        return "該当なし"

    raise ValueError(f"unsupported lottery_type: {lottery_type}")


def theoretical_single_ticket_win_prob(lottery_type: str) -> float:
    normalized = str(lottery_type).strip().lower()
    if normalized == "loto6":
        total = math.comb(43, 6)
        winning = (
            1
            + math.comb(6, 5) * 1
            + math.comb(6, 5) * 36
            + math.comb(6, 4) * math.comb(37, 2)
            + math.comb(6, 3) * math.comb(37, 3)
        )
        return winning / total

    if normalized == "loto7":
        total = math.comb(37, 7)
        winning = (
            1
            + math.comb(7, 6) * math.comb(2, 1)
            + math.comb(7, 6) * math.comb(28, 1)
            + math.comb(7, 5) * math.comb(30, 2)
            + math.comb(7, 4) * math.comb(30, 3)
            + math.comb(7, 3) * (math.comb(2, 1) * math.comb(28, 3) + math.comb(2, 2) * math.comb(28, 2))
        )
        return winning / total

    raise ValueError(f"unsupported lottery_type: {lottery_type}")


def theoretical_independent_run_win_prob(lottery_type: str, ticket_count: int = 5) -> float:
    p1 = theoretical_single_ticket_win_prob(lottery_type)
    return 1.0 - ((1.0 - p1) ** max(1, ticket_count))


def evaluate_prediction_run(
    *,
    execution_id: str,
    lottery_type: str,
    draw_no: int,
    draw_date: str,
    tickets: Sequence[Sequence[int]],
    main_numbers: Sequence[int],
    bonus_numbers: Sequence[int],
    evaluated_at: str | None = None,
    strategy: str | None = None,
    actual_tier_payouts: Mapping[str, int] | None = None,
) -> RunEvaluation:
    normalized = str(lottery_type).strip().lower()
    if normalized not in TICKET_COST:
        raise ValueError(f"unsupported lottery_type: {lottery_type}")

    prize_table = prize_table_for_draw(normalized, draw_no)
    main_set = {int(n) for n in main_numbers}
    bonus_set = {int(n) for n in bonus_numbers}

    ticket_evals: list[TicketEvaluation] = []
    winning_tickets = 0
    total_payout = 0
    best_main = 0
    best_bonus = 0
    best_prize = "該当なし"
    has_actual_payouts = bool(actual_tier_payouts)
    used_estimated_fallback = False

    for index, ticket in enumerate(tickets, start=1):
        nums = [int(n) for n in ticket]
        t_set = set(nums)
        m_match = len(t_set & main_set)
        b_match = len(t_set & bonus_set)
        prize_label = judge_prize_label(normalized, m_match, b_match)
        if prize_label != "該当なし":
            if actual_tier_payouts is not None and prize_label in actual_tier_payouts:
                payout = int(actual_tier_payouts[prize_label])
            else:
                payout = payout_for_prize_label(prize_label, prize_table)
                used_estimated_fallback = True
            winning_tickets += 1
        else:
            payout = 0
        total_payout += payout

        if (
            PRIZE_RANK_ORDER[prize_label] < PRIZE_RANK_ORDER[best_prize]
            or (
                PRIZE_RANK_ORDER[prize_label] == PRIZE_RANK_ORDER[best_prize]
                and (m_match, b_match) > (best_main, best_bonus)
            )
        ):
            best_prize = prize_label
            best_main = m_match
            best_bonus = b_match

        ticket_evals.append(
            TicketEvaluation(
                prediction_index=index,
                numbers=nums,
                main_match=m_match,
                bonus_match=b_match,
                prize_label=prize_label,
                estimated_payout=payout,
            )
        )

    unique_numbers = {int(n) for ticket in tickets for n in ticket}
    overlaps = [
        len(set(a) & set(b))
        for a, b in combinations(tickets, 2)
    ]
    avg_overlap = sum(overlaps) / len(overlaps) if overlaps else 0.0
    total_cost = len(tickets) * TICKET_COST[normalized]
    roi = (total_payout / total_cost) if total_cost > 0 else 0.0

    return RunEvaluation(
        execution_id=execution_id,
        lottery_type=normalized,
        draw_no=int(draw_no),
        draw_date=str(draw_date),
        ticket_count=len(tickets),
        winning_ticket_count=winning_tickets,
        best_main_match=best_main,
        best_bonus_match=best_bonus,
        best_prize=best_prize,
        total_cost=total_cost,
        estimated_payout=total_payout,
        roi=roi,
        unique_coverage=len(unique_numbers),
        avg_pairwise_overlap=avg_overlap,
        ticket_evaluations=ticket_evals,
        evaluated_at=evaluated_at or datetime.now(timezone.utc).isoformat(),
        strategy=strategy,
        payout_source="actual" if (has_actual_payouts and not used_estimated_fallback) else "estimated",
    )


def resolve_dynamic_prediction_count(
    *,
    lottery_type: str,
    base_count: int,
    carryover_amount: int | None,
    enabled: bool = False,
    boost_count: int | None = None,
    low_count: int | None = None,
) -> int:
    """キャリーオーバー額に応じて購入口数を動的に調整する（既定OFF）。"""
    if not enabled or carryover_amount is None:
        return base_count

    normalized = str(lottery_type).strip().lower()
    threshold = CARRYOVER_HIGH_EV_THRESHOLD.get(normalized, 300_000_000)
    default_boost = 7 if normalized == "loto6" else base_count
    default_low = min(base_count, 3)

    if carryover_amount >= threshold:
        return max(1, boost_count if boost_count is not None else default_boost)
    if carryover_amount == 0:
        return max(1, low_count if low_count is not None else default_low)
    return base_count


def format_jpy_compact(amount: int) -> str:
    if amount >= 100_000_000:
        oku = amount / 100_000_000
        return f"約{oku:.2f}億円（{amount:,}円）"
    if amount >= 10_000:
        man = amount / 10_000
        return f"約{man:,.0f}万円（{amount:,}円）"
    return f"{amount:,}円"


def format_carryover_notice(lottery_type: str, carryover_amount: int | None) -> str | None:
    if carryover_amount is None:
        return None
    normalized = str(lottery_type).strip().lower()
    threshold = CARRYOVER_HIGH_EV_THRESHOLD.get(normalized, 300_000_000)
    if carryover_amount <= 0:
        return "キャリーオーバー: なし"
    formatted = format_jpy_compact(carryover_amount)
    if carryover_amount >= threshold:
        hint = "（7口=42/43完全カバー推奨）" if normalized == "loto6" else ""
        return f"キャリーオーバー: {formatted} ★高期待値回{hint}"
    return f"キャリーオーバー: {formatted}"


def format_evaluation_feedback(summary: Mapping[str, Any] | None) -> list[str]:
    """LINE通知に添付する前回結果＆累計成績フィードバック行を生成する。"""
    if not summary:
        return []
    latest = summary.get("latest")
    if not isinstance(latest, Mapping):
        return []

    draw_no = latest.get("draw_no")
    best_main = int(latest.get("best_main_match") or 0)
    best_bonus = int(latest.get("best_bonus_match") or 0)
    best_prize = str(latest.get("best_prize") or "該当なし")
    winning_tickets = int(latest.get("winning_ticket_count") or 0)

    prize_text = (
        f"{best_prize.replace('相当', '')}当選（{winning_tickets}口）"
        if best_prize != "該当なし"
        else "はずれ"
    )
    bonus_suffix = f"+B{best_bonus}" if best_bonus > 0 else ""

    lines = [
        f"■前回結果（第{draw_no}回）",
        f"最高一致: 本数字{best_main}個{bonus_suffix} / 結果: {prize_text}",
    ]

    total_runs = int(summary.get("total_runs") or 0)
    if total_runs > 0:
        winning_runs = int(summary.get("winning_runs") or 0)
        win_rate = float(summary.get("win_rate") or 0.0) * 100.0
        roi = float(summary.get("roi") or 0.0) * 100.0
        lines.append(
            f"直近{total_runs}回成績: 当選回 {winning_runs}/{total_runs} ({win_rate:.1f}%) / 概算回収率 {roi:.1f}%"
        )

    return lines
