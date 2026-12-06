#!/usr/bin/env bash
# Emergency stop: makes the service unreachable (no requests = no Gemini or compute cost).
#   bash deploy/stop.sh            -> block public access
#   bash deploy/stop.sh --delete   -> delete the service entirely (redeploy with deploy.sh)
set -euo pipefail
REGION="${REGION:-asia-south1}"; SERVICE="${SERVICE:-shiftmate-rx}"
if [[ "${1:-}" == "--delete" ]]; then
  gcloud run services delete "$SERVICE" --region "$REGION" --quiet
else
  gcloud run services remove-iam-policy-binding "$SERVICE" --region "$REGION" \
    --member=allUsers --role=roles/run.invoker
  echo "Public access removed. Re-open with: gcloud run services add-iam-policy-binding $SERVICE --region $REGION --member=allUsers --role=roles/run.invoker"
fi
