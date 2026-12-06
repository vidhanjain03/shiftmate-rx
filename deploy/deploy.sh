#!/usr/bin/env bash
# Deploy Shiftmate Rx to Cloud Run (run in Google Cloud Shell from the app folder):
#   bash deploy/deploy.sh <PROJECT_ID>
# Re-running it redeploys the latest code; secrets and the service account are kept.
set -euo pipefail

PROJECT_ID="${1:?Usage: bash deploy/deploy.sh <PROJECT_ID>}"
REGION="${REGION:-asia-south1}"          # Mumbai: Cloud Run + Gemini 3.8 Live in the same region
SERVICE="${SERVICE:-shiftmate-rx}"
SA_NAME="shiftmate-run"
SA="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

gcloud config set project "$PROJECT_ID" >/dev/null

echo "==> Enabling APIs (one-time)"
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  aiplatform.googleapis.com secretmanager.googleapis.com

echo "==> Service account with only what the app needs"
gcloud iam service-accounts describe "$SA" >/dev/null 2>&1 || \
  gcloud iam service-accounts create "$SA_NAME" --display-name "Shiftmate Rx Cloud Run"
for ROLE in roles/aiplatform.user roles/secretmanager.secretAccessor roles/logging.logWriter; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member "serviceAccount:$SA" --role "$ROLE" \
    --condition=None >/dev/null
done

echo "==> Secrets (created once, kept on redeploys)"
make_secret () {
  if ! gcloud secrets describe "$1" >/dev/null 2>&1; then
    printf '%s' "$2" | gcloud secrets create "$1" --replication-policy=automatic --data-file=- >/dev/null
    echo "   created $1"
  fi
}
make_secret shiftmate-counter-token "$(openssl rand -hex 12)"
make_secret shiftmate-session-secret "$(openssl rand -hex 32)"

echo "==> Building and deploying (Cloud Build, ~3-5 min)"
gcloud run deploy "$SERVICE" \
  --source . \
  --region "$REGION" \
  --service-account "$SA" \
  --allow-unauthenticated \
  --port 8080 \
  --cpu 1 --memory 1Gi \
  --min-instances 0 --max-instances 1 \
  --concurrency 80 \
  --timeout 3600 \
  --session-affinity \
  --cpu-boost \
  --set-env-vars "GOOGLE_GENAI_USE_VERTEXAI=1,GOOGLE_CLOUD_PROJECT=${PROJECT_ID},GOOGLE_CLOUD_LOCATION=${REGION},PRIMARY_GEMINI_MODEL=gemini-3.8-live,SHIFTMATE_DEMO_MODE=1,SHIFTMATE_TODAY=2026-12-03,SHIFTMATE_LOG_TO_FILE=0,MAX_LIVE_SESSIONS=3,MAX_LIVE_MINUTES_PER_SESSION=10,MAX_LIVE_MINUTES_PER_DAY=90,MAX_LIVE_USD_PER_DAY=5,SHIFTMATE_SEED_HISTORY=1,SHIFTMATE_SIMULATE_STORE_LATENCY=0,LIVE_START_SENSITIVITY=START_SENSITIVITY_HIGH" \
  --set-secrets "COUNTER_TOKEN=shiftmate-counter-token:latest,SHIFTMATE_SESSION_SECRET=shiftmate-session-secret:latest"

URL="$(gcloud run services describe "$SERVICE" --region "$REGION" --format 'value(status.url)')"
echo
echo "==> Smoke test"
curl -fsS "$URL/ready" && echo
echo
echo "App:            $URL"
echo "Counter token:  $(gcloud secrets versions access latest --secret shiftmate-counter-token)"
echo "Logs:           gcloud run services logs read $SERVICE --region $REGION --limit 50"
