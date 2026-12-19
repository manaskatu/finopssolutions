#!/bin/bash
#
# azure_setup.sh - Create (or re-create) the Azure service principal the
# Multi-Cloud FinOps Cost Optimization Dashboard uses to pull live Azure Cost
# Management / Advisor data, scoped read-only to one subscription.
#
# It runs `az ad sp create-for-rbac` with the built-in "Cost Management Reader"
# role at subscription scope and writes the resulting credentials to a JSON file
# whose keys are consumed directly by `iac/deploy.py --azure-creds-file`
# (keys: tenant, appId, password, subscriptionId).
#
# NOTHING is hardcoded: the subscription id is required, the SP display name is
# parameterized, and no tenant/subscription literal lives in this file.
#
# Usage:
#   ./azure_setup.sh --subscription-id <SUBSCRIPTION_ID> \
#                    [--sp-name <DISPLAY_NAME>] \
#                    [--out <OUTPUT_FILE>]
#
# Environment-variable equivalents (flags win over env):
#   AZURE_SUBSCRIPTION_ID   same as --subscription-id
#   AZURE_SP_DISPLAY_NAME   same as --sp-name  (default: finops-cost-reader)
#   AZURE_CREDS_OUT         same as --out      (default: azure-sp.json)
#
# Prerequisites:
#   - Azure CLI (`az`) installed and logged in (`az login`).
#   - Privilege to register an Azure AD application and assign a role at the
#     subscription scope (this is the unavoidable Azure-side approval).
#
set -euo pipefail

SUBSCRIPTION_ID="${AZURE_SUBSCRIPTION_ID:-}"
SP_DISPLAY_NAME="${AZURE_SP_DISPLAY_NAME:-finops-cost-reader}"
OUT_FILE="${AZURE_CREDS_OUT:-azure-sp.json}"
ROLE_NAME="Cost Management Reader"

usage() {
  sed -n '2,32p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --subscription-id) SUBSCRIPTION_ID="$2"; shift 2 ;;
    --sp-name)         SP_DISPLAY_NAME="$2"; shift 2 ;;
    --out)             OUT_FILE="$2"; shift 2 ;;
    -h|--help)         usage 0 ;;
    *) echo "ERROR: unknown argument: $1" >&2; usage 1 ;;
  esac
done

if [[ -z "$SUBSCRIPTION_ID" ]]; then
  echo "ERROR: --subscription-id (or AZURE_SUBSCRIPTION_ID) is required." >&2
  usage 1
fi

if ! command -v az >/dev/null 2>&1; then
  echo "ERROR: the Azure CLI ('az') is not installed or not on PATH." >&2
  exit 1
fi

if ! command -v jq >/dev/null 2>&1; then
  echo "ERROR: 'jq' is required to assemble the credentials JSON." >&2
  exit 1
fi

echo "Selecting subscription ..."
az account set --subscription "$SUBSCRIPTION_ID"

echo "Creating service principal '$SP_DISPLAY_NAME' with role '$ROLE_NAME' ..."
SP_JSON="$(az ad sp create-for-rbac \
  --name "$SP_DISPLAY_NAME" \
  --role "$ROLE_NAME" \
  --scopes "/subscriptions/$SUBSCRIPTION_ID" \
  -o json)"

# Transform the az output into the exact shape deploy.py --azure-creds-file
# reads: tenant, appId, password, subscriptionId. The az output already carries
# tenant/appId/password; we add subscriptionId so one file is fully sufficient.
echo "$SP_JSON" | jq \
  --arg sub "$SUBSCRIPTION_ID" \
  '{tenant: .tenant, appId: .appId, password: .password, subscriptionId: $sub}' \
  > "$OUT_FILE"

chmod 600 "$OUT_FILE" 2>/dev/null || true

echo
echo "Wrote Azure credentials to: $OUT_FILE"
echo "  (keys: tenant, appId, password, subscriptionId - do NOT commit this file)"
echo
echo "Deploy the dashboard with Azure enabled using:"
echo
echo "  python iac/deploy.py \\"
echo "      --region <AWS_REGION> \\"
echo "      --vpc-id <VPC_ID> \\"
echo "      --subnet-id <PUBLIC_SUBNET_ID> \\"
echo "      --domain <HOST_NAME> \\"
echo "      --azure-creds-file $OUT_FILE"
echo
