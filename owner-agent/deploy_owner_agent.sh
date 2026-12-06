#!/usr/bin/env bash
# Deploys the Shiftmate Rx OWNER agent (ADK) to Agent Engine / Agent Runtime, next to the existing app.
# It does not touch the Shiftmate Rx app or its Cloud Run service: it only reads from it.
# Run in Cloud Shell from this folder:   bash deploy_owner_agent.sh
set -euo pipefail

PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null)}"
REGION="${REGION:-asia-south1}"            # Mumbai, same as the app
APP_SERVICE="${APP_SERVICE:-shiftmate-rx}"  # the existing Cloud Run service (read only)
APP_REGION="${APP_REGION:-asia-south1}"
SECRET="${SECRET:-shiftmate-counter-token}" # already made by the app's deploy.sh
SA_NAME="shiftmate-owner-agent"
SA="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
[ -n "$PROJECT_ID" ] || { echo "Set a project first: gcloud config set project YOUR_PROJECT_ID"; exit 1; }
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format 'value(projectNumber)')"

echo "== 1/5 APIs"
gcloud services enable aiplatform.googleapis.com cloudbuild.googleapis.com secretmanager.googleapis.com \
  discoveryengine.googleapis.com --project "$PROJECT_ID" >/dev/null

echo "== 2/5 App address (read only)"
APP_URL="$(gcloud run services describe "$APP_SERVICE" --region "$APP_REGION" --format 'value(status.url)')"
[ -n "$APP_URL" ] || { echo "Cloud Run service $APP_SERVICE not found in $APP_REGION"; exit 1; }
echo "   $APP_URL"

echo "== 3/5 A service account just for this agent (reads only the counter-token secret)"
gcloud iam service-accounts describe "$SA" >/dev/null 2>&1 || \
  gcloud iam service-accounts create "$SA_NAME" --display-name "Shiftmate Rx owner agent" >/dev/null
for ROLE in roles/aiplatform.user roles/logging.logWriter; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member "serviceAccount:$SA" --role "$ROLE" --condition=None >/dev/null
done
gcloud secrets add-iam-policy-binding "$SECRET" --member "serviceAccount:$SA" \
  --role roles/secretmanager.secretAccessor >/dev/null
# Gemini Enterprise calls the agent through its Discovery Engine service agent
gcloud beta services identity create --service=discoveryengine.googleapis.com --project "$PROJECT_ID" >/dev/null 2>&1 || true
DE_SA="service-${PROJECT_NUMBER}@gcp-sa-discoveryengine.iam.gserviceaccount.com"
for ROLE in roles/aiplatform.user roles/aiplatform.viewer; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member "serviceAccount:$DE_SA" --role "$ROLE" --condition=None >/dev/null 2>&1 || \
    echo "   (could not grant $ROLE to $DE_SA yet; re-run this script after creating the Gemini Enterprise app)"
done

echo "== 4/5 ADK"
python3 -m venv "$HOME/.shiftmate-owner-venv" >/dev/null
# shellcheck disable=SC1091
. "$HOME/.shiftmate-owner-venv/bin/activate"
pip install -q --upgrade pip >/dev/null
pip install -q "google-adk[gcp]>=2.16" "google-cloud-secret-manager>=2.20"
cat > shiftmate_owner/.env <<ENV
GOOGLE_GENAI_USE_VERTEXAI=TRUE
GOOGLE_CLOUD_PROJECT=${PROJECT_ID}
GOOGLE_CLOUD_LOCATION=${REGION}
OWNER_MODEL=${OWNER_MODEL:-gemini-3.5-flash}
SHIFTMATE_URL=${APP_URL}
SHIFTMATE_TOKEN_SECRET=${SECRET}
ENV

echo "== 5/5 Deploy to Agent Engine (takes a few minutes)"
adk deploy agent_engine --project "$PROJECT_ID" --region "$REGION" \
  --display_name "Shiftmate Rx Owner" \
  --description "Answers a pharmacy owner's questions from Shiftmate Rx records. Read-only." \
  --service_account "$SA" --update_if_exists shiftmate_owner | tee /tmp/owner_deploy.log

RESOURCE="$(grep -oE 'projects/[^ ]+/reasoningEngines/[0-9]+' /tmp/owner_deploy.log | tail -1 || true)"
echo
echo "Done. Agent Runtime resource path (paste this in Gemini Enterprise > Agents > Add agent):"
echo "   ${RESOURCE:-see the 'Deployed to Agent Platform' line above}"
echo "It scales to zero when idle: the first question after a quiet spell takes a few seconds longer."
