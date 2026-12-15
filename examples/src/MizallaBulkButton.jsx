import React, { useState } from "react";

/**
 * Portable button component for Mizalla Bulk Services API (Emailer, SMS, Messenger).
 * Zero external dependencies beyond React — copy this file into any React app as-is.
 */
export default function MizallaBulkButton({
  classes = "",
  button_text = "Send",
  auth_bearer = "",
  remote_url = "",
  subject = "",
  sender = "",
  body = "",
  recipients = "",
  files = [],
  lock_pdf = true,
  alignment = "center",
  variables = [],
  onSuccess,
  onError,
  disabled = false,
}) {
  const [loading, setLoading] = useState(false);

  const label = String(button_text || "Send").slice(0, 15);

  async function handleClick() {
    if (loading || disabled) return;

    try {
      if (!/^https?:\/\//i.test(String(remote_url || "").trim())) {
        throw new Error("remote_url must start with http:// or https://");
      }
      if (!String(auth_bearer || "").trim()) {
        throw new Error("auth_bearer is required");
      }
      if (subject && String(subject).length > 100) {
        throw new Error("subject cannot exceed 100 characters");
      }
      if (sender && String(sender).length > 50) {
        throw new Error("sender cannot exceed 50 characters");
      }

      setLoading(true);
      const formData = new FormData();
      if (body !== undefined && body !== null && String(body) !== "") {
        formData.append("email_body", String(body));
      }
      if (subject) formData.append("subject", String(subject));
      if (sender) formData.append("sender", String(sender));
      formData.append("lock_pdf", lock_pdf ? "true" : "false");
      formData.append("alignment", String(alignment || "center").toLowerCase());

      if (Array.isArray(recipients)) {
        const cleaned = recipients.map((r) => String(r).trim()).filter(Boolean);
        if (cleaned.length > 0) formData.append("recipients", JSON.stringify(cleaned));
      } else if (typeof recipients === "string" && recipients.trim()) {
        const cleaned = recipients
          .split(",")
          .map((r) => r.trim())
          .filter(Boolean);
        if (cleaned.length > 0) formData.append("recipients", JSON.stringify(cleaned));
      }

      if (Array.isArray(variables) && variables.length > 0) {
        formData.append("variables", JSON.stringify(variables));
      } else if (variables && typeof variables === "object" && !Array.isArray(variables)) {
        formData.append("variables", JSON.stringify([variables]));
      }

      const fileList = files ? Array.from(files) : [];
      fileList.forEach((file) => {
        if (file) formData.append("files", file);
      });

      const resp = await fetch(remote_url.trim(), {
        method: "POST",
        headers: {
          Authorization: `Bearer ${String(auth_bearer).trim()}`,
        },
        body: formData,
      });

      const contentType = (resp.headers.get("Content-Type") || "").toLowerCase();

      if (!resp.ok) {
        let errMsg = `Request failed (${resp.status})`;
        if (contentType.includes("application/json")) {
          const errJson = await resp.json();
          errMsg = errJson.error || errMsg;
        } else {
          const txt = await resp.text();
          if (txt) errMsg = txt;
        }
        throw new Error(errMsg);
      }

      if (contentType.includes("application/pdf") || contentType.includes("application/zip")) {
        const blob = await resp.blob();
        const disp = resp.headers.get("Content-Disposition") || "";
        const match = disp.match(/filename="?([^"]+)"?/i);
        const fallbackName = contentType.includes("application/zip")
          ? "substituted_pdfs.zip"
          : "substituted.pdf";
        const filename = match ? match[1] : fallbackName;

        const url = window.URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        window.URL.revokeObjectURL(url);

        if (onSuccess) onSuccess({ type: "download", filename, contentType });
        return;
      }

      const data = await resp.json();
      if (onSuccess) onSuccess(data);
    } catch (err) {
      if (onError) onError(err);
    } finally {
      setLoading(false);
    }
  }

  return (
    <button
      type="button"
      className={classes}
      onClick={handleClick}
      disabled={disabled || loading}
    >
      {loading ? "Processing..." : label}
    </button>
  );
}
