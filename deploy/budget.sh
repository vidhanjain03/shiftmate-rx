#!/usr/bin/env bash
# One-time: email alerts at $25 / $50 / $75 / $90 of the $100 credit.
#   bash deploy/budget.sh <PROJECT_ID>
# Note: a budget only ALERTS, it does not stop spending. The app's own caps (MAX_LIVE_*) and
# max-instances=1 are what actually limit cost. To stop everything: bash deploy/stop.sh
set -euo pipefail
PROJECT_ID="${1:?Usage: bash deploy/budget.sh <PROJECT_ID>}"
gcloud services enable billingbudgets.googleapis.com cloudbilling.googleapis.com --project "$PROJECT_ID"
BILLING="$(gcloud billing projects describe "$PROJECT_ID" --format 'value(billingAccountName)' | sed 's#billingAccounts/##')"
# The amount must be in the billing account's currency (Indian accounts are usually INR):
#   BUDGET_AMOUNT=8500INR bash deploy/budget.sh <PROJECT_ID>
CURRENCY="$(gcloud billing accounts describe "$BILLING" --format 'value(currencyCode)' 2>/dev/null || true)"
AMOUNT="${BUDGET_AMOUNT:-100${CURRENCY:-USD}}"
if [[ -z "${BUDGET_AMOUNT:-}" && -n "$CURRENCY" && "$CURRENCY" != "USD" ]]; then
  echo "Billing account currency is $CURRENCY. Re-run with the amount in $CURRENCY, e.g.:"
  echo "  BUDGET_AMOUNT=8500$CURRENCY bash deploy/budget.sh $PROJECT_ID"
  exit 1
fi
echo "Creating budget of $AMOUNT"
gcloud billing budgets create \
  --billing-account "$BILLING" \
  --display-name "shiftmate-hackathon-budget" \
  --budget-amount "$AMOUNT" \
  --filter-projects "projects/$PROJECT_ID" \
  --calendar-period=year \
  --credit-types-treatment=EXCLUDE_ALL_CREDITS \
  --threshold-rule percent=0.25 --threshold-rule percent=0.5 \
  --threshold-rule percent=0.75 --threshold-rule percent=0.9
echo "Budget created. Alerts go to the billing account admins' email."
