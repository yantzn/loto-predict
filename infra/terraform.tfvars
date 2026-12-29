project_id   = "your-gcp-project-id"
region       = "asia-northeast1"
app_timezone = "Asia/Tokyo"

dataset_id = "loto_predict"

runtime                     = "python312"
function_timeout_seconds    = 120
function_available_memory   = "512M"
function_min_instance_count = 0
function_max_instance_count = 1
log_level                   = "INFO"

# null のままなら "${project_id}-loto-raw" が使われる
raw_bucket_name = null

# bootstrap で作成した source bucket
source_bucket_name = "loto-predict-491915-source-6df816"

# bootstrap で作成した Service Account
functions_runtime_service_account_email = "loto-fn-runtime-6df816@loto-predict-491915.iam.gserviceaccount.com"
scheduler_invoker_service_account_email = "loto-scheduler-invoker-6df816@loto-predict-491915.iam.gserviceaccount.com"
cloud_run_jobs_service_account_email    = "loto-cloudrun-jobs-e96811@loto-predict-491915.iam.gserviceaccount.com"

backfill_job_image            = "asia-northeast1-docker.pkg.dev/loto-predict-491915/loto-predict/backfill-loto-history:latest"
backfill_default_lottery_type = "loto6"
backfill_default_start_date   = "2026-01-01"
backfill_default_end_date     = "2026-12-31"
backfill_default_output_path  = ""

history_limit_loto6 = 100
history_limit_loto7 = 100

line_channel_access_token_secret_id = "line_channel_access_token"
line_user_id_secret_id              = "line_user_id"

scheduler_time_zone = "Asia/Tokyo"
fetch_loto6_cron    = "5,35 21 * * 1,4"
fetch_loto7_cron    = "5,35 21 * * 5"

prediction_strategy_loto6 = "disjoint_ev_v1"
prediction_strategy_loto7 = "disjoint_ev_v1"
dynamic_sizing_enabled    = true
