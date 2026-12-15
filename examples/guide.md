# Mizalla Bulk Services API & React Component Guide

## 1. Endpoints & Authentication
All three Bulk Services share the same request/response contract and authenticate using your Mizalla Member API key (`Authorization: Bearer <API_KEY>` or `X-API-Key: <API_KEY>`):

- **Bulk Emailer**: `POST /apps/mizalla/api/v1/bulk/emailer`
- **Bulk SMS**: `POST /apps/mizalla/api/v1/bulk/sms`
- **Bulk Messenger (WhatsApp)**: `POST /apps/mizalla/api/v1/bulk/messenger`

## 2. Request Fields (`multipart/form-data` or `application/json`)
| Field | Required | Notes |
| :--- | :--- | :--- |
| `files` | Optional | PDF/HTML files (multipart `files`, or JSON `[{filename, content_base64}]`) |
| `email_body` | Optional | Template text with `@@ Var @@` placeholders (`body` / `message` aliases also accepted) |
| `variables` | Optional | JSON array of key-value objects, one per recipient: `[{"Name": "Alice"}, {"Name": "Bob"}]` |
| `recipients` | Mandatory for sending | JSON array (or comma-separated string) of emails/phones. If omitted or `null`, runs in **Render-Only** mode |
| `subject` | Emailer send only | Max 100 characters |
| `sender` | Optional | Max 50 characters (Emailer defaults to your account email) |
| `lock_pdf` | Optional | Default `true` |
| `alignment` | Optional | `center` (default), `left`, `right`, or `directional` |

## 3. Response Behavior
- **Render-Only (`recipients` missing or `null`)**:
  - Single PDF only -> raw `application/pdf` binary
  - Multiple PDFs only (or 1 PDF with multiple `variables` rows) -> `application/zip`
  - Otherwise -> `200` JSON: `{"email_body": "...", "files": [{"filename": "...", "content_type": "...", "content_base64": "..."}]}`
- **Send Mode (`recipients` provided)**:
  - `200` JSON array with per-recipient status:
    ```json
    [
      {"recipient": "alice@example.com", "sent": true, "error": ""},
      {"recipient": "bad@example.com", "sent": false, "error": "Invalid address"}
    ]
    ```

## 4. cURL & Language Examples
Ready-to-run cURL scripts are in `examples/`:
- Windows: `test_api_email.bat`, `test_api_sms.bat`, `test_api_messenger.bat`
- Linux/macOS: `test_api_email.sh`, `test_api_sms.sh`, `test_api_messenger.sh`

Any HTTP client (PHP `curl_init`, Python `requests.post`, Rust `reqwest::Client`) can call the same `multipart/form-data` or `application/json` endpoint with `Authorization: Bearer <API_KEY>`.

## 5. Using & Porting `<MizallaBulkButton />` (React)
`examples/src/MizallaBulkButton.jsx` has **zero dependencies beyond React** and can be copied directly into any React project:

```jsx
import MizallaBulkButton from "./MizallaBulkButton";

<MizallaBulkButton
  classes="btn btn-primary"
  button_text="Send"
  auth_bearer="YOUR_API_KEY"
  remote_url="https://mizalla.example.com/apps/mizalla/api/v1/bulk/emailer"
  subject="Your Certificate"
  body="Hello @@Name@@"
  recipients="alice@example.com"
  variables={[{ Name: "Alice" }]}
  files={selectedFiles}
  lock_pdf={true}
  alignment="center"
  onSuccess={(res) => console.log(res)}
  onError={(err) => console.error(err)}
/>
```

To run the standalone Vite demo in `examples/`:
```bash
cd examples
npm install
npm run dev
```

## 6. Generating & Managing API Keys (Admin UI)
1. Sign in as an Administrator and open **Admin → Remote Clients** (`/apps/admin/remote-clients`).
2. In the **API Keys** table, locate the member account and click **Generate Key** (or **Regenerate** to replace an existing key, or **Revoke** to disable it immediately).
3. Use the eye toggle to reveal the key or click **Copy** to copy the Bearer token for use in `Authorization: Bearer <API_KEY>` or `<MizallaBulkButton auth_bearer="..." />`.
4. API callers inherit that member's granted Bulk Service permissions (**Emailer**, **SMS**, **Messenger**).

## 7. Adding Remote URLs to CORS (Admin UI)
By default, `BULK_API_CORS_ORIGINS` is `*`. To restrict cross-origin access to specific React app origins:
1. **Via Admin UI (Recommended)**:
   - Open **Admin → Remote Clients** (`/apps/admin/remote-clients`).
   - In **CORS Allowed Origins**, enter a comma-separated list of allowed origins (e.g., `https://app1.example.com, http://localhost:5173`) or `*` to allow all origins.
   - Click **Save CORS Origins** — changes take effect immediately without restarting.
2. **Via `.env` (Fallback when Admin UI field is blank)**:
   ```env
   BULK_API_CORS_ORIGINS=https://app1.example.com,http://localhost:5173
   ```
