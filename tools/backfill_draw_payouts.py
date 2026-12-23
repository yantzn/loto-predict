"""Backfill historical actual tier payouts into draw_payouts (local JSONL or BigQuery).

楽天公式の月別過去結果ページから等級別の実当選金（1等〜6等）とキャリーオーバーを取得し、
draw_payouts テーブルへ冪等にバックフィルします。
既定は --dry-run（書き込みなし）で、取得結果に対する Ridge 実配当キャリブレーションの
推定係数と校正済み重みも確認できます。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config.settings import get_settings
from src.domain.payout_calibrator import fit_anti_popularity_weights_from_payouts
from src.infrastructure.rakuten_loto import RakutenLotoClient
from src.infrastructure.repositories.bigquery_loto_repository import BigQueryLotoRepository
from src.infrastructure.repositories.local_loto_repository import LocalLotoRepository


def results_to_payout_records(results: list[Any], lottery_type: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for res in results:
        tier_payouts = getattr(res, "tier_payouts", None)
        if not tier_payouts:
            continue
        records.append(
            {
                "lottery_type": lottery_type,
                "draw_no": int(res.draw_no),
                "draw_date": str(res.draw_date),
                "main_numbers": [int(n) for n in res.main_numbers],
                "tier_payouts": {str(k): int(v) for k, v in tier_payouts.items()},
                "carryover_amount": (
                    int(res.carryover_amount)
                    if getattr(res, "carryover_amount", None) is not None
                    else None
                ),
            }
        )
    records.sort(key=lambda r: int(r["draw_no"]))
    return records


def main() -> int:
    today = date.today()
    default_start = (today - timedelta(days=365 * 3)).isoformat()

    parser = argparse.ArgumentParser(description="Backfill actual tier payouts for empirical calibration.")
    parser.add_argument("--lottery-type", choices=["loto6", "loto7"], required=True)
    parser.add_argument("--start-date", type=str, default=default_start)
    parser.add_argument("--end-date", type=str, default=today.isoformat())
    parser.add_argument("--target", choices=["local", "bigquery"], default="local")
    parser.add_argument("--sleep-seconds", type=float, default=0.2)
    parser.add_argument("--apply", action="store_true", help="Write records to target (default is dry-run).")
    args = parser.parse_args()

    client = RakutenLotoClient(timeout=20, sleep_seconds=args.sleep_seconds)
    results = client.fetch_history(args.lottery_type, args.start_date, args.end_date)
    records = results_to_payout_records(results, args.lottery_type)

    cal = fit_anti_popularity_weights_from_payouts(
        lottery_type=args.lottery_type,
        payout_records=records,
    )

    inserted = 0
    if args.apply and records:
        settings = get_settings()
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
                draw_payouts_table=settings.gcp.table_draw_payouts,
            )
        else:
            repo = LocalLotoRepository(
                base_path=settings.local_storage_path,
                table_loto6=settings.gcp.table_loto6_history,
                table_loto7=settings.gcp.table_loto7_history,
                prediction_runs_table=settings.gcp.table_prediction_runs,
                prediction_evaluations_table=settings.gcp.table_prediction_evaluations,
                draw_payouts_table=settings.gcp.table_draw_payouts,
            )
        inserted = repo.save_draw_payouts_batch(args.lottery_type, records)

    summary = {
        "lottery_type": args.lottery_type,
        "target": args.target,
        "start_date": args.start_date,
        "end_date": args.end_date,
        "fetched_draws": len(results),
        "payout_records": len(records),
        "inserted_rows": inserted,
        "dry_run": not args.apply,
        "calibrated": cal.calibrated,
        "calibration_samples": cal.sample_count,
        "feature_effects": cal.feature_effects,
        "calibrated_weights": asdict(cal.weights),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
