#!/usr/bin/env bash
# Optional: registers the deployed owner agent in your Gemini Enterprise app from the command line.
# (The console way is in README.txt and does the same thing.)
# Usage: APP_ID=your_gemini_enterprise_app_id RESOURCE=projects/.../reasoningEngines/123 bash register_in_gemini_enterprise.sh
set -euo pipefail
PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null)}"
: "${APP_ID:?Set APP_ID (Gemini Enterprise > your app > the ID shown on the app page)}"
: "${RESOURCE:?Set RESOURCE to the Agent Runtime path printed by deploy_owner_agent.sh}"
ENDPOINT_LOCATION="${ENDPOINT_LOCATION:-global}"   # global, us or eu: where your Gemini Enterprise app lives

curl -sS -X POST \
  -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  -H "Content-Type: application/json" \
  -H "X-Goog-User-Project: ${PROJECT_ID}" \
  "https://${ENDPOINT_LOCATION}-discoveryengine.googleapis.com/v1alpha/projects/${PROJECT_ID}/locations/${ENDPOINT_LOCATION}/collections/default_collection/engines/${APP_ID}/assistants/default_assistant/agents" \
  -d @- <<JSON
{
  "displayName": "Shiftmate Rx",
  "description": "Ask about your pharmacy: medicine stock and racks, medicines expiring soon, bills and returns, day's sales, the shift summary and what is waiting at the counter. Read-only, from Shiftmate Rx records.",
  "adkAgentDefinition": {
    "provisionedReasoningEngine": { "reasoningEngine": "${RESOURCE}" }
  }
}
JSON
echo
