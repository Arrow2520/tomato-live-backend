#!/usr/bin/env bash
# Post-deployment health, TLS, CORS, and isolation verifier for Tomato Live.
#
# Usage:
#   chmod +x deploy/verify_health.sh
#   ./deploy/verify_health.sh https://tomato-live-demo.centralindia.cloudapp.azure.com [https://your-app.vercel.app]

set -euo pipefail

BASE_URL="${1:?Usage: $0 https://<backend-hostname> [vercel-origin]}"
BASE_URL="${BASE_URL%/}"
VERCEL_ORIGIN="${2:-}"

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

check_status() {
  local label="$1"
  local url="$2"
  local expected="$3"
  local method="${4:-GET}"
  local actual
  actual="$(curl -sS -o /dev/null -w '%{http_code}' -X "${method}" "${url}")"
  if [[ "${actual}" != "${expected}" ]]; then
    fail "${label}: expected HTTP ${expected}, got ${actual} (${method} ${url})"
  fi
  echo "OK   ${label}: HTTP ${actual}"
}

echo "==> Verifying evaluation stack (root) at ${BASE_URL}"
check_status "Eval /health" "${BASE_URL}/health" 200
check_status "Eval /health/ready" "${BASE_URL}/health/ready" 200
check_status "Eval /docs" "${BASE_URL}/docs" 200
check_status "Eval /openapi.json" "${BASE_URL}/openapi.json" 200
check_status "Eval blocks /api/demo/config" "${BASE_URL}/api/demo/config" 404

echo "==> Verifying demo stack allowlist at ${BASE_URL}/demo"
check_status "Demo /health/ready" "${BASE_URL}/demo/health/ready" 200
check_status "Demo /api/demo/config" "${BASE_URL}/demo/api/demo/config" 200
check_status "Demo /docs redirects to root /docs" "${BASE_URL}/demo/docs" 302
check_status "Demo blocks /api/eval/actors" "${BASE_URL}/demo/api/eval/actors" 404 POST
check_status "Demo blocks /api/payments/webhook" "${BASE_URL}/demo/api/payments/webhook" 404 POST
check_status "Demo blocks /api/orders" "${BASE_URL}/demo/api/orders" 404 POST
check_status "Demo blocks /api/auth/login" "${BASE_URL}/demo/api/auth/login" 404 POST

echo "==> Verifying mandatory evaluation paths exist in OpenAPI"
OPENAPI_PATHS="$(curl -sS "${BASE_URL}/openapi.json")"
for p in \
  '/api/orders' \
  '/api/orders/{order_id}/status' \
  '/api/orders/{order_id}' \
  '/api/orders/{order_id}/track' \
  '/api/riders/{rider_id}/location' \
  '/api/riders/{rider_id}/offers' \
  '/api/riders/{rider_id}/offers/{offer_id}/accept' \
  '/api/payments/webhook' \
  '/api/support/ask' \
  '/api/eval/actors'; do
  # Match either exact path or parameter-equivalent path template cleanly.
  if ! echo "${OPENAPI_PATHS}" | grep -qF "${p%%\{*}"; then
    fail "Missing OpenAPI path prefix for ${p}"
  fi
done
echo "OK   Mandatory evaluation OpenAPI prefixes present"

if [[ -n "${VERCEL_ORIGIN}" ]]; then
  echo "==> Verifying explicit CORS allowlist for ${VERCEL_ORIGIN}"
  CORS_HDR="$(curl -sS -D - -o /dev/null -H "Origin: ${VERCEL_ORIGIN}" "${BASE_URL}/demo/api/demo/config" | tr -d '\r')"
  if ! echo "${CORS_HDR}" | grep -qi "^access-control-allow-origin: ${VERCEL_ORIGIN}$"; then
    fail "Missing expected Access-Control-Allow-Origin: ${VERCEL_ORIGIN}"
  fi
  if echo "${CORS_HDR}" | grep -qi "^access-control-allow-credentials: true$"; then
    fail "Unexpected Access-Control-Allow-Credentials: true"
  fi
  echo "OK   Explicit non-credentialed CORS verified"
fi

echo "==> All checks passed!"
