from __future__ import annotations

from datetime import datetime, timedelta, timezone
from itertools import combinations
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.domain.drift_monitor import evaluate_draw_uniformity_drift
from src.domain.evaluation import (
    format_carryover_notice,
    format_evaluation_feedback,
    resolve_dynamic_prediction_count,
)
from src.domain.payout_calibrator import fit_anti_popularity_weights_from_payouts
from src.domain.prediction import generate_predictions
from src.domain.score_optimizer import OptimizerResult, optimize_score_weights
from src.domain.statistics import (
    ScoreWeights,
    calculate_bonus_number_scores,
    calculate_number_scores,
)
from src.domain.strategies.disjoint_ev import (
    DisjointEvConfig,
    build_default_disjoint_ev_config,
    build_default_wheel_ev_config,
)

# これらの戦略は ScoreWeights の小規模10回グリッドサーチを使用しないため、
# 無駄な計算と過学習を回避する。
_SKIP_WEIGHT_OPTIMIZER_STRATEGIES = {
    "disjoint_ev_v1",
    "wheel_ev_v1",
    "uniform_random",
    "disjoint_random",
    "mixed_v3",
    "mixed_v2",
    "mixed_v2_tuned",
    "mixed_loto6",
    "high_tier_v1",
}


class GenerateAndNotifyUseCase:
    """
    ビジネスロジック集約層 - 予想生成と LINE 通知のオーケストレーション

    【役割】
    - BigQuery（または LocalRepository）から当せん履歴を取得
    - 指定戦略（デフォルト: disjoint_ev_v1）で予想番号を生成
    - 同一回号への重複通知を冪等ガードで防止
    - キャリーオーバー案内と前回結果フィードバックを含めて LINE で通知
    - 監査・自動照合用に BigQuery へ結果を保存
    """

    def __init__(
        self,
        repository,
        line_client,
        logger,
        timezone_name: str = "Asia/Tokyo",
    ) -> None:
        self.repository = repository
        self.line_client = line_client
        self.logger = logger
        self.timezone_name = timezone_name

    def execute(
        self,
        lottery_type: str,
        history_limit: int,
        prediction_count: int,
        line_user_id: str,
        notify_enabled: bool = True,
        execution_id: str | None = None,
        latest_draw_no: int | None = None,
        latest_draw_date: str | None = None,
        strategy: str | None = None,
        seed: int | None = None,
        carryover_amount: int | None = None,
        allow_duplicate: bool = False,
        dynamic_sizing_enabled: bool = False,
        carryover_boost_count: int | None = None,
        carryover_low_count: int | None = None,
    ) -> dict[str, object]:
        normalized_lottery_type = str(lottery_type).strip().lower()
        resolved_strategy = self._resolve_strategy(normalized_lottery_type, strategy)

        if normalized_lottery_type not in {"loto6", "loto7"}:
            raise ValueError("lottery_type must be loto6 or loto7")

        execution_id = execution_id or str(uuid4())

        if prediction_count <= 0:
            raise ValueError("prediction_count must be greater than 0")
        if history_limit <= 0:
            raise ValueError("history_limit must be greater than 0")
        if notify_enabled and not line_user_id:
            raise ValueError("line_user_id is required when notify_enabled is True")

        history_rows = self._fetch_history_rows(normalized_lottery_type, history_limit)

        if not history_rows:
            raise ValueError(f"no history found for {normalized_lottery_type}")

        try:
            resolved_draw_no = (
                latest_draw_no
                if latest_draw_no is not None
                else self._latest_draw_no(history_rows)
            )
            # Predictions target the next draw after the latest known draw.
            target_draw_no = (int(resolved_draw_no) + 1) if resolved_draw_no is not None else None
            resolved_draw_date = (
                latest_draw_date
                if latest_draw_date is not None
                else self._latest_draw_date(history_rows)
            )

            # Phase 1: 同一回号への重複通知を防止する冪等チェック
            if (
                notify_enabled
                and not allow_duplicate
                and target_draw_no is not None
                and hasattr(self.repository, "has_prediction_run")
                and self.repository.has_prediction_run(normalized_lottery_type, target_draw_no)
            ):
                self.logger.info(
                    "Skipped duplicate prediction notification. execution_id=%s "
                    "lottery_type=%s target_draw_no=%s",
                    execution_id,
                    normalized_lottery_type,
                    target_draw_no,
                )
                return {
                    "execution_id": execution_id,
                    "history_count": len(history_rows),
                    "prediction_count": 0,
                    "predictions": [],
                    "message": "",
                    "latest_draw_no": target_draw_no,
                    "latest_draw_date": resolved_draw_date,
                    "strategy": resolved_strategy,
                    "seed": seed,
                    "status": "SKIPPED_DUPLICATE",
                    "skipped_as_duplicate": True,
                    "message_sent": False,
                }

            draws = self._extract_draws(history_rows, normalized_lottery_type)

            # 過去1等完全一致回避・一様性ドリフト監視（既定200回）は、
            # 対応リポジトリから広域履歴（最大2000回）を取得して参照不足を防ぐ。
            audit_rows = self._fetch_audit_history_rows(
                normalized_lottery_type,
                fallback_rows=history_rows,
            )
            audit_draws = (
                self._extract_draws(audit_rows, normalized_lottery_type)
                if audit_rows is not history_rows
                else draws
            )

            effective_prediction_count = resolve_dynamic_prediction_count(
                lottery_type=normalized_lottery_type,
                base_count=prediction_count,
                carryover_amount=carryover_amount,
                enabled=dynamic_sizing_enabled,
                boost_count=carryover_boost_count,
                low_count=carryover_low_count,
            )

            if resolved_strategy in _SKIP_WEIGHT_OPTIMIZER_STRATEGIES:
                tuned = OptimizerResult(weights=ScoreWeights(), score=0.0, evaluated_rounds=0)
            else:
                tuned = optimize_score_weights(
                    draws=draws,
                    lottery_type=normalized_lottery_type,
                    prediction_count=effective_prediction_count,
                    backtest_rounds=min(20, max(8, len(draws) // 10)),
                    min_train_draws=min(80, max(40, history_limit // 2)),
                )

            number_scores = calculate_number_scores(draws, weights=tuned.weights)

            bonus_scores = None
            if normalized_lottery_type == "loto7":
                bonus_draws = self._extract_bonus_draws(history_rows, normalized_lottery_type)
                bonus_scores = calculate_bonus_number_scores(bonus_draws, weights=tuned.weights)

            # 実配当データ蓄積（draw_payouts）が十分（30回以上）あれば、
            # Ridge回帰で非人気ペナルティ重みを自動キャリブレーションして適用する。
            calibrated_config: DisjointEvConfig | None = None
            payout_calibrated = False
            payout_calibration_samples = 0
            if resolved_strategy in {"disjoint_ev_v1", "wheel_ev_v1"} and hasattr(
                self.repository, "fetch_recent_draw_payouts"
            ):
                try:
                    payout_records = self.repository.fetch_recent_draw_payouts(
                        normalized_lottery_type,
                        limit=300,
                    )
                    if payout_records:
                        base_cfg = (
                            build_default_wheel_ev_config()
                            if resolved_strategy == "wheel_ev_v1"
                            else build_default_disjoint_ev_config()
                        )
                        cal = fit_anti_popularity_weights_from_payouts(
                            lottery_type=normalized_lottery_type,
                            payout_records=payout_records,
                            base_weights=base_cfg.anti_popularity_weights,
                        )
                        payout_calibration_samples = cal.sample_count
                        if cal.calibrated:
                            payout_calibrated = True
                            calibrated_config = DisjointEvConfig(
                                mode=base_cfg.mode,
                                candidate_sets=base_cfg.candidate_sets,
                                anchor_count=base_cfg.anchor_count,
                                high_number_floor=base_cfg.high_number_floor,
                                max_latest_echo_per_ticket=base_cfg.max_latest_echo_per_ticket,
                                max_hot_cluster_per_ticket=base_cfg.max_hot_cluster_per_ticket,
                                anti_popularity_weights=cal.weights,
                            )
                            self.logger.info(
                                "Applied empirical payout calibration. lottery_type=%s "
                                "samples=%d effects=%s",
                                normalized_lottery_type,
                                cal.sample_count,
                                cal.feature_effects,
                            )
                except Exception as exc:
                    self.logger.warning(
                        "Payout calibration skipped due to error; using default weights. "
                        "lottery_type=%s error=%s",
                        normalized_lottery_type,
                        exc,
                    )

            # Phase 1: 回号ごとに決定論的かつ固有の乱数シードを確実に伝達する
            resolved_seed = seed if seed is not None else (target_draw_no or 0)

            strategy_history = (
                audit_draws if resolved_strategy in {"disjoint_ev_v1", "wheel_ev_v1"} else draws
            )
            gen_kwargs: dict[str, object] = {
                "number_scores": number_scores,
                "lottery_type": normalized_lottery_type,
                "prediction_count": effective_prediction_count,
                "strategy": resolved_strategy,
                "seed": resolved_seed,
                "bonus_scores": bonus_scores,
                "history": strategy_history,
                "target_draw": target_draw_no or 0,
                "history_limit": history_limit,
            }
            if calibrated_config is not None:
                gen_kwargs["disjoint_ev_config"] = calibrated_config

            predictions = generate_predictions(**gen_kwargs)

            drift_report = evaluate_draw_uniformity_drift(
                lottery_type=normalized_lottery_type,
                draws=audit_draws,
            )

            evaluation_summary = (
                self.repository.fetch_evaluation_summary(normalized_lottery_type)
                if hasattr(self.repository, "fetch_evaluation_summary")
                else {}
            )

            message = self._build_message(
                lottery_type=normalized_lottery_type,
                draw_no=target_draw_no,
                history_count=len(history_rows),
                predictions=predictions,
                strategy=resolved_strategy,
                carryover_amount=carryover_amount,
                evaluation_summary=evaluation_summary,
                drift_alert_text=drift_report.summary_text,
                payout_calibration_samples=(
                    payout_calibration_samples if payout_calibrated else 0
                ),
            )

            if notify_enabled:
                self._send_line_message(line_user_id, message)

            run_payload = {
                "execution_id": execution_id,
                "lottery_type": normalized_lottery_type,
                "history_limit": history_limit,
                "history_count": len(history_rows),
                "prediction_count": len(predictions),
                "predictions": predictions,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "status": "SUCCESS" if notify_enabled else "DRY_RUN",
                "latest_draw_no": target_draw_no,
                "draw_date": resolved_draw_date,
                "strategy": resolved_strategy,
                "seed": resolved_seed,
                "carryover_amount": carryover_amount,
                "score_weights": {
                    "frequency": tuned.weights.frequency,
                    "recent": tuned.weights.recent,
                    "recency": tuned.weights.recency,
                },
                "optimizer_score": tuned.score,
                "optimizer_rounds": tuned.evaluated_rounds,
            }

            self.repository.save_prediction_run(run_payload)

            self.logger.info(
                "Generated predictions. execution_id=%s lottery_type=%s "
                "target_draw_no=%s history_limit=%s prediction_count=%s strategy=%s "
                "seed=%s carryover=%s optimizer_score=%.3f optimizer_rounds=%s",
                execution_id,
                normalized_lottery_type,
                target_draw_no,
                history_limit,
                len(predictions),
                resolved_strategy,
                resolved_seed,
                carryover_amount,
                tuned.score,
                tuned.evaluated_rounds,
            )

            return {
                "execution_id": execution_id,
                "history_count": len(history_rows),
                "prediction_count": len(predictions),
                "predictions": predictions,
                "message": message,
                "latest_draw_no": target_draw_no,
                "latest_draw_date": resolved_draw_date,
                "strategy": resolved_strategy,
                "seed": resolved_seed,
                "carryover_amount": carryover_amount,
                "payout_calibrated": payout_calibrated,
                "payout_calibration_samples": payout_calibration_samples,
                "drift_alert": drift_report.alert_triggered,
                "drift_p_value": drift_report.p_value,
                "skipped_as_duplicate": False,
                "message_sent": notify_enabled,
                "score_weights": {
                    "frequency": tuned.weights.frequency,
                    "recent": tuned.weights.recent,
                    "recency": tuned.weights.recency,
                },
                "optimizer_score": tuned.score,
                "optimizer_rounds": tuned.evaluated_rounds,
            }

        except Exception as exc:
            self.logger.exception(
                "Failed to generate or notify predictions. "
                "status=%s execution_id=%s lottery_type=%s latest_draw_no=%s "
                "strategy=%s error_message=%s",
                "FAILED",
                execution_id,
                normalized_lottery_type,
                self._latest_draw_no(history_rows),
                resolved_strategy,
                str(exc),
            )
            raise

    def _resolve_strategy(self, lottery_type: str, strategy: str | None) -> str:
        if strategy:
            return str(strategy).strip().lower()
        # Phase 2: 5口合算の当選回率最大化（完全非重複Disjoint）＋パリミュチュエル
        # 非人気EV最適化を行う disjoint_ev_v1 を LOTO6 / LOTO7 共通の標準戦略とする。
        if lottery_type in {"loto6", "loto7"}:
            return "disjoint_ev_v1"
        return "default"

    def _latest_draw_no(self, history_rows: list[dict[str, object]]) -> int | None:
        if not history_rows:
            return None

        draw_no = history_rows[0].get("draw_no")
        return int(draw_no) if draw_no is not None else None

    def _latest_draw_date(self, history_rows: list[dict[str, object]]) -> str | None:
        if not history_rows:
            return None

        draw_date = history_rows[0].get("draw_date")
        return str(draw_date) if draw_date is not None else None

    def _fetch_audit_history_rows(
        self,
        lottery_type: str,
        *,
        fallback_rows: list[dict[str, object]],
        limit: int = 2000,
    ) -> list[dict[str, object]]:
        if not hasattr(self.repository, "fetch_audit_history_rows"):
            return fallback_rows
        try:
            rows = list(self.repository.fetch_audit_history_rows(lottery_type, limit=limit))
            return rows if len(rows) >= len(fallback_rows) else fallback_rows
        except Exception as exc:
            self.logger.warning(
                "fetch_audit_history_rows failed; falling back to history_limit window. "
                "lottery_type=%s error=%s",
                lottery_type,
                exc,
            )
            return fallback_rows

    def _fetch_history_rows(
        self,
        lottery_type: str,
        limit: int,
    ) -> list[dict[str, object]]:
        if hasattr(self.repository, "fetch_recent_history_rows"):
            return list(self.repository.fetch_recent_history_rows(lottery_type, limit))

        draws = self.repository.fetch_recent_draws(
            lottery_type=lottery_type,
            limit=limit,
        )

        pick_count = 6 if lottery_type == "loto6" else 7
        rows: list[dict[str, object]] = []

        for draw in draws:
            row = {
                f"n{index + 1}": draw[index]
                for index in range(pick_count)
            }
            rows.append(row)

        return rows

    def _extract_draws(
        self,
        history_rows: list[dict[str, object]],
        lottery_type: str,
    ) -> list[list[int]]:
        pick_count = 6 if lottery_type == "loto6" else 7
        draws: list[list[int]] = []

        for row in history_rows:
            draw: list[int] = []

            for index in range(1, pick_count + 1):
                value = row.get(f"n{index}")

                if value is None:
                    raise ValueError(f"history row is missing n{index}: {row}")

                draw.append(int(value))

            draws.append(draw)

        return draws

    def _extract_bonus_draws(
        self,
        history_rows: list[dict[str, object]],
        lottery_type: str,
    ) -> list[list[int]]:
        bonus_count = 1 if lottery_type == "loto6" else 2
        draws: list[list[int]] = []

        for row in history_rows:
            bonus_draw: list[int] = []

            for index in range(1, bonus_count + 1):
                value = row.get(f"b{index}")
                if value is None:
                    continue
                bonus_draw.append(int(value))

            draws.append(bonus_draw)

        return draws

    def _send_line_message(self, user_id: str, message: str) -> None:
        self.line_client.push_message(user_id, message)

    def _build_message(
        self,
        lottery_type: str,
        draw_no: int | None,
        history_count: int,
        predictions: list[list[int]],
        strategy: str,
        carryover_amount: int | None = None,
        evaluation_summary: dict[str, object] | None = None,
        drift_alert_text: str | None = None,
        payout_calibration_samples: int = 0,
    ) -> str:
        now_text = datetime.now(self._resolve_timezone()).strftime("%Y-%m-%d %H:%M:%S")
        draw_no_text = f"第{draw_no}回" if draw_no is not None else "回号不明"
        max_number = 43 if lottery_type == "loto6" else 37
        unique_count = len({num for ticket in predictions for num in ticket})
        overlaps = [len(set(a) & set(b)) for a, b in combinations(predictions, 2)]
        max_overlap = max(overlaps, default=0)

        lines = [
            f"{lottery_type.upper()} 予想",
            f"回号: {draw_no_text}",
            f"実行日時: {now_text}",
            f"対象履歴: 直近{history_count}件",
            f"予想口数: {len(predictions)}口",
            f"戦略: {strategy}",
            f"カバー数字: {unique_count}/{max_number}個（最大口間重複: {max_overlap}）",
        ]

        if payout_calibration_samples > 0:
            lines.append(f"非人気重み: 実配当自動校正済み（直近{payout_calibration_samples}回）")

        carryover_line = format_carryover_notice(lottery_type, carryover_amount)
        if carryover_line:
            lines.append(carryover_line)
        if drift_alert_text:
            lines.append(drift_alert_text)

        lines.append("")

        for index, numbers in enumerate(predictions, start=1):
            lines.append(f"{index}口目: {' '.join(str(number) for number in numbers)}")

        feedback_lines = format_evaluation_feedback(evaluation_summary)
        if feedback_lines:
            lines.append("")
            lines.extend(feedback_lines)

        return "\n".join(lines)

    def _resolve_timezone(self):
        try:
            return ZoneInfo(self.timezone_name)
        except ZoneInfoNotFoundError:
            if self.timezone_name == "Asia/Tokyo":
                return timezone(timedelta(hours=9))
            return timezone.utc
