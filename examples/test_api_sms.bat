@echo off
REM Mizalla Bulk SMS API - cURL Test Script (Windows)
set BASE_URL=http://127.0.0.1:5000/apps/mizalla/api/v1/bulk/sms
set API_KEY=YOUR_MIZALLA_API_KEY

echo === 1. Render-Only: SMS Preview (returns JSON) ===
curl -s -X POST "%BASE_URL%" ^
  -H "Authorization: Bearer %API_KEY%" ^
  -H "Content-Type: application/json" ^
  -d "{\"email_body\":\"Hello @@Name@@, your code is @@Code@@.\",\"variables\":[{\"Name\":\"Alice\",\"Code\":\"1234\"}]}"

echo.
echo === 2. Send Mode: SMS with Recipients ===
curl -s -X POST "%BASE_URL%" ^
  -H "Authorization: Bearer %API_KEY%" ^
  -H "Content-Type: application/json" ^
  -d "{\"email_body\":\"Hello @@Name@@, your code is @@Code@@.\",\"recipients\":[\"+97455550001\",\"+97455550002\"],\"variables\":[{\"Name\":\"Alice\",\"Code\":\"1234\"},{\"Name\":\"Bob\",\"Code\":\"5678\"}]}"
echo.
