import React, { useState } from "react";
import MizallaBulkButton from "./MizallaBulkButton.jsx";

export default function App() {
  const [remoteUrl, setRemoteUrl] = useState("http://127.0.0.1:5000/apps/mizalla/api/v1/bulk/emailer");
  const [authBearer, setAuthBearer] = useState("");
  const [buttonText, setButtonText] = useState("Execute Bulk");
  const [subject, setSubject] = useState("Your Certificate");
  const [sender, setSender] = useState("");
  const [body, setBody] = useState("Hello @@Name@@, please find your document attached.");
  const [recipients, setRecipients] = useState("");
  const [lockPdf, setLockPdf] = useState(true);
  const [alignment, setAlignment] = useState("center");
  const [variablesText, setVariablesText] = useState('[{"Name": "Abid Ahmed"}]');
  const [files, setFiles] = useState([]);
  const [result, setResult] = useState(null);
  const [error, setError] = useState("");

  let parsedVariables = [];
  let varsError = "";
  try {
    parsedVariables = variablesText.trim() ? JSON.parse(variablesText) : [];
  } catch (e) {
    varsError = "Invalid JSON in variables";
  }

  return (
    <div style={{ maxWidth: 760, margin: "2rem auto", fontFamily: "system-ui, sans-serif", padding: "0 1rem" }}>
      <h1>Mizalla Bulk Services API — React Demo</h1>
      <p style={{ color: "#555" }}>
        Leave <strong>Recipients</strong> empty for render-only mode (downloads PDF/ZIP or returns JSON). Provide comma-separated recipients to send.
      </p>

      <div style={{ display: "grid", gap: "0.75rem" }}>
        <label>
          Remote URL
          <input style={{ width: "100%", padding: 8 }} value={remoteUrl} onChange={(e) => setRemoteUrl(e.target.value)} />
        </label>
        <label>
          Bearer Token (API Key)
          <input style={{ width: "100%", padding: 8 }} type="password" value={authBearer} onChange={(e) => setAuthBearer(e.target.value)} placeholder="Paste your Mizalla API key" />
        </label>
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "0.75rem" }}>
          <label>
            Button Text (max 15 chars)
            <input style={{ width: "100%", padding: 8 }} maxLength={15} value={buttonText} onChange={(e) => setButtonText(e.target.value)} />
          </label>
          <label>
            Alignment
            <select style={{ width: "100%", padding: 8 }} value={alignment} onChange={(e) => setAlignment(e.target.value)}>
              <option value="center">center</option>
              <option value="left">left</option>
              <option value="right">right</option>
              <option value="directional">directional</option>
            </select>
          </label>
        </div>
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "0.75rem" }}>
          <label>
            Subject (max 100 chars)
            <input style={{ width: "100%", padding: 8 }} maxLength={100} value={subject} onChange={(e) => setSubject(e.target.value)} />
          </label>
          <label>
            Sender (max 50 chars)
            <input style={{ width: "100%", padding: 8 }} maxLength={50} value={sender} onChange={(e) => setSender(e.target.value)} placeholder="Optional" />
          </label>
        </div>
        <label>
          Body (Email / SMS / Messenger)
          <textarea style={{ width: "100%", padding: 8 }} rows={3} value={body} onChange={(e) => setBody(e.target.value)} />
        </label>
        <label>
          Recipients (comma-separated emails or phone numbers; leave empty for render-only)
          <input style={{ width: "100%", padding: 8 }} value={recipients} onChange={(e) => setRecipients(e.target.value)} placeholder="alice@example.com, bob@example.com" />
        </label>
        <label>
          Variables (JSON array of key-value objects, one per recipient)
          <textarea style={{ width: "100%", padding: 8, fontFamily: "monospace" }} rows={3} value={variablesText} onChange={(e) => setVariablesText(e.target.value)} />
          {varsError && <small style={{ color: "#c62828" }}>{varsError}</small>}
        </label>
        <label>
          Files (PDF / HTML)
          <input type="file" multiple accept=".pdf,.html,.htm" onChange={(e) => setFiles(e.target.files)} />
        </label>
        <label style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <input type="checkbox" checked={lockPdf} onChange={(e) => setLockPdf(e.target.checked)} />
          Lock substituted PDFs against editing
        </label>

        <div>
          <MizallaBulkButton
            classes="mizalla-btn"
            button_text={buttonText}
            auth_bearer={authBearer}
            remote_url={remoteUrl}
            subject={subject}
            sender={sender}
            body={body}
            recipients={recipients}
            files={files}
            lock_pdf={lockPdf}
            alignment={alignment}
            variables={parsedVariables}
            onSuccess={(res) => {
              setError("");
              setResult(res);
            }}
            onError={(err) => {
              setResult(null);
              setError(err.message || String(err));
            }}
          />
        </div>
      </div>

      {error && (
        <pre style={{ marginTop: "1rem", padding: "1rem", background: "#ffebee", color: "#b71c1c", borderRadius: 6, overflowX: "auto" }}>
          Error: {error}
        </pre>
      )}
      {result && (
        <pre style={{ marginTop: "1rem", padding: "1rem", background: "#f4f7f5", color: "#103e30", borderRadius: 6, overflowX: "auto" }}>
          {JSON.stringify(result, null, 2)}
        </pre>
      )}
    </div>
  );
}
