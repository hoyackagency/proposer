#!/usr/bin/env bash
# Usage: ORG=<organization id> T=<bearer> [B=<API base>] [UPDRAFT_ORG=<organization id>] scripts/offer_templates_smoke.sh [--template managed_services|software_development] [--base <API base>] off|on
# --template picks the commercial template to exercise (default managed_services). --base is the API path prefix
# (default /api/v1), joined to the host in H (default http://localhost:8000); a --base that starts with http is a whole
# API base instead. B, if set, is a whole API base and --base overrides it.
# ORG: the id of a TEST organization, sent as X-Organization-Id on every call. T: an owner's signed-in bearer for that
# organization, from the environment and never written down; curl reads it from a mode-600 header file, never argv.
# B: the API base (default the local backend). UPDRAFT_ORG: the id of the organization Updraft runs in, if exported;
# the script refuses to run there. Before anything else it reads GET /session and requires sign-in on, the role owner
# and ORG as the organization. Never run it in the organization Updraft runs in.
set -euo pipefail
TEMPLATE="managed_services"; BASE_ARG="/api/v1"; BASE_SET=0
while [ $# -gt 0 ]; do
  case "$1" in
    --template) TEMPLATE="${2:?--template needs a value}"; shift 2 ;;
    --base) BASE_ARG="${2:?--base needs a value}"; BASE_SET=1; shift 2 ;;
    off|on) MODE="$1"; shift ;;
    *) MODE=""; break ;;
  esac
done
case "${MODE:-}" in
  off|on) ;;
  *) echo "usage: ORG=<organization id> T=<bearer> [B=<API base>] [UPDRAFT_ORG=<id>] $0 [--template managed_services|software_development] [--base <API base>] off|on" >&2; exit 2 ;;
esac
case "$TEMPLATE" in
  managed_services|software_development) ;;
  *) echo "FAIL unknown --template $TEMPLATE" >&2; exit 2 ;;
esac
for tool in curl jq; do
  command -v "$tool" >/dev/null || { echo "FAIL $tool is not installed" >&2; exit 2; }
done
: "${T:?set T}"; : "${ORG:?set ORG (the test organization id)}"
if [ -n "${UPDRAFT_ORG:-}" ] && [ "$ORG" = "$UPDRAFT_ORG" ]; then
  echo "FAIL ORG is the organization Updraft runs in; refusing" >&2; exit 2
fi
case "$BASE_ARG" in http*) FULL_BASE="$BASE_ARG" ;; *) FULL_BASE="${H:-http://localhost:8000}$BASE_ARG" ;; esac
if [ "$BASE_SET" = 1 ] || [ -z "${B:-}" ]; then B="$FULL_BASE"; fi
KEY="zz_smoke_offer_templates"; KEY2B="zz_smoke_offer_templates_2b"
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
elif [ "$TEMPLATE" = software_development ]; then
  SD="software_development"; GKEY="zz_smoke_sd_greenfield"; BKEY="zz_smoke_sd_brownfield"
  want library "$(api "$B/offering-templates")" 200
  want registered "$(jq -r 'any(.[]; .key == "software_development")' "$OUT")" true
  want activate "$(api -X PUT -d '{"enabled": true}' "$B/offering-templates/$SD/activation")" 200
  want samples "$(api "$B/offering-templates/$SD/samples")" 200
  want sample-keys "$(jq -c '[.[].sample_key] | sort' "$OUT")" '["brownfield_development","greenfield_development","orphan_adoption"]'
  GREEN='{"functional_areas": {"value": 12, "source": "confirmed"}, "ux_views": {"value": 14, "source": "confirmed"},
    "external_integrations": {"value": 4, "source": "confirmed"}, "research_items": {"value": 2, "source": "confirmed"},
    "has_ux": {"value": 1, "source": "confirmed"}, "prototype": {"value": 1, "source": "confirmed"},
    "client_hard_specs": {"value": 0, "source": "confirmed"}, "compliance_or_nfr": {"value": 1, "source": "confirmed"}}'
  BROWN='{"functional_areas": {"value": 3, "source": "confirmed"}, "repos_or_locations": {"value": 3, "source": "estimated"},
    "approx_loc_k": {"value": 200, "source": "confirmed"}, "repository_access": {"value": 0, "source": "confirmed"},
    "expected_monthly_hours": {"value": 60, "source": "confirmed"}, "client_hard_specs": {"value": 0, "source": "confirmed"},
    "compliance_or_nfr": {"value": 0, "source": "confirmed"}, "has_ux": {"value": 0, "source": "confirmed"},
    "ux_views": {"value": 0, "source": "confirmed"}, "prototype": {"value": 0, "source": "confirmed"},
    "research_items": {"value": 0, "source": "confirmed"}, "external_integrations": {"value": 1, "source": "confirmed"}}'
  for pair in "greenfield_development:$GKEY:smoke-sd-greenfield" "brownfield_development:$BKEY:smoke-sd-brownfield"; do
    IFS=: read -r SAMPLE KEYN IMPORTN <<<"$pair"
    BODY="\"sample_key\": \"$SAMPLE\", \"offering_key\": \"$KEYN\", \"import_key\": \"$IMPORTN\""
    if [ "$(api "$B/offerings/$KEYN/commercial")" = 200 ]; then
      echo "rerun: $KEYN exists, import skipped"
    else
      want "import-$SAMPLE" "$(api -X POST -d "{$BODY}" "$B/offerings/import-sample")" 201
    fi
    want "replay-$SAMPLE" "$(api -X POST -d "{$BODY}" "$B/offerings/import-sample")" 200
    want "inactive-$SAMPLE" "$(api "$B/offerings/$KEYN/commercial")" 200
    want "draft-$SAMPLE" "$(jq -r '[.status, (.is_active | tostring)] | join(" ")' "$OUT")" "draft false"
  done
  # The planning rate: the delivery lead's bill rate. The engineer rate stays unset by design, so a planning preview calculates.
  want commercial-green "$(api "$B/offerings/$GKEY/commercial")" 200
  REV="$(jq -r .revision "$OUT")"; CFG="$(jq -c '.config | .roles[0].bill_rate = "150"' "$OUT")"
  want put-rate "$(api -X PUT -d "{\"config\": $CFG, \"expected_revision\": $REV}" "$B/offerings/$GKEY/commercial")" 200
  want preview-green "$(api -X POST -d "{\"mode\": \"indicative\", \"quantities\": $GREEN}" "$B/offerings/$GKEY/quote-preview")" 200
  want state-green "$(jq -r .state "$OUT")" calculated
  want planning-only "$(jq -r '[.lines[].key | startswith("planning")] | all' "$OUT")" true   # never an implementation price
  # Brownfield: the same rate, then a preview with an estimated repository count and no confirmed access: assessment-first.
  want commercial-brown "$(api "$B/offerings/$BKEY/commercial")" 200
  REV="$(jq -r .revision "$OUT")"; CFG="$(jq -c '.config | .roles[0].bill_rate = "150"' "$OUT")"
  want put-rate-brown "$(api -X PUT -d "{\"config\": $CFG, \"expected_revision\": $REV}" "$B/offerings/$BKEY/commercial")" 200
  want preview-brown "$(api -X POST -d "{\"mode\": \"indicative\", \"choices\": {\"engagement_kind\": \"brownfield\"}, \"quantities\": $BROWN}" "$B/offerings/$BKEY/quote-preview")" 200
  want state-brown "$(jq -r .state "$OUT")" calculated
  want assessment-first "$(jq -r '[.issues[].code] | (any(. == "assessment_first") and any(. == "conditional_scope")) | tostring' "$OUT")" true
  want assessment-only "$(jq -r '[.lines[] | select(.key | startswith("block:") or startswith("overage:") or startswith("tm:"))] | length' "$OUT")" 0
  want guard "$(api -X PATCH -d '{"is_active": true}' "$B/offerings/$GKEY")" 409
  want guard-code "$(jq -r .code "$OUT")" offering_not_published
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
