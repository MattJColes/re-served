#!/usr/bin/env bash
# End-to-end check of a deployed re-served: sign in as a diner and as restaurant staff, set up
# a restaurant, book and cancel a table, and place a kitchen order the worker tickets.
#
# Usage: [AWS_PROFILE=...] [AWS_REGION=us-west-2] scripts/smoke-test.sh
# Needs: aws (CLI v2), jq, curl, openssl. Never prints tokens or passwords.
set -euo pipefail

export AWS_REGION="${AWS_REGION:-us-west-2}"
STACK="${STACK:-ReServed-Api}"
DINER="smoke-diner@reserved.test"
STAFF="smoke-staff@reserved.test"
RESTAURANT_ID="5e1f7e57-0000-4000-8000-000000000001" # fixed so reruns reuse one restaurant

for tool in aws jq curl openssl; do
  command -v "$tool" >/dev/null || { echo "missing tool: $tool" >&2; exit 1; }
done

step() { printf '\n==> %s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

output() {
  aws cloudformation describe-stacks --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}

# mktemp files are mode 0600: BODY holds API responses, SECRET the JSON that carries a password.
BODY="$(mktemp)"
SECRET="$(mktemp)"
POOL_ID=""

# On every exit, pass or fail: delete the temp files and disable both test users, so their
# passwords (fresh each run, never printed) are useless between runs.
cleanup() {
  rm -f "$BODY" "$SECRET"
  [[ -n "$POOL_ID" && "$POOL_ID" != None ]] || return 0
  local user
  for user in "$DINER" "$STAFF"; do
    aws cognito-idp admin-disable-user --user-pool-id "$POOL_ID" --username "$user" \
      >/dev/null 2>&1 || echo "warning: could not disable $user" >&2
  done
}
trap cleanup EXIT

step "Reading outputs of $STACK in $AWS_REGION"
API_URL="$(output ApiUrl)"
POOL_ID="$(output UserPoolId)"
CLIENT_ID="$(output SmokeTestClientId)" # the only client that allows USER_PASSWORD_AUTH
[[ -n "$API_URL" && "$API_URL" != None ]] || fail "stack $STACK has no ApiUrl output"
[[ -n "$CLIENT_ID" && "$CLIENT_ID" != None ]] ||
  fail "stack $STACK has no SmokeTestClientId output (deploy with -c smokeTestClient=true)"
echo "api: $API_URL"

# A fresh password per run; the suffix meets the pool's character-class policy.
new_password() { printf '%sAa1!' "$(openssl rand -base64 24 | tr -d '/+=')"; }

# Create the user if needed, then set a new permanent password. Passwords reach jq through
# its environment and the AWS CLI through a private file, never argv, so ps cannot show them.
ensure_user() {
  local email="$1" group="$2" password="$3"
  shift 3
  local attrs=("Name=email,Value=$email" "Name=email_verified,Value=true" "$@")
  if ! aws cognito-idp admin-get-user --user-pool-id "$POOL_ID" --username "$email" \
    >/dev/null 2>&1; then
    aws cognito-idp admin-create-user --user-pool-id "$POOL_ID" --username "$email" \
      --message-action SUPPRESS --user-attributes "${attrs[@]}" >/dev/null
  else
    aws cognito-idp admin-update-user-attributes --user-pool-id "$POOL_ID" \
      --username "$email" --user-attributes "${attrs[@]}" >/dev/null
  fi
  PW="$password" jq -n --arg pool "$POOL_ID" --arg user "$email" \
    '{UserPoolId: $pool, Username: $user, Password: env.PW, Permanent: true}' >"$SECRET"
  aws cognito-idp admin-set-user-password --cli-input-json "file://$SECRET"
  : >"$SECRET"
  aws cognito-idp admin-enable-user --user-pool-id "$POOL_ID" --username "$email"
  aws cognito-idp admin-add-user-to-group --user-pool-id "$POOL_ID" --username "$email" \
    --group-name "$group"
}

sign_in() {
  PW="$2" jq -n --arg client "$CLIENT_ID" --arg user "$1" \
    '{ClientId: $client, AuthFlow: "USER_PASSWORD_AUTH",
      AuthParameters: {USERNAME: $user, PASSWORD: env.PW}}' >"$SECRET"
  aws cognito-idp initiate-auth --cli-input-json "file://$SECRET" \
    --query AuthenticationResult.AccessToken --output text
  : >"$SECRET"
}

step "Creating or refreshing the test users"
diner_password="$(new_password)"
staff_password="$(new_password)"
ensure_user "$DINER" diners "$diner_password"
ensure_user "$STAFF" restaurants "$staff_password" "Name=custom:restaurant_id,Value=$RESTAURANT_ID"
DINER_TOKEN="$(sign_in "$DINER" "$diner_password")"
STAFF_TOKEN="$(sign_in "$STAFF" "$staff_password")"
unset diner_password staff_password
echo "signed in as $DINER and $STAFF"

# api METHOD PATH EXPECTED_STATUS [TOKEN] [JSON] [EXTRA_HEADER]: prints the response body.
# curl reads the Authorization header as config on stdin, so the token is not in argv.
api() {
  local method="$1" path="$2" expected="$3" token="${4:-}" json="${5:-}" header="${6:-}"
  local args=(-sS -o "$BODY" -w '%{http_code}' -X "$method" --max-time 15 --config -)
  if [[ -n "$json" ]]; then args+=(-H 'Content-Type: application/json' --data "$json"); fi
  if [[ -n "$header" ]]; then args+=(-H "$header"); fi
  local status
  status="$(
    if [[ -n "$token" ]]; then printf 'header = "Authorization: Bearer %s"\n' "$token"; fi |
      curl "${args[@]}" "$API_URL$path"
  )" || fail "$method $path: request failed"
  if [[ "$status" != "$expected" ]]; then
    fail "$method $path: expected HTTP $expected, got $status: $(cat "$BODY")"
  fi
  cat "$BODY"
}

step "GET /health without a token is rejected"
api GET /health 401 >/dev/null
echo "401 as expected"

step "Staff upserts restaurant $RESTAURANT_ID with two tables"
api POST /restaurants 200 "$STAFF_TOKEN" \
  '{"name": "Smoke Test Bistro", "timezone": "UTC",
    "tables": [{"label": "T1", "seats": 2}, {"label": "T2", "seats": 4}]}' |
  jq -c '{id, tables: [.tables[].label]}'

TOMORROW="$(date -u -d tomorrow +%F 2>/dev/null || date -u -v+1d +%F)"
step "Diner reads availability for $TOMORROW"
availability="$(api GET "/restaurants/$RESTAURANT_ID/availability?date=$TOMORROW&party_size=2" \
  200 "$DINER_TOKEN")"
slot="$(jq -c '[.slots[] | select(.free_tables | length > 0)][0] // empty
  | {starts_at, table_id: .free_tables[0].id}' <<<"$availability")"
[[ -n "$slot" ]] || fail "no free table tomorrow"
echo "$(jq '.slots | length' <<<"$availability") slots; booking $slot"

step "Diner books a table, then retries with the same Idempotency-Key"
booking_json="$(jq -c --arg r "$RESTAURANT_ID" '. + {restaurant_id: $r, party_size: 2}' \
  <<<"$slot")"
key="Idempotency-Key: smoke-$(openssl rand -hex 16)"
booking_id="$(api POST /bookings 201 "$DINER_TOKEN" "$booking_json" "$key" | jq -r .id)"
retry_id="$(api POST /bookings 201 "$DINER_TOKEN" "$booking_json" "$key" | jq -r .id)"
[[ "$retry_id" == "$booking_id" ]] || fail "retry created booking $retry_id, not $booking_id"
echo "booking $booking_id; the retry returned the same id"

step "Diner cancels the booking"
status="$(api POST "/bookings/$booking_id/cancel" 200 "$DINER_TOKEN" | jq -r .status)"
[[ "$status" == cancelled ]] || fail "booking status is $status, not cancelled"
echo "status: $status"

step "Staff places a kitchen order"
order_id="$(api POST /orders 201 "$STAFF_TOKEN" \
  '{"items": [{"name": "Smoke soup", "quantity": 1}]}' \
  "Idempotency-Key: smoke-$(openssl rand -hex 16)" | jq -r .id)"
echo "order $order_id"

step "Waiting up to 60s for the worker to ticket the order"
deadline=$((SECONDS + 60))
while true; do
  order_status="$(api GET "/orders/$order_id" 200 "$STAFF_TOKEN" | jq -r .status)"
  [[ "$order_status" == ticketed ]] && break
  ((SECONDS < deadline)) || fail "order $order_id is still $order_status after 60s"
  sleep 3
done
echo "order $order_id ticketed"

printf '\nSmoke test passed.\n'
