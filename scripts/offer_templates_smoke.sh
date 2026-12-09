#!/usr/bin/env bash
# Usage: ORG=<organization id> T=<bearer> [B=<API base>] [UPDRAFT_ORG=<organization id>] scripts/offer_templates_smoke.sh off|on
# ORG: the id of a TEST organization, sent as X-Organization-Id on every call. T: an owner's signed-in bearer for that
# organization, from the environment and never written down; curl reads it from a mode-600 header file, never argv.
# B: the API base (default the local backend). UPDRAFT_ORG: the id of the organization Updraft runs in, if exported;
# the script refuses to run there. Before anything else it reads GET /session and requires sign-in on, the role owner
# and ORG as the organization. Never run it in the organization Updraft runs in.
set -euo pipefail
case "${1:-}" in
  off|on) MODE="$1" ;;
  *) echo "usage: ORG=<organization id> T=<bearer> [B=<API base>] [UPDRAFT_ORG=<id>] $0 off|on" >&2; exit 2 ;;
esac
for tool in curl jq; do
  command -v "$tool" >/dev/null || { echo "FAIL $tool is not installed" >&2; exit 2; }
done
: "${T:?set T}"; : "${ORG:?set ORG (the test organization id)}"
if [ -n "${UPDRAFT_ORG:-}" ] && [ "$ORG" = "$UPDRAFT_ORG" ]; then
  echo "FAIL ORG is the organization Updraft runs in; refusing" >&2; exit 2
fi
B="${B:-http://localhost:8000/api/v1}"; KEY="zz_smoke_offer_templates"; KEY2B="zz_smoke_offer_templates_2b"
OUT="$(mktemp)"; HDR="$(mktemp)"
trap 'rm -f "$OUT" "$HDR"' EXIT
chmod 600 "$HDR"; printf 'Authorization: Bearer %s\n' "$T" > "$HDR"
api() { curl -s -o "$OUT" -w '%{http_code}' -H @"$HDR" -H "X-Organization-Id: $ORG" -H 'Content-Type: application/json' "$@"; }
want() { [ "$2" = "$3" ] || { echo "FAIL $1: got $2, want $3"; cat "$OUT"; exit 1; }; }
want session "$(api "$B/session")" 200
want auth "$(jq -r .auth "$OUT")" on
want role "$(jq -r .role "$OUT")" owner
want organization "$(jq -r .organization.id "$OUT")" "$ORG"
echo "organization: $(jq -r .organization.slug "$OUT") ($ORG)"
if [ "$MODE" = off ]; then
  want library "$(api "$B/offering-templates")" 404
  want code "$(jq -r .code "$OUT")" offer_templates_disabled
else
  want library "$(api "$B/offering-templates")" 200
  want registered "$(jq -r 'any(.[]; .key == "managed_services")' "$OUT")" true
  want activate "$(api -X PUT -d '{"enabled": true}' "$B/offering-templates/managed_services/activation")" 200
  want samples "$(api "$B/offering-templates/managed_services/samples")" 200
  want sample-keys "$(jq -c '[.[].sample_key] | sort' "$OUT")" '["managed_devops","managed_it"]'
  BODY="\"sample_key\": \"managed_it\", \"offering_key\": \"$KEY\", \"import_key\": \"smoke-offer-templates\""
  if [ "$(api "$B/offerings/$KEY/commercial")" = 200 ]; then
    echo "rerun: $KEY exists, import skipped"
  else
    want dry-run "$(api -X POST -d "{$BODY, \"dry_run\": true}" "$B/offerings/import-sample")" 200
    want dry-run-wrote-nothing "$(api "$B/offerings/$KEY/commercial")" 404
    want import "$(api -X POST -d "{$BODY}" "$B/offerings/import-sample")" 201
  fi
  want replay "$(api -X POST -d "{$BODY}" "$B/offerings/import-sample")" 200
  want validate "$(api -X POST "$B/offerings/$KEY/commercial/validate")" 200
  want issues "$(jq -r '.issues | type' "$OUT")" array
  want preview "$(api -X POST -d '{"mode": "indicative"}' "$B/offerings/$KEY/quote-preview")" 200
  want state "$(jq -r 'has("state")' "$OUT")" true
  want guard "$(api -X PATCH -d '{"is_active": true}' "$B/offerings/$KEY")" 409
  want guard-code "$(jq -r .code "$OUT")" offering_not_published
  # Plan 2b: one hours-block quote and one amortized-onboarding quote, on a second small offering whose configuration
  # is fully priced (the imported sample leaves every tenant number unset, so it cannot quote lines).
  if [ "$(api "$B/offerings/$KEY2B/commercial")" != 200 ]; then
    want import-2b "$(api -X POST -d "{\"sample_key\": \"managed_it\", \"offering_key\": \"$KEY2B\", \"import_key\": \"smoke-offer-templates-2b\"}" "$B/offerings/import-sample")" 201
  fi
  want commercial-2b "$(api "$B/offerings/$KEY2B/commercial")" 200
  REV="$(jq -r .revision "$OUT")"
  CFG2B='{"commercial_template": "managed_services", "currency": "USD",
    "drivers": [{"key": "users", "label": "Users", "unit": "user", "classification": "user"}],
    "components": [
      {"key": "smoke_block", "name": "Support block", "category": "reactive", "unit": "block", "quantity": {"kind": "fixed", "quantity": "1"},
       "price": {"kind": "hours_block", "included_hours": "40", "block_price": "2500", "overage_rate": "120", "overage": "estimate"}},
      {"key": "smoke_setup", "name": "Onboarding", "category": "onboarding", "billing": "one_time", "onboarding": "amortize",
       "quantity": {"kind": "fixed", "quantity": "1"}, "price": {"kind": "fixed_amount", "amount": "1500"}}]}'
  want put-2b "$(api -X PUT -d "{\"config\": $CFG2B, \"expected_revision\": $REV}" "$B/offerings/$KEY2B/commercial")" 200
  want preview-2b "$(api -X POST -d '{"mode": "indicative", "term_months": 12}' "$B/offerings/$KEY2B/quote-preview")" 200
  want state-2b "$(jq -r .state "$OUT")" calculated
  want block-line "$(jq -r '.lines[] | select(.key == "smoke_block") | .amount' "$OUT")" 2500.00        # hours block: the price of the block
  want amortized-billing "$(jq -r '.lines[] | select(.key == "smoke_setup") | .billing' "$OUT")" recurring_monthly
  want amortized-amount "$(jq -r '.lines[] | select(.key == "smoke_setup") | .amount' "$OUT")" 125.00    # 1500 over 12 months
  want amortized-one-time "$(jq -r '.totals.one_time' "$OUT")" 0
  want amortize-needs-term "$(api -X POST -d '{"mode": "indicative"}' "$B/offerings/$KEY2B/quote-preview")" 200
  want amortize-needs-term-state "$(jq -r '[.state, ([.issues[].code] | any(. == "amortize_needs_term") | tostring)] | join(" ")' "$OUT")" "invalid true"
fi
want offerings "$(api "$B/offerings")" 200
jq -r '.[].profile.key' "$OUT" | sort   # the active keys; Step 4 compares them with the file saved in Step 3
echo "SMOKE-$MODE-OK"
