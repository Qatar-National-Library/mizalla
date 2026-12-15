#!/usr/bin/env bash
# Mizalla Bulk Messenger (WhatsApp) API - cURL Test Script (Linux / macOS)
set -euo pipefail

BASE_URL="http://127.0.0.1:5000/apps/mizalla/api/v1/bulk/messenger"
API_KEY="YOUR_MIZALLA_API_KEY"

echo "=== 1. Render-Only: Message + PDF Preview (returns JSON) ==="
curl -sS -X POST "$BASE_URL" \
  -H "Authorization: Bearer $API_KEY" \
  -F "email_body=Hello @@Name@@, see your attached document." \
  -F "files=@Template.pdf" \
  -F 'variables=[{"Name":"Abid Ahmed"}]'
echo ""

echo "=== 2. Send Mode: WhatsApp Messenger with Recipients ==="
curl -sS -X POST "$BASE_URL" \
  -H "Authorization: Bearer $API_KEY" \
  -F "email_body=Hello @@Name@@, see your attached document." \
  -F 'recipients=["+97455550001","+97455550002"]' \
  -F 'variables=[{"Name":"Alice"},{"Name":"Bob"}]' \
  -F "files=@Template.pdf"
echo ""
