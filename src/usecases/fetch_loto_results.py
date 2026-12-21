from __future__ import annotations

import logging
from dataclasses import dataclass, is_dataclass, replace
from datetime import date, datetime, timedelta
from io import StringIO
from typing import Any
from uuid import uuid4

from src.infrastructure.serializer.loto_csv import serialize_results_to_csv

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FetchLotoResultsInput:
    lottery_type: str
    output_path: str | None = None
    publish_import_message: bool = True
    execution_id: str | None = None
    catchup_days: int = 35


@dataclass(frozen=True)
class FetchLotoResultsOutput:
    execution_id: str
    lottery_type: str
    result_count: int
    output_uri: str
    draw_no: int | None
    draw_date: str
    carryover_amount: int | None = None
    tier_payouts: dict[str, int] | None = None


class FetchLotoResultsUseCase:
    def __init__(self, settings, loto_client, storage_client, publisher=None) -> None:
        self.settings = settings
        self.loto_client = loto_client
        self.storage_client = storage_client
        self.publisher = publisher

    def execute(self, command: FetchLotoResultsInput) -> FetchLotoResultsOutput:
        lottery_type = self._validate_lottery_type(command.lottery_type)
        execution_id = command.execution_id or str(uuid4())
        latest = self.loto_client.fetch_latest_result(lottery_type)
        results = self._collect_with_catchup(
            lottery_type=lottery_type,
            latest=latest,
            catchup_days=command.catchup_days,
        )
        newest = max(results, key=lambda item: int(item.draw_no))
        carryover_amount = self._coerce_optional_int(getattr(newest, "carryover_amount", None))
        if carryover_amount is None:
            carryover_amount = self._coerce_optional_int(getattr(latest, "carryover_amount", None))

        tier_payouts = self._coerce_optional_payouts(getattr(newest, "tier_payouts", None))
        if tier_payouts is None:
            tier_payouts = self._coerce_optional_payouts(getattr(latest, "tier_payouts", None))

        buffer = StringIO()
        serialize_results_to_csv(results, buffer)
        csv_text = buffer.getvalue()

        target_uri = command.output_path or self._build_default_output_uri(lottery_type)
        bucket_name, blob_name = self._parse_gcs_uri(target_uri)

        output_uri = self.storage_client.upload_bytes(
            bucket_name=bucket_name,
            blob_name=blob_name,
            payload=csv_text.encode("utf-8"),
            content_type="text/csv; charset=utf-8",
        )

        if command.publish_import_message and self.publisher is not None:
            payload: dict[str, Any] = {
                "execution_id": execution_id,
                "lottery_type": lottery_type,
                "gcs_uri": target_uri,
                "draw_no": newest.draw_no,
                "draw_date": newest.draw_date,
            }
            if carryover_amount is not None:
                payload["carryover_amount"] = carryover_amount
            if tier_payouts is not None:
                payload["tier_payouts"] = tier_payouts
            self._publish(payload)

        return FetchLotoResultsOutput(
            execution_id=execution_id,
            lottery_type=lottery_type,
            result_count=len(results),
            output_uri=output_uri,
            draw_no=newest.draw_no,
            draw_date=newest.draw_date,
            carryover_amount=carryover_amount,
            tier_payouts=tier_payouts,
        )

    def _collect_with_catchup(
        self,
        *,
        lottery_type: str,
        latest: Any,
        catchup_days: int,
    ) -> list[Any]:
        merged: dict[int, Any] = {int(latest.draw_no): latest}
        if catchup_days <= 0:
            return [latest]

        fetch_history = getattr(self.loto_client, "fetch_history", None)
        if not callable(fetch_history):
            return [latest]

        anchor_date = self._parse_date(latest.draw_date)
        if anchor_date is None:
            return [latest]

        try:
            recent = fetch_history(
                lottery_type=lottery_type,
                start_date=anchor_date - timedelta(days=catchup_days),
                end_date=anchor_date,
            )
            if isinstance(recent, list):
                for item in recent:
                    draw_no = getattr(item, "draw_no", None)
                    if not isinstance(draw_no, int):
                        continue
                    if draw_no not in merged:
                        merged[draw_no] = item
                    else:
                        # /lastresults/ 側にキャリーオーバーや実配当が無い場合、
                        # 月別ページの同回号から補完する。
                        existing = merged[draw_no]
                        existing_co = self._coerce_optional_int(getattr(existing, "carryover_amount", None))
                        item_co = self._coerce_optional_int(getattr(item, "carryover_amount", None))
                        existing_po = self._coerce_optional_payouts(getattr(existing, "tier_payouts", None))
                        item_po = self._coerce_optional_payouts(getattr(item, "tier_payouts", None))
                        if is_dataclass(existing) and (
                            (existing_co is None and item_co is not None)
                            or (existing_po is None and item_po is not None)
                        ):
                            merged[draw_no] = replace(
                                existing,
                                carryover_amount=existing_co if existing_co is not None else item_co,
                                tier_payouts=existing_po if existing_po is not None else item_po,
                            )
        except Exception as exc:
            logger.warning(
                "Catch-up history fetch skipped due to error. lottery_type=%s error=%s",
                lottery_type,
                exc,
            )

        return sorted(merged.values(), key=lambda item: int(item.draw_no))

    def _parse_date(self, raw: Any) -> date | None:
        if isinstance(raw, date):
            return raw
        text = str(raw or "").strip()
        for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
            try:
                return datetime.strptime(text, fmt).date()
            except ValueError:
                continue
        return None

    def _coerce_optional_int(self, value: Any) -> int | None:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        try:
            return int(str(value))
        except (TypeError, ValueError):
            return None

    def _coerce_optional_payouts(self, value: Any) -> dict[str, int] | None:
        if not isinstance(value, dict) or not value:
            return None
        cleaned: dict[str, int] = {}
        for k, v in value.items():
            coerced = self._coerce_optional_int(v)
            if coerced is not None and coerced >= 0:
                cleaned[str(k)] = coerced
        return cleaned or None

    def _publish(self, payload: dict[str, Any]) -> None:
        # publisher 実装差分を吸収しておくと、local の noop 実装と
        # Cloud Pub/Sub 実装を同じ usecase で切り替えやすくなる。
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

    def _build_default_output_uri(self, lottery_type: str) -> str:
        bucket_name = self.settings.gcp.raw_bucket_name
        if not bucket_name:
            # local 検証では監査・CSV生成の確認を優先し、バケット未設定でも
            # 同じ usecase 経路を最後まで通せるようにする。
            bucket_name = "local-raw"
        return f"gs://{bucket_name}/{lottery_type}/latest/latest.csv"

    def _parse_gcs_uri(self, uri: str) -> tuple[str, str]:
        if not str(uri).startswith("gs://"):
            raise ValueError(f"output_path must be gs:// URI: {uri}")

        path = uri[len("gs://") :]
        if "/" not in path:
            raise ValueError(f"invalid gs:// URI: {uri}")

        bucket_name, blob_name = path.split("/", 1)
        if not bucket_name or not blob_name:
            raise ValueError(f"invalid gs:// URI: {uri}")

        return bucket_name, blob_name
