from __future__ import annotations

from uuid import uuid4
from dataclasses import dataclass
from io import StringIO
from datetime import datetime, date, timedelta
from typing import Any
import logging

from src.domain.evaluation import evaluate_prediction_run
from src.infrastructure.serializer.loto_csv import parse_csv_to_rows

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ImportLotoResultsInput:
    lottery_type: str
    gcs_uri: str
    publish_notify_message: bool = True
    execution_id: str | None = None
    carryover_amount: int | None = None
    tier_payouts: dict[str, int] | None = None
    publish_only_when_inserted: bool = True


@dataclass(frozen=True)
class ImportLotoResultsOutput:
    execution_id: str
    lottery_type: str
    total_rows: int
    inserted_rows: int
    skipped_rows: int
    gcs_uri: str
    draw_no: int | None = None
    draw_date: str | None = None
    notified: bool = False
    evaluated_runs: int = 0
    carryover_amount: int | None = None


class ImportLotoResultsToBQUseCase:
    def __init__(self, settings, storage_client, repository, publisher=None) -> None:
        self.settings = settings
        self.storage_client = storage_client
        self.repository = repository
        self.publisher = publisher

    def execute(self, command: ImportLotoResultsInput) -> ImportLotoResultsOutput:
        lottery_type = self._validate_lottery_type(command.lottery_type)
        execution_id = command.execution_id or str(uuid4())
        bucket_name, blob_name = self._parse_gcs_uri(command.gcs_uri)

        csv_text = self._download_csv_text(bucket_name, blob_name)
        rows = parse_csv_to_rows(StringIO(csv_text))
        if not rows:
            raise ValueError("No rows found in CSV")

        # DEBUG: Log CSV rows and draw_date values
        logger.info("DEBUG execute: CSV parsed %d rows", len(rows))
        for i, row in enumerate(rows[:3]):
            logger.info(
                "DEBUG execute: rows[%d] draw_date=%r (type=%s) full_row=%s",
                i,
                row.get("draw_date"),
                type(row.get("draw_date")).__name__,
                row,
            )

        filtered_rows = [row for row in rows if str(row.get("lottery_type") or "").strip().lower() == lottery_type]
        if not filtered_rows:
            raise ValueError(f"No rows matched lottery_type={lottery_type}")

        draw_nos = [int(row["draw_no"]) for row in filtered_rows if row.get("draw_no") is not None]
        if hasattr(self.repository, "fetch_existing_draw_nos"):
            existing_draw_nos = self.repository.fetch_existing_draw_nos(lottery_type=lottery_type, draw_nos=draw_nos)
        else:
            # 互換性確保のためのフォールバック。BigQuery 実装が新メソッドを持つ場合はそちらを優先する。
            recent_rows = self.repository.fetch_recent_history_rows(lottery_type=lottery_type, limit=5000)
            existing_draw_nos = {
                int(row.get("draw_no"))
                for row in recent_rows
                if row.get("draw_no") is not None
            }

        insert_rows = [
            row
            for row in filtered_rows
            if row.get("draw_no") is not None and int(row["draw_no"]) not in existing_draw_nos
        ]

        inserted_count = 0
        if insert_rows:
            for row in insert_rows:
                self._normalize_draw_date(row)
            result = self.repository.import_rows(lottery_type=lottery_type, rows=insert_rows)
            inserted_count = int(result.get("inserted_rows") or len(insert_rows))

        skipped_count = len(filtered_rows) - inserted_count
        latest_row = max(filtered_rows, key=lambda row: int(row.get("draw_no") or 0))
        latest_draw_no = int(latest_row["draw_no"]) if latest_row.get("draw_no") is not None else None
        if inserted_count > 0 and command.tier_payouts and latest_draw_no is not None:
            self._save_draw_payout_if_supported(
                lottery_type=lottery_type,
                latest_row=latest_row,
                tier_payouts=command.tier_payouts,
                carryover_amount=command.carryover_amount,
            )
        evaluated_runs = (
            self._evaluate_inserted_draws(
                lottery_type,
                insert_rows,
                latest_draw_no=latest_draw_no,
                latest_tier_payouts=command.tier_payouts,
            )
            if inserted_count > 0
            else 0
        )

        should_publish = (
            command.publish_notify_message
            and self.publisher is not None
            and (inserted_count > 0 or not command.publish_only_when_inserted)
        )
        notified = False
        if should_publish:
            notify_payload: dict[str, Any] = {
                "execution_id": execution_id,
                "lottery_type": lottery_type,
                "gcs_uri": command.gcs_uri,
                "draw_no": latest_row.get("draw_no"),
                "draw_date": latest_row.get("draw_date"),
            }
            if command.carryover_amount is not None:
                notify_payload["carryover_amount"] = int(command.carryover_amount)
            self._publish(notify_payload)
            notified = True
        elif command.publish_notify_message and inserted_count == 0:
            logger.info(
                "No new history rows inserted; skipping notify publish to prevent duplicate notification. "
                "execution_id=%s lottery_type=%s draw_no=%s",
                execution_id,
                lottery_type,
                latest_row.get("draw_no"),
            )

        return ImportLotoResultsOutput(
            execution_id=execution_id,
            lottery_type=lottery_type,
            total_rows=len(filtered_rows),
            inserted_rows=inserted_count,
            skipped_rows=skipped_count,
            gcs_uri=command.gcs_uri,
            draw_no=int(latest_row["draw_no"]) if latest_row.get("draw_no") is not None else None,
            draw_date=latest_row.get("draw_date") or None,
            notified=notified,
            evaluated_runs=evaluated_runs,
            carryover_amount=command.carryover_amount,
        )

    def _save_draw_payout_if_supported(
        self,
        *,
        lottery_type: str,
        latest_row: dict[str, Any],
        tier_payouts: dict[str, int],
        carryover_amount: int | None,
    ) -> None:
        if not hasattr(self.repository, "save_draw_payout"):
            return
        pick_count = 6 if lottery_type == "loto6" else 7
        main_numbers = [
            int(latest_row[f"n{i}"])
            for i in range(1, pick_count + 1)
            if latest_row.get(f"n{i}") is not None
        ]
        if len(main_numbers) != pick_count:
            return
        try:
            self.repository.save_draw_payout(
                {
                    "lottery_type": lottery_type,
                    "draw_no": int(latest_row["draw_no"]),
                    "draw_date": str(latest_row.get("draw_date") or ""),
                    "main_numbers": main_numbers,
                    "tier_payouts": dict(tier_payouts),
                    "carryover_amount": carryover_amount,
                }
            )
        except Exception as exc:
            logger.warning(
                "save_draw_payout skipped/failed. lottery_type=%s draw_no=%s error=%s",
                lottery_type,
                latest_row.get("draw_no"),
                exc,
            )

    def _evaluate_inserted_draws(
        self,
        lottery_type: str,
        inserted_rows: list[dict[str, Any]],
        *,
        latest_draw_no: int | None = None,
        latest_tier_payouts: dict[str, int] | None = None,
    ) -> int:
        if not inserted_rows:
            return 0
        if not hasattr(self.repository, "fetch_prediction_runs_for_draw"):
            return 0
        if not hasattr(self.repository, "save_prediction_evaluation"):
            return 0

        pick_count = 6 if lottery_type == "loto6" else 7
        bonus_count = 1 if lottery_type == "loto6" else 2
        saved_count = 0

        for row in inserted_rows:
            draw_no = row.get("draw_no")
            if draw_no is None:
                continue
            try:
                main_numbers = [int(row[f"n{i}"]) for i in range(1, pick_count + 1) if row.get(f"n{i}") is not None]
                bonus_numbers = [int(row[f"b{i}"]) for i in range(1, bonus_count + 1) if row.get(f"b{i}") is not None]
                if len(main_numbers) != pick_count:
                    continue

                actual_payouts = (
                    latest_tier_payouts
                    if latest_tier_payouts and latest_draw_no is not None and int(draw_no) == latest_draw_no
                    else None
                )
                prediction_runs = self.repository.fetch_prediction_runs_for_draw(
                    lottery_type=lottery_type,
                    draw_no=int(draw_no),
                )
                for pred_run in prediction_runs:
                    tickets = pred_run.get("tickets") or []
                    if not tickets:
                        continue
                    evaluation = evaluate_prediction_run(
                        execution_id=str(pred_run.get("execution_id") or ""),
                        lottery_type=lottery_type,
                        draw_no=int(draw_no),
                        draw_date=str(row.get("draw_date") or ""),
                        tickets=tickets,
                        main_numbers=main_numbers,
                        bonus_numbers=bonus_numbers,
                        strategy=pred_run.get("strategy"),
                        actual_tier_payouts=actual_payouts,
                    )
                    if self.repository.save_prediction_evaluation(evaluation.to_storage_row()):
                        saved_count += 1
            except Exception as exc:
                logger.warning(
                    "Post-draw auto-evaluation failed for draw_no=%s lottery_type=%s error=%s",
                    draw_no,
                    lottery_type,
                    exc,
                )

        return saved_count

    def _download_csv_text(self, bucket_name: str, blob_name: str) -> str:
        # storage 実装ごとの差異をここで吸収しておくと、usecase 側は
        # local/GCS の実体を意識せず同じコードパスで実行できる。
        if hasattr(self.storage_client, "download_text"):
            return self.storage_client.download_text(bucket_name, blob_name)

        if hasattr(self.storage_client, "download_bytes"):
            return self.storage_client.download_bytes(bucket_name, blob_name).decode("utf-8")

        raise ValueError("storage_client must provide download_text(...) or download_bytes(...)")

    def _publish(self, payload: dict[str, Any]) -> None:
        # publisher のメソッド差を吸収しておくと、Cloud Pub/Sub と
        # ローカル noop の差を entry point 側へ漏らさずに済む。
        if hasattr(self.publisher, "publish_json"):
            self.publisher.publish_json(payload)
            return

        if hasattr(self.publisher, "publish"):
            self.publisher.publish(payload)
            return

        raise ValueError("publisher must provide publish_json(payload) or publish(payload)")

    def _validate_lottery_type(self, lottery_type: str) -> str:
        normalized = str(lottery_type).strip().lower()
        if normalized not in {"loto6", "loto7"}:
            raise ValueError("lottery_type must be loto6 or loto7")
        return normalized

    def _parse_gcs_uri(self, uri: str) -> tuple[str, str]:
        if not str(uri).startswith("gs://"):
            raise ValueError(f"gcs_uri must start with gs://: {uri}")

        path = uri[len("gs://") :]
        if "/" not in path:
            raise ValueError(f"invalid gcs_uri: {uri}")

        bucket_name, blob_name = path.split("/", 1)
        if not bucket_name or not blob_name:
            raise ValueError(f"invalid gcs_uri: {uri}")

        return bucket_name, blob_name

    def _normalize_draw_date(self, row: dict[str, Any]) -> None:
        raw_draw_date = row.get("draw_date")
        if raw_draw_date is None:
            return

        # 文字列チェック（ISO形式YYYY-MM-DDは変更不要）
        if isinstance(raw_draw_date, str):
            draw_date = raw_draw_date.strip()
            if len(draw_date) == 10 and draw_date[4] == "-" and draw_date[7] == "-":
                return  # 既にISO形式

            # YYYYMMDD形式を変換
            if len(draw_date) == 8 and draw_date.isdigit():
                try:
                    normalized = datetime.strptime(draw_date, "%Y%m%d").date().isoformat()
                    row["draw_date"] = normalized
                    logger.info("DEBUG _normalize_draw_date: converted YYYYMMDD %r to %r", draw_date, normalized)
                except Exception as e:
                    logger.warning("DEBUG _normalize_draw_date: failed to parse YYYYMMDD %r: %s", draw_date, e)
                return

            # 数字文字列を整数として解釈（Unix epoch days）
            if draw_date.isdigit():
                try:
                    days_since_epoch = int(draw_date)
                    epoch = date(1970, 1, 1)
                    result_date = epoch + timedelta(days=days_since_epoch)
                    row["draw_date"] = result_date.isoformat()
                    logger.info("DEBUG _normalize_draw_date: converted epoch days %r to %r", draw_date, result_date.isoformat())
                except Exception as e:
                    logger.warning("DEBUG _normalize_draw_date: failed to parse epoch days %r: %s", draw_date, e)
                return

            # 解析不能な文字列はそのままにする（BigQuery側でエラー）
            logger.warning(
                "DEBUG _normalize_draw_date: unrecognized string format: %r",
                raw_draw_date,
            )
            return

        # 整数型の場合（Unix epoch days）
        if isinstance(raw_draw_date, int):
            try:
                epoch = date(1970, 1, 1)
                result_date = epoch + timedelta(days=raw_draw_date)
                row["draw_date"] = result_date.isoformat()
                logger.info("DEBUG _normalize_draw_date: converted int epoch days %r to %r", raw_draw_date, result_date.isoformat())
            except Exception as e:
                logger.warning("DEBUG _normalize_draw_date: failed to convert int epoch days %r: %s", raw_draw_date, e)
            return

        # その他の型は警告して無視
        logger.warning("DEBUG _normalize_draw_date: unexpected type for draw_date: %r (type=%s)", raw_draw_date, type(raw_draw_date).__name__)
