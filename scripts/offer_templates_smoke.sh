#!/usr/bin/env bash
# scripts/offer_templates_smoke.sh off|on  -- T: an owner's signed-in bearer for a TEST organization, from the
# environment and never written down. B: the API base. Never run it in the organization Updraft runs in.
set -euo pipefail
: "${T:?set T}"; B="${B:-http://localhost:8000/api/v1}"; KEY="zz_smoke_offer_templates"; OUT="$(mktemp)"
api() { curl -s -o "$OUT" -w '%{http_code}' -H "Authorization: Bearer $T" -H 'Content-Type: application/json' "$@"; }
want() { [ "$2" = "$3" ] || { echo "FAIL $1: got $2, want $3"; cat "$OUT"; exit 1; }; }
if [ "$1" = off ]; then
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
fi
want offerings "$(api "$B/offerings")" 200
jq -r '.[].profile.key' "$OUT" | sort   # the active keys; Step 4 compares them with the file saved in Step 3
echo "SMOKE-$1-OK"
