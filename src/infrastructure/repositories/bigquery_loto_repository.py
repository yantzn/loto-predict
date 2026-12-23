from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

from google.cloud import bigquery

logger = logging.getLogger(__name__)


class BigQueryLotoRepository:
    def __init__(
        self,
        bq_client,
        project_id: str,
        dataset: str,
        table_loto6: str,
        table_loto7: str,
        prediction_runs_table: str,
        prediction_evaluations_table: str = "prediction_evaluations",
        draw_payouts_table: str = "draw_payouts",
    ) -> None:
        self.bq_client = bq_client
        self.project_id = project_id
        self.dataset = dataset
        self.table_loto6 = table_loto6
        self.table_loto7 = table_loto7
        self.prediction_runs_table = prediction_runs_table
        self.prediction_evaluations_table = prediction_evaluations_table
        self.draw_payouts_table = draw_payouts_table

    def _table_name(self, lottery_type: str) -> str:
        normalized = str(lottery_type).strip().lower()
        if normalized == "loto6":
            return self.table_loto6
        if normalized == "loto7":
            return self.table_loto7
        raise ValueError(f"unsupported lottery_type: {lottery_type}")

    def _table_id(self, lottery_type: str) -> str:
        return f"{self.project_id}.{self.dataset}.{self._table_name(lottery_type)}"

    def import_rows(self, lottery_type: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        table_id = self._table_id(lottery_type)
        # import 関数側と同じ BigQuery API を使い、実装差分を減らす。

        normalized_rows = [self._normalize_draw_date(row) for row in rows]

        # DEBUG: Log draw_date values and types for first 3 rows
        for i, row in enumerate(normalized_rows[:3]):
            draw_date = row.get("draw_date")
            logger.info(
                "DEBUG import_rows: row[%d] draw_date=%r (type=%s)",
                i,
                draw_date,
                type(draw_date).__name__,
            )

        job_config = bigquery.LoadJobConfig(
            write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
        )
        load_job = self.bq_client.load_table_from_json(normalized_rows, table_id, job_config=job_config)
        load_job.result()
        return {
            "inserted_rows": len(normalized_rows),
            "draw_no": normalized_rows[0].get("draw_no") if normalized_rows else None,
            "skipped_as_duplicate": False,
            "table_id": table_id,
        }

    def _normalize_draw_date(self, row: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(row)
        raw = normalized.get("draw_date")

        if raw is None:
            return normalized

        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                normalized["draw_date"] = None
                return normalized

            if len(text) == 10 and text[4] == "-" and text[7] == "-":
                normalized["draw_date"] = text
                return normalized

            if len(text) == 8 and text.isdigit():
                normalized["draw_date"] = datetime.strptime(text, "%Y%m%d").date().isoformat()
                return normalized

            if text.isdigit():
                normalized["draw_date"] = (date(1970, 1, 1) + timedelta(days=int(text))).isoformat()
                return normalized

            return normalized

        if isinstance(raw, int):
            normalized["draw_date"] = (date(1970, 1, 1) + timedelta(days=raw)).isoformat()
            return normalized

        if isinstance(raw, datetime):
            normalized["draw_date"] = raw.date().isoformat()
            return normalized

        if isinstance(raw, date):
            normalized["draw_date"] = raw.isoformat()
            return normalized

        return normalized

    def fetch_existing_draw_nos(self, lottery_type: str, draw_nos: list[int]) -> set[int]:
        # backfill や再実行時の安全性を上げるため、履歴全件取得ではなく
        # 対象 draw_no の存在確認だけを BigQuery に投げて重複混入を防ぐ。
        normalized_draw_nos = [int(draw_no) for draw_no in draw_nos if draw_no is not None]
        if not normalized_draw_nos:
            return set()

        table_id = self._table_id(lottery_type)
        query = f"""
SELECT draw_no
FROM `{table_id}`
WHERE draw_no IN UNNEST(@draw_nos)
"""
        job_config = bigquery.QueryJobConfig(
            query_parameters=[bigquery.ArrayQueryParameter("draw_nos", "INT64", normalized_draw_nos)]
        )
        rows = self.bq_client.query(query, job_config=job_config).result()
        return {int(row["draw_no"]) for row in rows}

    def fetch_recent_history_rows(self, lottery_type: str, limit: int) -> list[dict[str, Any]]:
        # 返却順は draw_no DESC(最新順) を契約とする。
        # local実装は dict を返すため、BigQuery Row との差をここで吸収して
        # UseCase 側は常に row.get(...) で同じように扱えるようにする。
        table_id = self._table_id(lottery_type)
        query = f"""
SELECT *
FROM `{table_id}`
ORDER BY draw_no DESC
LIMIT {int(limit)}
"""
        return [dict(row.items()) for row in self.bq_client.query(query).result()]

    def fetch_audit_history_rows(self, lottery_type: str, limit: int = 2000) -> list[dict[str, Any]]:
        """過去1等完全一致回避・一様性ドリフト監視用に広域履歴を取得する。"""
        return self.fetch_recent_history_rows(lottery_type, limit=limit)

    def fetch_recent_draws(self, lottery_type: str, limit: int) -> list[list[int]]:
        # 履歴テーブルの n1..n7 カラムから、統計計算用の draw 配列へ変換する。
        rows = self.fetch_recent_history_rows(lottery_type, limit)
        draws: list[list[int]] = []
        for row in rows:
            pick_count = 6 if str(lottery_type).strip().lower() == "loto6" else 7
            draws.append([int(row[f"n{index}"]) for index in range(1, pick_count + 1)])
        return draws

    def save_prediction_run(self, payload: dict[str, Any]) -> None:
        # repository 層は UseCase payload と BigQuery schema の橋渡しを担う。
        # prediction_runs は「1口=1行」スキーマなので、生 payload をそのまま保存せず、
        # predictions(list[list[int]]) をスキーマ準拠の複数行へ正規化して保存する。
        table_id = f"{self.project_id}.{self.dataset}.{self.prediction_runs_table}"
        predictions = payload.get("predictions") or []
        if not predictions:
            # 現行スキーマは n1..n6 必須のため、FAILED をダミー行で保存できない。
            # 失敗情報は execution_logs 側へ寄せる前提で、ここでは warning のみ残す。
            logger.warning(
                "Skip save_prediction_run because predictions is empty. execution_id=%s status=%s",
                payload.get("execution_id"),
                payload.get("status"),
            )
            return

        lottery_type = str(payload.get("lottery_type") or "").strip().lower()
        if lottery_type not in {"loto6", "loto7"}:
            raise ValueError(f"unsupported lottery_type in payload: {payload.get('lottery_type')}")

        rows_to_insert: list[dict[str, Any]] = []
        message_sent = str(payload.get("status") or "").upper() == "SUCCESS"
        latest_draw_no = payload.get("latest_draw_no")
        draw_date = payload.get("draw_date")
        strategy = payload.get("strategy")
        created_at = payload.get("created_at")

        for index, prediction in enumerate(predictions, start=1):
            if len(prediction) < 6:
                raise ValueError(f"prediction must contain at least 6 numbers: {prediction}")

            n7_value = int(prediction[6]) if lottery_type == "loto7" and len(prediction) >= 7 else None
            row_payload: dict[str, Any] = {
                "execution_id": payload.get("execution_id"),
                "lottery_type": lottery_type,
                "draw_no": latest_draw_no,
                "draw_date": draw_date,
                "prediction_index": index,
                "n1": int(prediction[0]),
                "n2": int(prediction[1]),
                "n3": int(prediction[2]),
                "n4": int(prediction[3]),
                "n5": int(prediction[4]),
                "n6": int(prediction[5]),
                "n7": n7_value,
                "message_sent": message_sent,
                "created_at": created_at,
            }
            if strategy is not None:
                row_payload["strategy"] = str(strategy)
            rows_to_insert.append(row_payload)

        errors = self.bq_client.insert_rows_json(table_id, rows_to_insert)
        if errors and strategy is not None and "strategy" in str(errors).lower():
            # スキーマ反映前のゼロダウンタイム互換: strategy カラム未追加なら除外して再試行
            logger.warning(
                "prediction_runs insert failed with strategy field; retrying without strategy. errors=%s",
                errors,
            )
            fallback_rows = [{k: v for k, v in row.items() if k != "strategy"} for row in rows_to_insert]
            errors = self.bq_client.insert_rows_json(table_id, fallback_rows)
        if errors:
            raise RuntimeError(f"BigQuery insert failed: table_id={table_id} errors={errors}")

    def has_prediction_run(self, lottery_type: str, draw_no: int) -> bool:
        """同一回号で既に通知済みの予想実行があるかを返す（重複通知防止）。"""
        normalized = str(lottery_type).strip().lower()
        table_id = f"{self.project_id}.{self.dataset}.{self.prediction_runs_table}"
        query = f"""
SELECT draw_no
FROM `{table_id}`
WHERE LOWER(lottery_type) = @lottery_type
  AND draw_no = @draw_no
  AND message_sent = TRUE
LIMIT 1
"""
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("lottery_type", "STRING", normalized),
                bigquery.ScalarQueryParameter("draw_no", "INT64", int(draw_no)),
            ]
        )
        try:
            rows = list(self.bq_client.query(query, job_config=job_config).result())
            return len(rows) > 0
        except Exception as exc:
            logger.warning(
                "has_prediction_run check failed; continuing without duplicate skip. "
                "lottery_type=%s draw_no=%s error=%s",
                normalized,
                draw_no,
                exc,
            )
            return False

    def fetch_prediction_runs_for_draw(
        self,
        lottery_type: str,
        draw_no: int,
    ) -> list[dict[str, Any]]:
        """指定回号に対する保存済み予想（execution_id単位）を取得する。"""
        normalized = str(lottery_type).strip().lower()
        pick_count = 6 if normalized == "loto6" else 7
        table_id = f"{self.project_id}.{self.dataset}.{self.prediction_runs_table}"
        query = f"""
SELECT execution_id, draw_no, draw_date, strategy, prediction_index, n1, n2, n3, n4, n5, n6, n7, created_at
FROM `{table_id}`
WHERE LOWER(lottery_type) = @lottery_type
  AND draw_no = @draw_no
ORDER BY created_at ASC, prediction_index ASC
"""
        fallback_query = f"""
SELECT execution_id, draw_no, draw_date, prediction_index, n1, n2, n3, n4, n5, n6, n7, created_at
FROM `{table_id}`
WHERE LOWER(lottery_type) = @lottery_type
  AND draw_no = @draw_no
ORDER BY created_at ASC, prediction_index ASC
"""
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("lottery_type", "STRING", normalized),
                bigquery.ScalarQueryParameter("draw_no", "INT64", int(draw_no)),
            ]
        )
        try:
            rows = [dict(row.items()) for row in self.bq_client.query(query, job_config=job_config).result()]
        except Exception as exc:
            if "strategy" in str(exc).lower():
                try:
                    rows = [
                        dict(row.items())
                        for row in self.bq_client.query(fallback_query, job_config=job_config).result()
                    ]
                except Exception as inner_exc:
                    logger.warning(
                        "fetch_prediction_runs_for_draw fallback failed. lottery_type=%s draw_no=%s error=%s",
                        normalized,
                        draw_no,
                        inner_exc,
                    )
                    return []
            else:
                logger.warning(
                    "fetch_prediction_runs_for_draw failed. lottery_type=%s draw_no=%s error=%s",
                    normalized,
                    draw_no,
                    exc,
                )
                return []

        grouped: dict[str, dict[str, Any]] = {}
        for row in rows:
            exec_id = str(row.get("execution_id") or "")
            if not exec_id:
                continue
            ticket = [int(row[f"n{idx}"]) for idx in range(1, pick_count + 1) if row.get(f"n{idx}") is not None]
            if len(ticket) != pick_count:
                continue
            entry = grouped.setdefault(
                exec_id,
                {
                    "execution_id": exec_id,
                    "lottery_type": normalized,
                    "draw_no": int(draw_no),
                    "draw_date": str(row.get("draw_date") or ""),
                    "strategy": row.get("strategy"),
                    "tickets": [],
                },
            )
            if entry.get("strategy") is None and row.get("strategy") is not None:
                entry["strategy"] = row.get("strategy")
            entry["tickets"].append(ticket)

        return list(grouped.values())

    def _to_draw_payout_bq_row(self, record: dict[str, Any]) -> dict[str, Any]:
        normalized = str(record.get("lottery_type") or "").strip().lower()
        pick_count = 6 if normalized == "loto6" else 7
        main_numbers = [int(n) for n in (record.get("main_numbers") or [])]
        if len(main_numbers) != pick_count:
            raise ValueError(f"main_numbers must have {pick_count} items for {normalized}: {main_numbers}")
        tier_payouts = record.get("tier_payouts") or {}
        row: dict[str, Any] = {
            "lottery_type": normalized,
            "draw_no": int(record["draw_no"]),
            "draw_date": str(record.get("draw_date") or ""),
            "n1": main_numbers[0],
            "n2": main_numbers[1],
            "n3": main_numbers[2],
            "n4": main_numbers[3],
            "n5": main_numbers[4],
            "n6": main_numbers[5],
            "n7": main_numbers[6] if normalized == "loto7" else None,
            "tier1_payout": int(tier_payouts["1等相当"]) if tier_payouts.get("1等相当") is not None else None,
            "tier2_payout": int(tier_payouts["2等相当"]) if tier_payouts.get("2等相当") is not None else None,
            "tier3_payout": int(tier_payouts["3等相当"]) if tier_payouts.get("3等相当") is not None else None,
            "tier4_payout": int(tier_payouts["4等相当"]) if tier_payouts.get("4等相当") is not None else None,
            "tier5_payout": int(tier_payouts["5等相当"]) if tier_payouts.get("5等相当") is not None else None,
            "tier6_payout": int(tier_payouts["6等相当"]) if tier_payouts.get("6等相当") is not None else None,
            "carryover_amount": (
                int(record["carryover_amount"])
                if record.get("carryover_amount") is not None
                else None
            ),
            "recorded_at": str(record.get("recorded_at") or datetime.now(timezone.utc).isoformat()),
        }
        return self._normalize_draw_date(row)

    def save_draw_payout(self, record: dict[str, Any]) -> bool:
        """等級別の実配当・キャリーオーバーを draw_payouts へ冪等に保存する。"""
        table_id = f"{self.project_id}.{self.dataset}.{self.draw_payouts_table}"
        normalized = str(record.get("lottery_type") or "").strip().lower()
        draw_no = int(record["draw_no"])

        check_query = f"""
SELECT draw_no
FROM `{table_id}`
WHERE LOWER(lottery_type) = @lottery_type
  AND draw_no = @draw_no
LIMIT 1
"""
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("lottery_type", "STRING", normalized),
                bigquery.ScalarQueryParameter("draw_no", "INT64", draw_no),
            ]
        )
        try:
            existing = list(self.bq_client.query(check_query, job_config=job_config).result())
            if existing:
                return False
            bq_row = self._to_draw_payout_bq_row(record)
            errors = self.bq_client.insert_rows_json(table_id, [bq_row])
            if errors:
                logger.warning("draw_payouts insert failed: table_id=%s errors=%s", table_id, errors)
                return False
            return True
        except Exception as exc:
            logger.warning(
                "save_draw_payout skipped/failed (table may not exist yet). "
                "table_id=%s draw_no=%s error=%s",
                table_id,
                draw_no,
                exc,
            )
            return False

    def save_draw_payouts_batch(self, lottery_type: str, records: list[dict[str, Any]]) -> int:
        """複数回の実配当レコードを重複除外して一括ロードする（バックフィル用）。"""
        if not records:
            return 0
        normalized = str(lottery_type).strip().lower()
        table_id = f"{self.project_id}.{self.dataset}.{self.draw_payouts_table}"
        draw_nos = sorted({int(rec["draw_no"]) for rec in records if rec.get("draw_no") is not None})
        if not draw_nos:
            return 0

        check_query = f"""
SELECT draw_no
FROM `{table_id}`
WHERE LOWER(lottery_type) = @lottery_type
  AND draw_no IN UNNEST(@draw_nos)
"""
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("lottery_type", "STRING", normalized),
                bigquery.ArrayQueryParameter("draw_nos", "INT64", draw_nos),
            ]
        )
        existing = {
            int(row["draw_no"])
            for row in self.bq_client.query(check_query, job_config=job_config).result()
        }
        to_load: list[dict[str, Any]] = []
        seen_new: set[int] = set()
        for rec in records:
            dno = int(rec["draw_no"])
            if dno in existing or dno in seen_new:
                continue
            seen_new.add(dno)
            to_load.append(self._to_draw_payout_bq_row(rec))

        if not to_load:
            return 0

        load_config = bigquery.LoadJobConfig(
            write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
        )
        load_job = self.bq_client.load_table_from_json(to_load, table_id, job_config=load_config)
        load_job.result()
        return len(to_load)

    def fetch_recent_draw_payouts(
        self,
        lottery_type: str,
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        """実配当キャリブレーション用に直近の実配当レコードを降順で取得する。"""
        normalized = str(lottery_type).strip().lower()
        pick_count = 6 if normalized == "loto6" else 7
        table_id = f"{self.project_id}.{self.dataset}.{self.draw_payouts_table}"
        query = f"""
SELECT
  lottery_type,
  draw_no,
  CAST(draw_date AS STRING) AS draw_date,
  n1, n2, n3, n4, n5, n6, n7,
  tier1_payout, tier2_payout, tier3_payout, tier4_payout, tier5_payout, tier6_payout,
  carryover_amount
FROM `{table_id}`
WHERE LOWER(lottery_type) = @lottery_type
ORDER BY draw_no DESC
LIMIT {int(limit)}
"""
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("lottery_type", "STRING", normalized),
            ]
        )
        try:
            rows = [dict(row.items()) for row in self.bq_client.query(query, job_config=job_config).result()]
        except Exception as exc:
            logger.warning(
                "fetch_recent_draw_payouts skipped/failed (table may not exist yet). "
                "table_id=%s error=%s",
                table_id,
                exc,
            )
            return []

        results: list[dict[str, Any]] = []
        for row in rows:
            nums = [
                int(row[f"n{idx}"])
                for idx in range(1, pick_count + 1)
                if row.get(f"n{idx}") is not None
            ]
            if len(nums) != pick_count:
                continue
            tier_payouts: dict[str, int] = {}
            for tier in range(1, 7):
                val = row.get(f"tier{tier}_payout")
                if val is not None:
                    tier_payouts[f"{tier}等相当"] = int(val)
            results.append(
                {
                    "lottery_type": normalized,
                    "draw_no": int(row["draw_no"]),
                    "draw_date": str(row.get("draw_date") or ""),
                    "main_numbers": nums,
                    "tier_payouts": tier_payouts,
                    "carryover_amount": (
                        int(row["carryover_amount"])
                        if row.get("carryover_amount") is not None
                        else None
                    ),
                }
            )
        return results

    def save_prediction_evaluation(self, evaluation: dict[str, Any]) -> bool:
        """予想の事後照合結果を prediction_evaluations へ冪等に保存する。"""
        table_id = f"{self.project_id}.{self.dataset}.{self.prediction_evaluations_table}"
        normalized = str(evaluation.get("lottery_type") or "").strip().lower()
        draw_no = int(evaluation["draw_no"])
        execution_id = str(evaluation["execution_id"])

        check_query = f"""
SELECT execution_id
FROM `{table_id}`
WHERE LOWER(lottery_type) = @lottery_type
  AND draw_no = @draw_no
  AND execution_id = @execution_id
LIMIT 1
"""
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("lottery_type", "STRING", normalized),
                bigquery.ScalarQueryParameter("draw_no", "INT64", draw_no),
                bigquery.ScalarQueryParameter("execution_id", "STRING", execution_id),
            ]
        )
        try:
            existing = list(self.bq_client.query(check_query, job_config=job_config).result())
            if existing:
                return False
            errors = self.bq_client.insert_rows_json(table_id, [evaluation])
            if errors:
                logger.warning("prediction_evaluations insert failed: errors=%s", errors)
                return False
            return True
        except Exception as exc:
            logger.warning(
                "save_prediction_evaluation skipped/failed (table may not exist yet). "
                "table_id=%s draw_no=%s error=%s",
                table_id,
                draw_no,
                exc,
            )
            return False

    def fetch_evaluation_summary(
        self,
        lottery_type: str,
        limit: int = 50,
    ) -> dict[str, Any]:
        """直近の評価結果と累計成績サマリーを返す。"""
        normalized = str(lottery_type).strip().lower()
        table_id = f"{self.project_id}.{self.dataset}.{self.prediction_evaluations_table}"
        query = f"""
SELECT
  execution_id,
  lottery_type,
  draw_no,
  draw_date,
  strategy,
  payout_source,
  ticket_count,
  winning_ticket_count,
  best_main_match,
  best_bonus_match,
  best_prize,
  total_cost,
  estimated_payout,
  roi,
  unique_coverage,
  avg_pairwise_overlap,
  evaluated_at
FROM `{table_id}`
WHERE LOWER(lottery_type) = @lottery_type
ORDER BY draw_no DESC, evaluated_at DESC
LIMIT {int(limit)}
"""
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("lottery_type", "STRING", normalized),
            ]
        )
        try:
            rows = [dict(row.items()) for row in self.bq_client.query(query, job_config=job_config).result()]
        except Exception as exc:
            logger.warning(
                "fetch_evaluation_summary skipped/failed. table_id=%s error=%s",
                table_id,
                exc,
            )
            return {}

        if not rows:
            return {}

        total_runs = len(rows)
        winning_runs = sum(1 for row in rows if int(row.get("winning_ticket_count") or 0) > 0)
        total_cost = sum(int(row.get("total_cost") or 0) for row in rows)
        total_payout = sum(int(row.get("estimated_payout") or 0) for row in rows)
        return {
            "latest": rows[0],
            "total_runs": total_runs,
            "winning_runs": winning_runs,
            "win_rate": winning_runs / total_runs if total_runs > 0 else 0.0,
            "total_cost": total_cost,
            "total_payout": total_payout,
            "roi": total_payout / total_cost if total_cost > 0 else 0.0,
        }
