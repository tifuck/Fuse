// HTTP for the assistant page: JSON in and out, the CSRF header on writes,
// errors as Error with the server's detail and status.

let csrf = "";
let serverOffset = 0;

export function serverNow() {
  return Date.now() + serverOffset;
}

export function setCsrf(token) {
  csrf = token || document.querySelector('meta[name="csrf-token"]')?.content || "";
}

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

export async function api(url, { method = "GET", body, raw } = {}) {
  const headers = { Accept: "application/json" };
  if (method !== "GET") headers["X-CSRF-Token"] = csrf;
  let payload;
  if (raw) payload = raw;
  else if (body !== undefined && body !== null) {
    headers["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(url, { method, headers, body: payload, credentials: "same-origin" });
  } catch (_) {
    throw new ApiError("You are offline.", 0);
  }
  const date = Date.parse(res.headers.get("Date"));
  if (Number.isFinite(date)) serverOffset = date - Date.now();
  const data = await res.json().catch(() => null);
  if (res.status === 401) {
    location.href = "/login?next=" + encodeURIComponent(location.pathname);
    throw new ApiError("Signed out.", 401);
  }
  if (!res.ok) {
    const detail = data && (typeof data.detail === "string" ? data.detail : typeof data.error === "string" ? data.error : data.error && data.error.message);
    throw new ApiError(detail || "Something went wrong (" + res.status + ").", res.status);
  }
  return data;
}

export function commandId() {
  return (crypto.randomUUID && crypto.randomUUID()) || String(Date.now()) + Math.random().toString(16).slice(2);
}
