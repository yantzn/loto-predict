"""Comprehensive tests for Phase 1, Phase 2, and Phase 3 improvements."""

from __future__ import annotations

import logging
from io import StringIO
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

from jobs.backtest_loto_prediction.analyze_experiment_results import clustered_bootstrap_diff
from src.domain.drift_monitor import evaluate_draw_uniformity_drift
from src.domain.evaluation import (
    evaluate_prediction_run,
    format_carryover_notice,
    format_evaluation_feedback,
    resolve_dynamic_prediction_count,
    theoretical_independent_run_win_prob,
)
from src.domain.loto_result import LotoResult
from src.domain.payout_calibrator import fit_anti_popularity_weights_from_payouts
from src.domain.prediction import generate_predictions
from src.domain.strategies.disjoint_ev import (
    AntiPopularityWeights,
    score_ticket_anti_popularity,
)
from src.domain.strategies.mixed_v2 import MixedStrategyV2, build_default_mixed_v2_config
from src.infrastructure.rakuten_loto import RakutenLotoClient
from src.infrastructure.repositories.bigquery_loto_repository import BigQueryLotoRepository
from src.infrastructure.repositories.local_loto_repository import LocalLotoRepository
from src.infrastructure.serializer.loto_csv import serialize_results_to_csv
from src.usecases.fetch_loto_results import FetchLotoResultsInput, FetchLotoResultsUseCase
from src.usecases.generate_and_notify import GenerateAndNotifyUseCase
from src.usecases.import_loto_results_to_bq import (
    ImportLotoResultsInput,
    ImportLotoResultsToBQUseCase,
)
from tools.repair_missing_history import build_repair_plan, find_missing_draw_nos


# =============================================================================
# Phase 1: Data completeness, idempotency, seed propagation & mixed_v2 bug fixes
# =============================================================================


class _FakeStorage:
    def __init__(self) -> None:
        self.blobs: dict[tuple[str, str], bytes] = {}

    def upload_bytes(self, bucket_name: str, blob_name: str, payload: bytes, content_type: str = "") -> str:
        del content_type
        self.blobs[(bucket_name, blob_name)] = payload
        return f"gs://{bucket_name}/{blob_name}"

    def download_text(self, bucket_name: str, blob_name: str, encoding: str = "utf-8") -> str:
        return self.blobs[(bucket_name, blob_name)].decode(encoding)


class _RecordingPublisher:
    def __init__(self) -> None:
        self.payloads: list[dict[str, object]] = []

    def publish_json(self, payload: dict[str, object]) -> str:
        self.payloads.append(payload)
        return f"msg-{len(self.payloads)}"


class _FakeLineClient:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def push_message(self, to_user_id: str, message_text: str) -> None:
        self.messages.append((to_user_id, message_text))


def test_phase1_fetch_catchup_merges_missed_draws_and_preserves_carryover() -> None:
    latest = LotoResult(
        lottery_type="loto7",
        draw_no=697,
        draw_date="2026-10-02",
        main_numbers=[1, 6, 12, 23, 28, 32, 36],
        bonus_numbers=[31, 34],
        source_url="https://example.com/latest",
        carryover_amount=1_250_000_000,
    )
    missed = LotoResult(
        lottery_type="loto7",
        draw_no=696,
        draw_date="2026-09-25",
        main_numbers=[10, 11, 15, 16, 23, 24, 34],
        bonus_numbers=[14, 35],
        source_url="https://example.com/monthly",
    )

    class _CatchupClient:
        def fetch_latest_result(self, lottery_type: str) -> LotoResult:
            assert lottery_type == "loto7"
            return latest

        def fetch_history(self, lottery_type: str, start_date, end_date) -> list[LotoResult]:
            del lottery_type, start_date, end_date
            return [missed, latest]

    storage = _FakeStorage()
    publisher = _RecordingPublisher()
    settings = SimpleNamespace(gcp=SimpleNamespace(raw_bucket_name="raw-bucket"))

    out = FetchLotoResultsUseCase(
        settings=settings,
        loto_client=_CatchupClient(),
        storage_client=storage,
        publisher=publisher,
    ).execute(FetchLotoResultsInput(lottery_type="loto7", execution_id="exec-catchup"))

    assert out.result_count == 2
    assert out.draw_no == 697
    assert out.carryover_amount == 1_250_000_000
    assert publisher.payloads[0]["carryover_amount"] == 1_250_000_000
    csv_text = storage.download_text("raw-bucket", "loto7/latest/latest.csv")
    assert "696,2026-09-25" in csv_text
    assert "697,2026-10-02" in csv_text


def test_phase1_import_skips_notify_when_zero_rows_inserted(tmp_path: Path) -> None:
    """2026-09-25 LOTO7 重複通知事件の回帰テスト: 既登録回号の再取得時は notify しない。"""
    repo = LocalLotoRepository(
        base_path=str(tmp_path),
        table_loto6="loto6_history",
        table_loto7="loto7_history",
        prediction_runs_table="prediction_runs",
    )
    draw_695 = LotoResult(
        lottery_type="loto7",
        draw_no=695,
        draw_date="2026-09-18",
        main_numbers=[5, 6, 11, 16, 22, 24, 34],
        bonus_numbers=[15, 18],
        source_url="https://example.com",
    )
    repo.import_rows("loto7", [draw_695.to_row()])

    buf = StringIO()
    serialize_results_to_csv([draw_695], buf)
    storage = _FakeStorage()
    storage.upload_bytes("raw-bucket", "loto7/latest/latest.csv", buf.getvalue().encode("utf-8"))
    publisher = _RecordingPublisher()

    out = ImportLotoResultsToBQUseCase(
        settings=SimpleNamespace(),
        storage_client=storage,
        repository=repo,
        publisher=publisher,
    ).execute(
        ImportLotoResultsInput(
            lottery_type="loto7",
            gcs_uri="gs://raw-bucket/loto7/latest/latest.csv",
            execution_id="exec-dup",
        )
    )

    assert out.inserted_rows == 0
    assert out.skipped_rows == 1
    assert out.notified is False
    assert publisher.payloads == []


def test_phase1_generate_skips_duplicate_draw_notification(tmp_path: Path) -> None:
    repo = LocalLotoRepository(
        base_path=str(tmp_path),
        table_loto6="loto6_history",
        table_loto7="loto7_history",
        prediction_runs_table="prediction_runs",
    )
    repo.import_rows(
        "loto6",
        [
            {"lottery_type": "loto6", "draw_no": 2165, "draw_date": "2026-12-21", "n1": 10, "n2": 17, "n3": 18, "n4": 24, "n5": 28, "n6": 41, "b1": 31}
        ],
    )
    line_client = _FakeLineClient()
    usecase = GenerateAndNotifyUseCase(
        repository=repo,
        line_client=line_client,
        logger=logging.getLogger(__name__),
    )

    first = usecase.execute(
        lottery_type="loto6",
        history_limit=10,
        prediction_count=5,
        line_user_id="user-1",
        notify_enabled=True,
        execution_id="exec-1",
    )
    second = usecase.execute(
        lottery_type="loto6",
        history_limit=10,
        prediction_count=5,
        line_user_id="user-1",
        notify_enabled=True,
        execution_id="exec-2",
    )

    assert first["latest_draw_no"] == 2166
    assert first["skipped_as_duplicate"] is False
    assert second["status"] == "SKIPPED_DUPLICATE"
    assert second["skipped_as_duplicate"] is True
    assert second["message_sent"] is False
    assert len(line_client.messages) == 1


def test_phase1_mixed_v2_lane3_applies_existing_ticket_usage_penalty() -> None:
    """mixed_v2 の lane3 usage_penalty デッドコード修正を検証する。"""
    history = [
        [1, 2, 3, 4, 5, 6, 7],
        [8, 9, 10, 11, 12, 13, 14],
        [15, 16, 17, 18, 19, 20, 21],
        [22, 23, 24, 25, 26, 27, 28],
    ]
    main_scores = {n: 1.0 for n in range(1, 38)}
    strategy = MixedStrategyV2(build_default_mixed_v2_config())
    import random

    overlaps_without = []
    overlaps_with = []
    for seed in range(20):
        no_existing = strategy._generate_pair_weighted_ticket(
            main_score_map=main_scores,
            history=history,
            existing_tickets=[],
            rng=random.Random(seed),
        )
        heavy_existing = strategy._generate_pair_weighted_ticket(
            main_score_map=main_scores,
            history=history,
            existing_tickets=[[1, 2, 3, 4, 5, 6, 7]] * 4,
            rng=random.Random(seed),
        )
        overlaps_without.append(len(set(no_existing) & {1, 2, 3, 4, 5, 6, 7}))
        overlaps_with.append(len(set(heavy_existing) & {1, 2, 3, 4, 5, 6, 7}))

    assert sum(overlaps_with) < sum(overlaps_without)


def test_phase1_repair_missing_history_detects_and_plans_gaps() -> None:
    assert find_missing_draw_nos({10, 11, 14}) == [12, 13]
    existing = [
        {"lottery_type": "loto7", "draw_no": 695, "draw_date": "2026-09-18", "n1": 5, "n2": 6, "n3": 11, "n4": 16, "n5": 22, "n6": 24, "n7": 34, "b1": 15, "b2": 18},
        {"lottery_type": "loto7", "draw_no": 697, "draw_date": "2026-10-02", "n1": 1, "n2": 6, "n3": 12, "n4": 23, "n5": 28, "n6": 32, "n7": 36, "b1": 31, "b2": 34},
    ]
    backup = {
        696: {"lottery_type": "loto7", "draw_no": 696, "draw_date": "2026-09-25", "n1": 10, "n2": 11, "n3": 15, "n4": 16, "n5": 23, "n6": 24, "n7": 34, "b1": 14, "b2": 35, "source_url": ""},
    }
    plan = build_repair_plan(
        existing_rows=existing,
        backup_rows_by_draw=backup,
        lottery_type="loto7",
    )
    assert plan["missing_draw_nos"] == [696]
    assert len(plan["repairable_rows"]) == 1
    assert plan["repairable_rows"][0]["draw_no"] == 696
    assert plan["unresolved_draw_nos"] == []


# =============================================================================
# Phase 2: Disjoint Covering + Anti-Popularity EV Strategy (disjoint_ev_v1)
# =============================================================================


def test_phase2_disjoint_ev_loto6_covers_30_unique_zero_overlap_and_escapes_birthday() -> None:
    history = [
        [10, 17, 18, 24, 28, 41],
        [1, 22, 27, 28, 29, 35],
    ] * 50
    tickets = generate_predictions(
        number_scores=[],
        lottery_type="loto6",
        prediction_count=5,
        strategy="disjoint_ev_v1",
        seed=2166,
        target_draw=2166,
        history_limit=100,
        history=history,
    )

    assert len(tickets) == 5
    assert all(len(t) == 6 and t == sorted(t) for t in tickets)
    unique_nums = {n for t in tickets for n in t}
    assert len(unique_nums) == 30
    for a, b in combinations(tickets, 2):
        assert len(set(a) & set(b)) == 0
    # すべての口に32以上の非誕生日数字が含まれる
    assert all(any(n >= 32 for n in t) for t in tickets)

    # 再現性と回号差分の検証
    same = generate_predictions(
        number_scores=[],
        lottery_type="loto6",
        prediction_count=5,
        strategy="disjoint_ev_v1",
        seed=2166,
        target_draw=2166,
        history_limit=100,
        history=history,
    )
    next_draw = generate_predictions(
        number_scores=[],
        lottery_type="loto6",
        prediction_count=5,
        strategy="disjoint_ev_v1",
        seed=2167,
        target_draw=2167,
        history_limit=100,
        history=history,
    )
    assert tickets == same
    assert tickets != next_draw


def test_phase2_disjoint_ev_loto7_covers_35_unique_zero_overlap_and_escapes_birthday() -> None:
    history = [[2, 9, 12, 23, 26, 29, 36]] * 50
    tickets = generate_predictions(
        number_scores=[],
        lottery_type="loto7",
        prediction_count=5,
        strategy="disjoint_ev_v1",
        seed=709,
        target_draw=709,
        history_limit=100,
        history=history,
    )

    assert len(tickets) == 5
    assert all(len(t) == 7 and t == sorted(t) for t in tickets)
    unique_nums = {n for t in tickets for n in t}
    assert len(unique_nums) == 35
    for a, b in combinations(tickets, 2):
        assert len(set(a) & set(b)) == 0
    assert all(any(n >= 32 for n in t) for t in tickets)


def test_phase2_wheel_ev_v1_fixes_two_anchors_across_all_tickets() -> None:
    tickets = generate_predictions(
        number_scores=[],
        lottery_type="loto6",
        prediction_count=5,
        strategy="wheel_ev_v1",
        seed=2166,
        target_draw=2166,
    )
    assert len(tickets) == 5
    common = set(tickets[0])
    for t in tickets[1:]:
        common &= set(t)
    assert len(common) >= 2
    assert any(n >= 32 for n in common)


def test_phase2_anti_popularity_penalizes_crowded_patterns() -> None:
    crowded_birthday_ap = [5, 10, 15, 20, 25, 30]  # 全31以下 + 等差数列 + 下一桁偏り
    crowded_consecutive = [1, 2, 3, 4, 5, 6]
    crowded_month_zone = [1, 3, 5, 8, 11, 35]  # 32以上を含むが1〜12に5個集中
    crowded_grid10_diag = [1, 12, 23, 34, 29, 41]  # 10列グリッド斜め4個
    good_dispersed = [3, 14, 21, 28, 35, 42]
    # 等差数列・連番・10列グリッド偏りのない完全分散口
    clean_dispersed = [4, 15, 23, 30, 38, 41]

    s_ap = score_ticket_anti_popularity(crowded_birthday_ap, lottery_type="loto6")
    s_consec = score_ticket_anti_popularity(crowded_consecutive, lottery_type="loto6")
    s_month = score_ticket_anti_popularity(crowded_month_zone, lottery_type="loto6")
    s_diag = score_ticket_anti_popularity(crowded_grid10_diag, lottery_type="loto6")
    s_clean = score_ticket_anti_popularity(clean_dispersed, lottery_type="loto6")
    s_hist_exact = score_ticket_anti_popularity(
        clean_dispersed,
        lottery_type="loto6",
        historical_exact={tuple(clean_dispersed)},
    )

    assert s_clean > s_ap
    assert s_clean > s_consec
    assert s_clean > s_month
    assert s_clean > s_diag
    assert s_clean > 0.85
    assert s_clean < 1.0  # 1.0に張り付かず連続的に識別できること
    assert s_hist_exact < 0.01  # 過去1等一致は極端に減点される
    assert good_dispersed != clean_dispersed


# =============================================================================
# Phase 3: Carryover parsing, auto-evaluation loop, LINE feedback & clustered CI
# =============================================================================


def test_phase3_rakuten_extracts_carryover_amount() -> None:
    client = RakutenLotoClient()
    html = """
    <html><body>
      <table>
        <tr><td>第0709回</td><td>2026/12/25</td><td>1</td><td>5</td><td>11</td><td>18</td><td>24</td><td>32</td><td>36</td><td>9</td><td>27</td></tr>
      </table>
      <div>キャリーオーバー 1,234,567,800円</div>
    </body></html>
    """
    parsed = client._parse_latest_result_from_html(html, "loto7", "https://example.com/latest")
    assert parsed.draw_no == 709
    assert parsed.carryover_amount == 1_234_567_800
    assert client._extract_carryover_amount("キャリーオーバー なし") == 0


def test_phase3_end_to_end_local_auto_evaluation_and_line_feedback(tmp_path: Path) -> None:
    repo = LocalLotoRepository(
        base_path=str(tmp_path),
        table_loto6="loto6_history",
        table_loto7="loto7_history",
        prediction_runs_table="prediction_runs",
    )
    # 1. 第2164回までの履歴を投入
    repo.import_rows(
        "loto6",
        [
            {"lottery_type": "loto6", "draw_no": 2164, "draw_date": "2026-12-17", "n1": 1, "n2": 22, "n3": 27, "n4": 28, "n5": 29, "n6": 35, "b1": 11}
        ],
    )
    line_client = _FakeLineClient()
    gen_usecase = GenerateAndNotifyUseCase(
        repository=repo,
        line_client=line_client,
        logger=logging.getLogger(__name__),
    )

    # 2. 第2165回の予想を生成＆保存
    first_run = gen_usecase.execute(
        lottery_type="loto6",
        history_limit=10,
        prediction_count=5,
        line_user_id="user-1",
        notify_enabled=True,
        execution_id="exec-2165-pred",
        carryover_amount=450_000_000,
    )
    assert first_run["latest_draw_no"] == 2165
    assert "★高期待値回" in line_client.messages[0][1]
    assert "カバー数字: 30/43個（最大口間重複: 0）" in line_client.messages[0][1]

    # 3. 第2165回の公式当選結果を取り込む（1口目の先頭3数字を当てて5等にする）
    winning_3 = first_run["predictions"][0][:3]
    others = [n for n in range(1, 44) if n not in set(winning_3)][:3]
    bonus = next(n for n in range(1, 44) if n not in set(winning_3 + others))
    draw_2165 = LotoResult(
        lottery_type="loto6",
        draw_no=2165,
        draw_date="2026-12-21",
        main_numbers=sorted(winning_3 + others),
        bonus_numbers=[bonus],
        source_url="https://example.com",
    )
    buf = StringIO()
    serialize_results_to_csv([draw_2165], buf)
    storage = _FakeStorage()
    storage.upload_bytes("raw-bucket", "loto6/latest/latest.csv", buf.getvalue().encode("utf-8"))
    publisher = _RecordingPublisher()

    import_out = ImportLotoResultsToBQUseCase(
        settings=SimpleNamespace(),
        storage_client=storage,
        repository=repo,
        publisher=publisher,
    ).execute(
        ImportLotoResultsInput(
            lottery_type="loto6",
            gcs_uri="gs://raw-bucket/loto6/latest/latest.csv",
            execution_id="exec-2165-import",
            carryover_amount=0,
        )
    )
    assert import_out.inserted_rows == 1
    assert import_out.notified is True
    assert import_out.evaluated_runs == 1

    # 4. 次の予想（第2166回）のLINE通知に、第2165回の自動照合結果が添付される
    second_run = gen_usecase.execute(
        lottery_type="loto6",
        history_limit=10,
        prediction_count=5,
        line_user_id="user-1",
        notify_enabled=True,
        execution_id="exec-2166-pred",
        carryover_amount=0,
    )
    assert second_run["latest_draw_no"] == 2166
    second_msg = line_client.messages[1][1]
    assert "■前回結果（第2165回）" in second_msg
    assert "当選" in second_msg
    assert "直近1回成績:" in second_msg


def test_phase3_evaluation_helpers_and_theoretical_probs() -> None:
    eval_res = evaluate_prediction_run(
        execution_id="e1",
        lottery_type="loto7",
        draw_no=706,
        draw_date="2026-12-04",
        tickets=[[3, 9, 12, 21, 1, 2, 4], [5, 6, 7, 8, 10, 11, 13]],
        main_numbers=[3, 9, 12, 21, 25, 30, 35],
        bonus_numbers=[18, 24],
    )
    assert eval_res.best_prize == "5等相当"
    assert eval_res.winning_ticket_count == 1
    assert eval_res.estimated_payout == 1_400
    assert eval_res.total_cost == 600
    assert eval_res.unique_coverage == 14
    assert eval_res.avg_pairwise_overlap == 0.0

    assert "★高期待値回" in (format_carryover_notice("loto6", 350_000_000) or "")
    assert "なし" in (format_carryover_notice("loto7", 0) or "")
    feedback = format_evaluation_feedback({"latest": eval_res.to_storage_row(), "total_runs": 1, "winning_runs": 1, "win_rate": 1.0, "roi": 2.333})
    assert any("5等当選" in line for line in feedback)

    assert abs(theoretical_independent_run_win_prob("loto6", 5) - 0.12865) < 0.001
    assert abs(theoretical_independent_run_win_prob("loto7", 5) - 0.17725) < 0.001


def test_phase3_bigquery_repository_evaluation_graceful_fallback() -> None:
    class _FailingBQClient:
        def query(self, sql: str, job_config=None):
            del sql, job_config
            raise RuntimeError("Not found: Table prediction_evaluations")

        def insert_rows_json(self, table_id: str, rows):
            del table_id, rows
            return []

    repo = BigQueryLotoRepository(
        bq_client=_FailingBQClient(),
        project_id="p",
        dataset="d",
        table_loto6="loto6_history",
        table_loto7="loto7_history",
        prediction_runs_table="prediction_runs",
    )
    assert repo.has_prediction_run("loto6", 2166) is False
    assert repo.fetch_prediction_runs_for_draw("loto6", 2166) == []
    assert repo.save_prediction_evaluation({"lottery_type": "loto6", "draw_no": 2166, "execution_id": "e1"}) is False
    assert repo.fetch_evaluation_summary("loto6") == {}


def test_phase3_clustered_bootstrap_diff_clusters_by_draw() -> None:
    df_a = pd.DataFrame(
        [
            {"target_draw_no": d, "seed": s, "score": float(d % 3) + 1.0}
            for d in range(1, 21)
            for s in range(1, 6)
        ]
    )
    df_b = pd.DataFrame(
        [
            {"target_draw_no": d, "seed": s, "score": float(d % 3)}
            for d in range(1, 21)
            for s in range(1, 6)
        ]
    )
    res = clustered_bootstrap_diff(df_a, df_b, metric="score", n_boot=300)
    assert res["n_draws"] == 20
    assert res["diff_mean"] == 1.0
    assert res["ci_lower"] == 1.0
    assert res["ci_upper"] == 1.0


# =============================================================================
# Pre-merge enhancements: 7-ticket 42/43, >5 covering, CO fallback, actual payouts,
# dynamic sizing, drift monitor, and empirical payout calibrator
# =============================================================================


def test_premerge_loto6_7tickets_covers_42_of_43_zero_overlap_and_loto7_7tickets_covers_all_37() -> None:
    l6_tickets = generate_predictions(
        number_scores=[],
        lottery_type="loto6",
        prediction_count=7,
        strategy="disjoint_ev_v1",
        seed=2166,
        target_draw=2166,
    )
    assert len(l6_tickets) == 7
    assert len({n for t in l6_tickets for n in t}) == 42
    for a, b in combinations(l6_tickets, 2):
        assert len(set(a) & set(b)) == 0
    assert all(any(n >= 32 for n in t) for t in l6_tickets)

    l7_tickets = generate_predictions(
        number_scores=[],
        lottery_type="loto7",
        prediction_count=7,
        strategy="disjoint_ev_v1",
        seed=709,
        target_draw=709,
    )
    assert len(l7_tickets) == 7
    assert len({n for t in l7_tickets for n in t}) == 37
    max_ov = max(len(set(a) & set(b)) for a, b in combinations(l7_tickets, 2))
    assert max_ov <= 3


def test_premerge_fetch_merges_carryover_and_tier_payouts_from_monthly_catchup() -> None:
    latest_without_co = LotoResult(
        lottery_type="loto6",
        draw_no=2165,
        draw_date="2026-12-21",
        main_numbers=[10, 17, 18, 24, 28, 41],
        bonus_numbers=[31],
        source_url="https://example.com/latest",
        carryover_amount=None,
        tier_payouts=None,
    )
    monthly_with_co = LotoResult(
        lottery_type="loto6",
        draw_no=2165,
        draw_date="2026-12-21",
        main_numbers=[10, 17, 18, 24, 28, 41],
        bonus_numbers=[31],
        source_url="https://example.com/monthly",
        carryover_amount=521_051_660,
        tier_payouts={"4等相当": 8_400, "5等相当": 1_000},
    )

    class _FallbackClient:
        def fetch_latest_result(self, lottery_type: str) -> LotoResult:
            assert lottery_type == "loto6"
            return latest_without_co

        def fetch_history(self, lottery_type: str, start_date, end_date) -> list[LotoResult]:
            del lottery_type, start_date, end_date
            return [monthly_with_co]

    storage = _FakeStorage()
    publisher = _RecordingPublisher()
    out = FetchLotoResultsUseCase(
        settings=SimpleNamespace(gcp=SimpleNamespace(raw_bucket_name="raw-bucket")),
        loto_client=_FallbackClient(),
        storage_client=storage,
        publisher=publisher,
    ).execute(FetchLotoResultsInput(lottery_type="loto6", execution_id="exec-co-fallback"))

    assert out.carryover_amount == 521_051_660
    assert out.tier_payouts == {"4等相当": 8_400, "5等相当": 1_000}
    assert publisher.payloads[0]["carryover_amount"] == 521_051_660
    assert publisher.payloads[0]["tier_payouts"] == {"4等相当": 8_400, "5等相当": 1_000}


def test_premerge_rakuten_extracts_tier_payouts_and_import_uses_actual_payouts(tmp_path: Path) -> None:
    client = RakutenLotoClient()
    text = "1等 2口 246,410,700円 2等 8口 9,592,400円 3等 213口 389,000円 4等 10,351口 8,400円 5等 174,843口 1,000円"
    parsed_payouts = client._extract_tier_payouts(text, "loto6")
    assert parsed_payouts == {
        "1等相当": 246_410_700,
        "2等相当": 9_592_400,
        "3等相当": 389_000,
        "4等相当": 8_400,
        "5等相当": 1_000,
    }

    repo = LocalLotoRepository(
        base_path=str(tmp_path),
        table_loto6="loto6_history",
        table_loto7="loto7_history",
        prediction_runs_table="prediction_runs",
    )
    repo.save_prediction_run(
        {
            "execution_id": "pred-705",
            "lottery_type": "loto7",
            "latest_draw_no": 705,
            "draw_date": "2026-11-20",
            "strategy": "disjoint_ev_v1",
            "status": "SUCCESS",
            "predictions": [[3, 4, 7, 10, 1, 2, 5]],  # 本3個(3,4,7) + B1個(10) = 6等
        }
    )
    draw_705 = LotoResult(
        lottery_type="loto7",
        draw_no=705,
        draw_date="2026-11-27",
        main_numbers=[3, 4, 7, 11, 25, 31, 34],
        bonus_numbers=[10, 36],
        source_url="https://example.com",
    )
    buf = StringIO()
    serialize_results_to_csv([draw_705], buf)
    storage = _FakeStorage()
    storage.upload_bytes("raw-bucket", "loto7/latest/latest.csv", buf.getvalue().encode("utf-8"))

    ImportLotoResultsToBQUseCase(
        settings=SimpleNamespace(),
        storage_client=storage,
        repository=repo,
        publisher=_RecordingPublisher(),
    ).execute(
        ImportLotoResultsInput(
            lottery_type="loto7",
            gcs_uri="gs://raw-bucket/loto7/latest/latest.csv",
            execution_id="imp-705",
            tier_payouts={"6等相当": 900},
        )
    )
    summary = repo.fetch_evaluation_summary("loto7")
    assert summary["latest"]["strategy"] == "disjoint_ev_v1"
    assert summary["latest"]["payout_source"] == "actual"
    assert summary["latest"]["estimated_payout"] == 900
    assert len(repo.fetch_recent_draw_payouts("loto7")) == 1


def test_premerge_dynamic_sizing_boosts_loto6_to_7_on_high_carryover(tmp_path: Path) -> None:
    assert (
        resolve_dynamic_prediction_count(
            lottery_type="loto6",
            base_count=5,
            carryover_amount=400_000_000,
            enabled=True,
            boost_count=7,
            low_count=3,
        )
        == 7
    )
    assert (
        resolve_dynamic_prediction_count(
            lottery_type="loto6",
            base_count=5,
            carryover_amount=0,
            enabled=True,
            boost_count=7,
            low_count=3,
        )
        == 3
    )
    assert (
        resolve_dynamic_prediction_count(
            lottery_type="loto6",
            base_count=5,
            carryover_amount=400_000_000,
            enabled=False,
        )
        == 5
    )

    repo = LocalLotoRepository(
        base_path=str(tmp_path),
        table_loto6="loto6_history",
        table_loto7="loto7_history",
        prediction_runs_table="prediction_runs",
    )
    repo.import_rows(
        "loto6",
        [
            {"lottery_type": "loto6", "draw_no": 2165, "draw_date": "2026-12-21", "n1": 10, "n2": 17, "n3": 18, "n4": 24, "n5": 28, "n6": 41, "b1": 31}
        ],
    )
    line_client = _FakeLineClient()
    result = GenerateAndNotifyUseCase(
        repository=repo,
        line_client=line_client,
        logger=logging.getLogger(__name__),
    ).execute(
        lottery_type="loto6",
        history_limit=10,
        prediction_count=5,
        line_user_id="user-1",
        notify_enabled=True,
        execution_id="exec-dyn",
        carryover_amount=450_000_000,
        dynamic_sizing_enabled=True,
        carryover_boost_count=7,
        carryover_low_count=3,
    )
    assert result["prediction_count"] == 7
    assert "カバー数字: 42/43個（最大口間重複: 0）" in line_client.messages[0][1]


def test_premerge_drift_monitor_silent_on_uniform_and_alerts_on_bias() -> None:
    # 均等循環データ（全数字が同回数出現）→ アラートなし
    uniform_draws = [
        [((i * 6 + j) % 43) + 1 for j in range(6)]
        for i in range(129)
    ]
    normal_report = evaluate_draw_uniformity_drift(lottery_type="loto6", draws=uniform_draws)
    assert normal_report.alert_triggered is False
    assert normal_report.summary_text is None
    assert normal_report.p_value > 0.9

    # 極端に偏ったデータ → アラート発火
    biased_draws = [[1, 2, 3, 4, 5, 6]] * 120
    biased_report = evaluate_draw_uniformity_drift(lottery_type="loto6", draws=biased_draws)
    assert biased_report.alert_triggered is True
    assert biased_report.p_value < 0.001
    assert biased_report.summary_text is not None
    assert "統計偏り検知" in biased_report.summary_text


def test_premerge_empirical_payout_calibrator_increases_birthday_penalty_when_payouts_drop() -> None:
    records = []
    # 誕生日レンジのみの回は4等実配当が3,500円（理論6,800円より大幅低下）、
    # 高数字を含む分散回は4等実配当が9,500円（理論より高騰）となる合成データ
    for i in range(30):
        records.append(
            {
                "main_numbers": [1 + (i % 5), 6, 12, 18, 24, 30],
                "tier_payouts": {"4等相当": 3_500},
            }
        )
        records.append(
            {
                "main_numbers": [3 + (i % 4), 15, 22, 33, 38, 42],
                "tier_payouts": {"4等相当": 9_500},
            }
        )
    defaults = AntiPopularityWeights()
    cal = fit_anti_popularity_weights_from_payouts(
        lottery_type="loto6",
        payout_records=records,
        min_samples=30,
        base_weights=defaults,
    )
    assert cal.calibrated is True
    assert cal.sample_count == 60
    assert cal.feature_effects["all_birthday"] > 0
    assert cal.weights.birthday_all_under_31 > defaults.birthday_all_under_31


# =============================================================================
# Audit fixes (1-4): No col10/last_digit double-counting, Bonferroni drift,
# strategy persistence, BigQuery draw_payouts + live Ridge calibration
# =============================================================================


def test_audit1_last_digit_not_double_counted_with_col10() -> None:
    from src.domain.strategies.disjoint_ev import (
        DisjointEvConfig,
        _raw_ticket_anti_popularity_score,
    )

    cfg = DisjointEvConfig(
        anti_popularity_weights=AntiPopularityWeights(
            last_digit_cluster=0.22,
            grid10_line_cluster=0.18,
            grid10_diagonal_cluster=0.0,
            arithmetic_progression=0.0,
            consecutive_pairs=0.0,
            consecutive_run3=0.0,
            month_zone_cluster=0.0,
            parity_extreme=0.0,
            low_sum_bias=0.0,
            high_number_bonus=0.0,
        )
    )
    # 3つ同じ下一桁(4, 14, 24)を持つ口 vs 下一桁がすべて異なる口
    # high_count / month_zone / sum_ratio帯を揃えて last_digit 単独差を確認
    same_last_digit = [4, 14, 24, 33, 38, 41]
    distinct_last_digit = [5, 14, 26, 33, 38, 41]

    raw_same = _raw_ticket_anti_popularity_score(same_last_digit, lottery_type="loto6", config=cfg)
    raw_distinct = _raw_ticket_anti_popularity_score(distinct_last_digit, lottery_type="loto6", config=cfg)

    # 二重計上なら -0.40 (0.22 + 0.18) になるはずだが、解消後は -0.22 のみ
    diff = round(raw_distinct - raw_same, 6)
    assert abs(diff - 0.22) < 1e-6


def test_audit2_drift_monitor_uses_bonferroni_z_threshold_and_200_window() -> None:
    # 300回渡しても既定max_draws=200窓で評価され、ボンフェローニ閾値(>3.6)が使われる
    draws = [[((i * 6 + j) % 43) + 1 for j in range(6)] for i in range(300)]
    report = evaluate_draw_uniformity_drift(lottery_type="loto6", draws=draws)
    assert report.draw_count == 200
    assert report.z_threshold_used > 3.65
    assert report.alert_triggered is False


def test_audit3_bigquery_repository_persists_and_reads_strategy_with_fallback() -> None:
    class _StrategyBQClient:
        def __init__(self, fail_strategy_once: bool = False) -> None:
            self.fail_strategy_once = fail_strategy_once
            self.insert_calls: list[list[dict[str, object]]] = []
            self.queries: list[str] = []

        def insert_rows_json(self, table_id: str, rows: list[dict[str, object]]):
            del table_id
            self.insert_calls.append(rows)
            if self.fail_strategy_once and any("strategy" in r for r in rows):
                self.fail_strategy_once = False
                return [{"errors": [{"message": "no such field: strategy"}]}]
            return []

        def query(self, sql: str, job_config=None):
            del job_config
            self.queries.append(sql)
            class _Job:
                def result(self_inner):
                    return [
                        {
                            "execution_id": "exec-s1",
                            "draw_no": 2167,
                            "draw_date": "2026-12-24",
                            "strategy": "disjoint_ev_v1",
                            "prediction_index": 1,
                            "n1": 1, "n2": 8, "n3": 15, "n4": 22, "n5": 33, "n6": 41, "n7": None,
                        }
                    ]
            return _Job()

    client = _StrategyBQClient(fail_strategy_once=True)
    repo = BigQueryLotoRepository(
        bq_client=client,
        project_id="p",
        dataset="d",
        table_loto6="loto6_history",
        table_loto7="loto7_history",
        prediction_runs_table="prediction_runs",
    )
    repo.save_prediction_run(
        {
            "execution_id": "exec-s1",
            "lottery_type": "loto6",
            "latest_draw_no": 2167,
            "draw_date": "2026-12-21",
            "strategy": "disjoint_ev_v1",
            "status": "SUCCESS",
            "created_at": "2026-12-21T12:00:00+00:00",
            "predictions": [[1, 8, 15, 22, 33, 41]],
        }
    )
    # 1回目は strategy 付きで試行し、未追加エラー時は strategy を外して自動リトライする
    assert len(client.insert_calls) == 2
    assert client.insert_calls[0][0]["strategy"] == "disjoint_ev_v1"
    assert "strategy" not in client.insert_calls[1][0]

    runs = repo.fetch_prediction_runs_for_draw("loto6", 2167)
    assert len(runs) == 1
    assert runs[0]["strategy"] == "disjoint_ev_v1"


def test_audit4_bigquery_draw_payouts_and_live_calibration_in_usecase(tmp_path: Path) -> None:
    from tools.backfill_draw_payouts import results_to_payout_records

    # BigQueryLotoRepository の draw_payouts 保存・取得・フォールバックを検証
    class _PayoutBQClient:
        def __init__(self) -> None:
            self.rows: list[dict[str, object]] = []

        def query(self, sql: str, job_config=None):
            del job_config
            stored = list(self.rows)
            class _Job:
                def result(self_inner):
                    if "SELECT draw_no" in sql:
                        return [{"draw_no": r["draw_no"]} for r in stored]
                    return stored
            return _Job()

        def insert_rows_json(self, table_id: str, rows: list[dict[str, object]]):
            del table_id
            self.rows.extend(rows)
            return []

        def load_table_from_json(self, rows: list[dict[str, object]], table_id: str, job_config=None):
            del table_id, job_config
            self.rows.extend(rows)
            class _LoadJob:
                def result(self_inner):
                    return None
            return _LoadJob()

    bq_client = _PayoutBQClient()
    bq_repo = BigQueryLotoRepository(
        bq_client=bq_client,
        project_id="p",
        dataset="d",
        table_loto6="loto6_history",
        table_loto7="loto7_history",
        prediction_runs_table="prediction_runs",
        draw_payouts_table="draw_payouts",
    )
    saved = bq_repo.save_draw_payout(
        {
            "lottery_type": "loto6",
            "draw_no": 2160,
            "draw_date": "2026-12-03",
            "main_numbers": [3, 11, 19, 25, 34, 42],
            "tier_payouts": {"4等相当": 8_200, "5等相当": 1_000},
            "carryover_amount": 261_808_452,
        }
    )
    assert saved is True
    # 同一回号は冪等にスキップ
    assert bq_repo.save_draw_payout(
        {
            "lottery_type": "loto6",
            "draw_no": 2160,
            "draw_date": "2026-12-03",
            "main_numbers": [3, 11, 19, 25, 34, 42],
            "tier_payouts": {"4等相当": 8_200},
        }
    ) is False

    batch_inserted = bq_repo.save_draw_payouts_batch(
        "loto6",
        results_to_payout_records(
            [
                LotoResult(
                    lottery_type="loto6",
                    draw_no=2160,
                    draw_date="2026-12-03",
                    main_numbers=[3, 11, 19, 25, 34, 42],
                    bonus_numbers=[7],
                    source_url="https://example.com",
                    tier_payouts={"4等相当": 8_200},
                ),
                LotoResult(
                    lottery_type="loto6",
                    draw_no=2161,
                    draw_date="2026-12-07",
                    main_numbers=[2, 9, 17, 29, 36, 43],
                    bonus_numbers=[12],
                    source_url="https://example.com",
                    carryover_amount=521_051_660,
                    tier_payouts={"4等相当": 8_500},
                ),
            ],
            "loto6",
        ),
    )
    assert batch_inserted == 1
    fetched = bq_repo.fetch_recent_draw_payouts("loto6")
    assert len(fetched) == 2
    assert fetched[0]["tier_payouts"]["4等相当"] in {8_200, 8_500}

    # GenerateAndNotifyUseCase に実配当が30件以上ある場合、自動で校正が発火し通知へ反映される
    local_repo = LocalLotoRepository(
        base_path=str(tmp_path),
        table_loto6="loto6_history",
        table_loto7="loto7_history",
        prediction_runs_table="prediction_runs",
    )
    history_rows = [
        {
            "lottery_type": "loto6",
            "draw_no": 2000 + i,
            "draw_date": "2026-01-01",
            "n1": 1 + (i % 5),
            "n2": 8,
            "n3": 15,
            "n4": 22,
            "n5": 33,
            "n6": 41,
            "b1": 10,
        }
        for i in range(60)
    ]
    local_repo.import_rows("loto6", history_rows)
    payout_rows = []
    for i in range(30):
        payout_rows.append(
            {
                "lottery_type": "loto6",
                "draw_no": 2000 + i * 2,
                "draw_date": "2026-01-01",
                "main_numbers": [1 + (i % 5), 6, 12, 18, 24, 30],
                "tier_payouts": {"4等相当": 3_800},
            }
        )
        payout_rows.append(
            {
                "lottery_type": "loto6",
                "draw_no": 2001 + i * 2,
                "draw_date": "2026-01-04",
                "main_numbers": [3 + (i % 4), 15, 22, 33, 38, 42],
                "tier_payouts": {"4等相当": 9_400},
            }
        )
    local_repo.save_draw_payouts_batch("loto6", payout_rows)

    line_client = _FakeLineClient()
    res = GenerateAndNotifyUseCase(
        repository=local_repo,
        line_client=line_client,
        logger=logging.getLogger(__name__),
    ).execute(
        lottery_type="loto6",
        history_limit=50,
        prediction_count=5,
        line_user_id="user-1",
        notify_enabled=True,
        execution_id="exec-cal",
    )
    assert res["payout_calibrated"] is True
    assert res["payout_calibration_samples"] == 60
    assert "実配当自動校正済み（直近60回）" in line_client.messages[0][1]


def test_calibrator_shrinks_opposite_sign_patterns_below_half_and_detects_loto6_hot_signal() -> None:
    # 同一10番台4個を含む回の配当が理論値より高い（＝日本では不人気で高配当寄り）合成データ
    records = []
    for i in range(40):
        # 21-30 の同一10番台に4個固まり、配当は12,000円（理論6,800円より大幅高騰）
        records.append(
            {
                "draw_no": 1900 + i * 2,
                "main_numbers": [5, 21, 22, 25, 28, 39],
                "tier_payouts": {"4等相当": 12_000},
            }
        )
        # 分散した回は理論並みの6,800円
        records.append(
            {
                "draw_no": 1901 + i * 2,
                "main_numbers": [2 + (i % 4), 13, 19, 27, 34, 41],
                "tier_payouts": {"4等相当": 6_800},
            }
        )
    defaults = AntiPopularityWeights()
    cal = fit_anti_popularity_weights_from_payouts(
        lottery_type="loto6",
        payout_records=records,
        min_samples=30,
        base_weights=defaults,
    )
    assert cal.calibrated is True
    assert cal.feature_effects["grid10_row_excess"] < 0
    # min_ratio=0.0 緩和により 0.5x (=0.09) を下回って縮小できること
    assert cal.weights.grid10_line_cluster < defaults.grid10_line_cluster * 0.5
    # LOTO6 では Top10 中3個以上で学習信号が乗ること（0.0固定にならない）
    assert cal.feature_effects["hot_cluster_excess"] != 0.0


def test_evaluation_payout_source_marks_actual_on_zero_win_when_payouts_provided() -> None:
    ev_with_actual = evaluate_prediction_run(
        execution_id="e-zero-actual",
        lottery_type="loto6",
        draw_no=2167,
        draw_date="2026-12-28",
        tickets=[[7, 14, 16, 31, 33, 36]],
        main_numbers=[1, 9, 12, 14, 15, 16],
        bonus_numbers=[21],
        strategy="disjoint_ev_v1",
        actual_tier_payouts={"4等相当": 5_800, "5等相当": 1_000},
    )
    assert ev_with_actual.winning_ticket_count == 0
    assert ev_with_actual.payout_source == "actual"

    ev_without_actual = evaluate_prediction_run(
        execution_id="e-zero-est",
        lottery_type="loto6",
        draw_no=2167,
        draw_date="2026-12-28",
        tickets=[[7, 14, 16, 31, 33, 36]],
        main_numbers=[1, 9, 12, 14, 15, 16],
        bonus_numbers=[21],
        strategy="disjoint_ev_v1",
        actual_tier_payouts=None,
    )
    assert ev_without_actual.payout_source == "estimated"


def test_loto7_dynamic_sizing_keeps_5_on_high_carryover_and_reduces_to_3_on_zero() -> None:
    assert (
        resolve_dynamic_prediction_count(
            lottery_type="loto7",
            base_count=5,
            carryover_amount=1_200_000_000,
            enabled=True,
            boost_count=5,
            low_count=3,
        )
        == 5
    )
    assert (
        resolve_dynamic_prediction_count(
            lottery_type="loto7",
            base_count=5,
            carryover_amount=975_596_650,
            enabled=True,
            boost_count=5,
            low_count=3,
        )
        == 5
    )
    assert (
        resolve_dynamic_prediction_count(
            lottery_type="loto7",
            base_count=5,
            carryover_amount=0,
            enabled=True,
            boost_count=5,
            low_count=3,
        )
        == 3
    )



