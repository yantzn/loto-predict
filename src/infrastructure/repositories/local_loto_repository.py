from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class LocalLotoRepository:
    def __init__(
        self,
        base_path: str,
        table_loto6: str,
        table_loto7: str,
        prediction_runs_table: str,
        prediction_evaluations_table: str = "prediction_evaluations",
        draw_payouts_table: str = "draw_payouts",
    ) -> None:
        self.base_path = Path(base_path)
        self.imported_dir = self.base_path / "imported"
        self.imported_dir.mkdir(parents=True, exist_ok=True)

        self.table_loto6 = table_loto6
        self.table_loto7 = table_loto7
        self.prediction_runs_table = prediction_runs_table
        self.prediction_evaluations_table = prediction_evaluations_table
        self.draw_payouts_table = draw_payouts_table

    def _history_path(self, lottery_type: str) -> Path:
        normalized = str(lottery_type).strip().lower()
        if normalized == "loto6":
            return self.imported_dir / f"{self.table_loto6}.jsonl"
        if normalized == "loto7":
            return self.imported_dir / f"{self.table_loto7}.jsonl"
        raise ValueError(f"unsupported lottery_type: {lottery_type}")

    def _prediction_runs_path(self) -> Path:
        return self.imported_dir / f"{self.prediction_runs_table}.jsonl"

    def _prediction_evaluations_path(self) -> Path:
        return self.imported_dir / f"{self.prediction_evaluations_table}.jsonl"

    def _draw_payouts_path(self) -> Path:
        return self.imported_dir / f"{self.draw_payouts_table}.jsonl"

    def import_rows(self, lottery_type: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        path = self._history_path(lottery_type)
        existing_draw_nos: set[int] = set()

        if path.exists():
            with path.open("r", encoding="utf-8") as file_obj:
                for line in file_obj:
                    line = line.strip()
                    if not line:
                        continue
                    row = json.loads(line)
                    draw_no = row.get("draw_no")
                    if draw_no is not None:
                        existing_draw_nos.add(int(draw_no))

        inserted = 0
        skipped_as_duplicate = False

        with path.open("a", encoding="utf-8") as file_obj:
            for row in rows:
                draw_no = row.get("draw_no")
                if draw_no is not None and int(draw_no) in existing_draw_nos:
                    skipped_as_duplicate = True
                    continue
                file_obj.write(json.dumps(row, ensure_ascii=False) + "\n")
                inserted += 1

        return {
            "inserted_rows": inserted,
            "draw_no": rows[0].get("draw_no") if rows else None,
            "skipped_as_duplicate": skipped_as_duplicate,
            "storage_path": str(path),
        }

    def fetch_existing_draw_nos(self, lottery_type: str, draw_nos: list[int]) -> set[int]:
        # local でも BigQuery と同じ契約で存在確認できるようにしておくと、
        # usecase 側が環境差を意識せずに重複排除ロジックを共有できる。
        target_draw_nos = {int(draw_no) for draw_no in draw_nos if draw_no is not None}
        if not target_draw_nos:
            return set()

        path = self._history_path(lottery_type)
        if not path.exists():
            return set()

        existing_draw_nos: set[int] = set()
        with path.open("r", encoding="utf-8") as file_obj:
            for line in file_obj:
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                draw_no = row.get("draw_no")
                if draw_no is not None and int(draw_no) in target_draw_nos:
                    existing_draw_nos.add(int(draw_no))
        return existing_draw_nos

    def fetch_recent_history_rows(self, lottery_type: str, limit: int) -> list[dict[str, Any]]:
        # BigQuery実装と同じ契約に合わせ、戻り順は常に draw_no DESC(最新順) に揃える。
        # UseCase側は history_rows[0] を最新回として扱うため、環境差を作らないことが重要。
        path = self._history_path(lottery_type)
        if not path.exists():
            return []

        rows: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as file_obj:
            for line in file_obj:
                line = line.strip()
                if not line:
                    continue
                rows.append(json.loads(line))

        rows.sort(key=lambda row: int(row.get("draw_no", 0)), reverse=True)
        return rows[:limit]

    def fetch_audit_history_rows(self, lottery_type: str, limit: int = 2000) -> list[dict[str, Any]]:
        """過去1等完全一致回避・一様性ドリフト監視用に広域履歴を取得する。"""
        return self.fetch_recent_history_rows(lottery_type, limit=limit)

    def fetch_recent_draws(self, lottery_type: str, limit: int) -> list[list[int]]:
        rows = self.fetch_recent_history_rows(lottery_type, limit)
        pick_count = 6 if str(lottery_type).strip().lower() == "loto6" else 7
        draws: list[list[int]] = []
        for row in rows:
            draws.append([int(row[f"n{index}"]) for index in range(1, pick_count + 1)])
        return draws

    def save_prediction_run(self, payload: dict[str, Any]) -> None:
        path = self._prediction_runs_path()
        with path.open("a", encoding="utf-8") as file_obj:
            file_obj.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def _load_jsonl(self, path: Path) -> list[dict[str, Any]]:
        if not path.exists():
            return []
        rows: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as file_obj:
            for line in file_obj:
                text = line.strip()
                if not text:
                    continue
                rows.append(json.loads(text))
        return rows

    def has_prediction_run(self, lottery_type: str, draw_no: int) -> bool:
        normalized = str(lottery_type).strip().lower()
        target_draw = int(draw_no)
        for row in self._load_jsonl(self._prediction_runs_path()):
            if str(row.get("lottery_type") or "").strip().lower() != normalized:
                continue
            row_draw = row.get("latest_draw_no") if row.get("latest_draw_no") is not None else row.get("draw_no")
            if row_draw is None or int(row_draw) != target_draw:
                continue
            if str(row.get("status") or "").upper() == "SUCCESS" or row.get("message_sent") is True:
                return True
        return False

    def fetch_prediction_runs_for_draw(
        self,
        lottery_type: str,
        draw_no: int,
    ) -> list[dict[str, Any]]:
        normalized = str(lottery_type).strip().lower()
        target_draw = int(draw_no)
        runs: list[dict[str, Any]] = []
        for row in self._load_jsonl(self._prediction_runs_path()):
            if str(row.get("lottery_type") or "").strip().lower() != normalized:
                continue
            row_draw = row.get("latest_draw_no") if row.get("latest_draw_no") is not None else row.get("draw_no")
            if row_draw is None or int(row_draw) != target_draw:
                continue
            tickets = row.get("predictions") or []
            if not tickets:
                continue
            runs.append(
                {
                    "execution_id": str(row.get("execution_id") or ""),
                    "lottery_type": normalized,
                    "draw_no": target_draw,
                    "draw_date": str(row.get("draw_date") or ""),
                    "strategy": row.get("strategy"),
                    "tickets": [[int(n) for n in t] for t in tickets],
                }
            )
        return runs

    def save_draw_payout(self, record: dict[str, Any]) -> bool:
        path = self._draw_payouts_path()
        normalized = str(record.get("lottery_type") or "").strip().lower()
        draw_no = int(record["draw_no"])
        for existing in self._load_jsonl(path):
            if (
                str(existing.get("lottery_type") or "").strip().lower() == normalized
                and int(existing.get("draw_no") or -1) == draw_no
            ):
                return False
        with path.open("a", encoding="utf-8") as file_obj:
            file_obj.write(json.dumps(record, ensure_ascii=False) + "\n")
        return True

    def save_draw_payouts_batch(self, lottery_type: str, records: list[dict[str, Any]]) -> int:
        del lottery_type
        inserted = 0
        for rec in records:
            if self.save_draw_payout(rec):
                inserted += 1
        return inserted

    def fetch_recent_draw_payouts(self, lottery_type: str, limit: int = 200) -> list[dict[str, Any]]:
        normalized = str(lottery_type).strip().lower()
        rows = [
            row
            for row in self._load_jsonl(self._draw_payouts_path())
            if str(row.get("lottery_type") or "").strip().lower() == normalized
        ]
        rows.sort(key=lambda row: int(row.get("draw_no") or 0), reverse=True)
        return rows[:limit]

    def save_prediction_evaluation(self, evaluation: dict[str, Any]) -> bool:
        path = self._prediction_evaluations_path()
        normalized = str(evaluation.get("lottery_type") or "").strip().lower()
        draw_no = int(evaluation["draw_no"])
        execution_id = str(evaluation["execution_id"])

        for existing in self._load_jsonl(path):
            if (
                str(existing.get("lottery_type") or "").strip().lower() == normalized
                and int(existing.get("draw_no") or -1) == draw_no
                and str(existing.get("execution_id") or "") == execution_id
            ):
                return False

        with path.open("a", encoding="utf-8") as file_obj:
            file_obj.write(json.dumps(evaluation, ensure_ascii=False) + "\n")
        return True

    def fetch_evaluation_summary(
        self,
        lottery_type: str,
        limit: int = 50,
    ) -> dict[str, Any]:
        normalized = str(lottery_type).strip().lower()
        rows = [
            row
            for row in self._load_jsonl(self._prediction_evaluations_path())
            if str(row.get("lottery_type") or "").strip().lower() == normalized
        ]
        if not rows:
            return {}
        rows.sort(
            key=lambda row: (int(row.get("draw_no") or 0), str(row.get("evaluated_at") or "")),
            reverse=True,
        )
        rows = rows[:limit]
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
