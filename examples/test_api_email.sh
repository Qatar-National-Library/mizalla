#!/usr/bin/env bash
# Mizalla Bulk Emailer API - cURL Test Script (Linux / macOS)
set -euo pipefail

BASE_URL="http://127.0.0.1:5000/apps/mizalla/api/v1/bulk/emailer"
API_KEY="YOUR_MIZALLA_API_KEY"

echo "=== 1. Render-Only: Single PDF (saves substituted.pdf) ==="
curl -sS -X POST "$BASE_URL" \
  -H "Authorization: Bearer $API_KEY" \
  -F "files=@Template.pdf" \
  -F 'variables=[{"Name":"Abid Ahmed"}]' \
  -F "lock_pdf=true" \
  -F "alignment=center" \
  -o substituted.pdf

echo "=== 2. Render-Only: Email Body + PDF (returns JSON) ==="
curl -sS -X POST "$BASE_URL" \
  -H "Authorization: Bearer $API_KEY" \
  -F "email_body=Hello @@Name@@, your certificate is attached." \
  -F "files=@Template.pdf" \
  -F 'variables=[{"Name":"Abid Ahmed"}]'
echo ""

echo "=== 3. Send Mode: Emailer with Recipients ==="
curl -sS -X POST "$BASE_URL" \
  -H "Authorization: Bearer $API_KEY" \
  -F "subject=Your Certificate" \
  -F "sender=noreply@example.com" \
  -F "email_body=Hello @@Name@@, your certificate is attached." \
  -F 'recipients=["alice@example.com","bob@example.com"]' \
  -F 'variables=[{"Name":"Alice"},{"Name":"Bob"}]' \
  -F "files=@Template.pdf"
echo ""
