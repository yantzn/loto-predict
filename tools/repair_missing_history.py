"""Detect and repair missing draw_no gaps in LOTO6 / LOTO7 history.

BigQuery またはローカル JSONL の履歴テーブルから欠損回号を検出し、
ローカル JSONL バックアップまたは楽天公式月別ページから欠損分だけを冪等に補完します。
既定は --dry-run であり、--apply を明示した場合のみ書き込みを実行します。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config.settings import get_settings
from src.infrastructure.rakuten_loto import RakutenLotoClient
from src.infrastructure.repositories.bigquery_loto_repository import BigQueryLotoRepository
from src.infrastructure.repositories.local_loto_repository import LocalLotoRepository


def find_missing_draw_nos(draw_nos: set[int]) -> list[int]:
    if not draw_nos:
        return []
    start = min(draw_nos)
    end = max(draw_nos)
    return [draw_no for draw_no in range(start, end + 1) if draw_no not in draw_nos]


def load_backup_rows(jsonl_path: Path, lottery_type: str) -> dict[int, dict[str, Any]]:
    if not jsonl_path.exists():
        return {}
    rows_by_draw: dict[int, dict[str, Any]] = {}
    with jsonl_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            row = json.loads(text)
            if str(row.get("lottery_type", "")).strip().lower() != lottery_type:
                continue
            draw_no = row.get("draw_no")
            if draw_no is not None:
                rows_by_draw[int(draw_no)] = _sanitize_history_row(row, lottery_type)
    return rows_by_draw


def _sanitize_history_row(row: dict[str, Any], lottery_type: str) -> dict[str, Any]:
    return {
        "lottery_type": lottery_type,
        "draw_no": int(row["draw_no"]),
        "draw_date": str(row["draw_date"]),
        "n1": int(row["n1"]),
        "n2": int(row["n2"]),
        "n3": int(row["n3"]),
        "n4": int(row["n4"]),
        "n5": int(row["n5"]),
        "n6": int(row["n6"]),
        "n7": int(row["n7"]) if lottery_type == "loto7" and row.get("n7") is not None else None,
        "b1": int(row["b1"]) if row.get("b1") is not None else None,
        "b2": int(row["b2"]) if lottery_type == "loto7" and row.get("b2") is not None else None,
        "source_url": str(row.get("source_url") or ""),
    }


def build_repair_plan(
    *,
    existing_rows: list[dict[str, Any]],
    backup_rows_by_draw: dict[int, dict[str, Any]],
    lottery_type: str,
    fetch_unresolved_from_web: bool = False,
    loto_client: RakutenLotoClient | None = None,
) -> dict[str, Any]:
    existing_by_draw = {
        int(row["draw_no"]): row
        for row in existing_rows
        if row.get("draw_no") is not None
    }
    missing = find_missing_draw_nos(set(existing_by_draw.keys()))

    to_insert: list[dict[str, Any]] = []
    unresolved: list[int] = []
    for draw_no in missing:
        if draw_no in backup_rows_by_draw:
            to_insert.append(backup_rows_by_draw[draw_no])
        else:
            unresolved.append(draw_no)

    if unresolved and fetch_unresolved_from_web:
        client = loto_client or RakutenLotoClient(sleep_seconds=0.2)
        still_unresolved: list[int] = []
        date_ranges: set[tuple[date, date]] = set()
        for draw_no in unresolved:
            prev_row = existing_by_draw.get(draw_no - 1)
            next_row = existing_by_draw.get(draw_no + 1)
            if prev_row and next_row:
                start_d = date.fromisoformat(str(prev_row["draw_date"])[:10])
                end_d = date.fromisoformat(str(next_row["draw_date"])[:10])
                date_ranges.add((start_d, end_d))
            elif prev_row:
                start_d = date.fromisoformat(str(prev_row["draw_date"])[:10])
                date_ranges.add((start_d, start_d + timedelta(days=35)))
            else:
                still_unresolved.append(draw_no)

        fetched_by_draw: dict[int, dict[str, Any]] = {}
        for start_d, end_d in sorted(date_ranges):
            for res in client.fetch_history(lottery_type, start_d, end_d):
                fetched_by_draw[res.draw_no] = _sanitize_history_row(res.to_row(), lottery_type)

        for draw_no in unresolved:
            if draw_no in fetched_by_draw:
                to_insert.append(fetched_by_draw[draw_no])
            elif draw_no not in still_unresolved:
                still_unresolved.append(draw_no)
        unresolved = sorted(set(still_unresolved))

    to_insert.sort(key=lambda row: int(row["draw_no"]))
    return {
        "lottery_type": lottery_type,
        "existing_count": len(existing_by_draw),
        "missing_draw_nos": missing,
        "repairable_rows": to_insert,
        "unresolved_draw_nos": unresolved,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Detect and repair missing LOTO6/LOTO7 history rows.")
    parser.add_argument("--lottery-type", choices=["loto6", "loto7"], required=True)
    parser.add_argument("--target", choices=["local", "bigquery"], default="local")
    parser.add_argument("--backup-jsonl", type=str, default=None)
    parser.add_argument("--fetch-web", action="store_true", help="Fetch unresolved gaps from Rakuten pages.")
    parser.add_argument("--apply", action="store_true", help="Write missing rows (default is dry-run).")
    args = parser.parse_args()

    settings = get_settings()
    backup_path = Path(
        args.backup_jsonl
        or (Path(settings.local_storage_path) / "imported" / f"{args.lottery_type}_history.jsonl")
    )

    if args.target == "bigquery":
        from google.cloud import bigquery

        bq_client = bigquery.Client(project=settings.gcp.project_id or None)
        repo: Any = BigQueryLotoRepository(
            bq_client=bq_client,
            project_id=settings.gcp.project_id,
            dataset=settings.gcp.bigquery_dataset,
            table_loto6=settings.gcp.table_loto6_history,
            table_loto7=settings.gcp.table_loto7_history,
            prediction_runs_table=settings.gcp.table_prediction_runs,
            prediction_evaluations_table=settings.gcp.table_prediction_evaluations,
        )
    else:
        repo = LocalLotoRepository(
            base_path=settings.local_storage_path,
            table_loto6=settings.gcp.table_loto6_history,
            table_loto7=settings.gcp.table_loto7_history,
            prediction_runs_table=settings.gcp.table_prediction_runs,
            prediction_evaluations_table=settings.gcp.table_prediction_evaluations,
        )

    existing_rows = repo.fetch_recent_history_rows(args.lottery_type, limit=10000)
    backup_rows = load_backup_rows(backup_path, args.lottery_type)
    plan = build_repair_plan(
        existing_rows=existing_rows,
        backup_rows_by_draw=backup_rows,
        lottery_type=args.lottery_type,
        fetch_unresolved_from_web=args.fetch_web,
    )

    print(
        json.dumps(
            {
                "lottery_type": plan["lottery_type"],
                "target": args.target,
                "existing_count": plan["existing_count"],
                "missing_count": len(plan["missing_draw_nos"]),
                "repairable_count": len(plan["repairable_rows"]),
                "unresolved_draw_nos": plan["unresolved_draw_nos"],
                "sample_missing": plan["missing_draw_nos"][:20],
                "dry_run": not args.apply,
            },
            ensure_ascii=False,
            indent=2,
        )
    )

    if args.apply and plan["repairable_rows"]:
        result = repo.import_rows(args.lottery_type, plan["repairable_rows"])
        print(f"Applied repair: inserted_rows={result.get('inserted_rows')}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
