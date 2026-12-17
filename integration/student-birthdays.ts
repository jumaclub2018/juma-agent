/**
 * Private, read-only student birthday bridge. Deploy this entire file as a
 * Railway Function in the same project/environment as the club Postgres.
 * No student data or secrets belong in this file or in application logs.
 */
import { createHash, timingSafeEqual } from "node:crypto";

export const MAX_NAMES = 100;
export const MAX_BODY_BYTES = 32768;
export const MAX_ROWS = 500;
const MAX_ACTIVE = 4;

export class InputError extends Error {
  constructor(code, status = 400) {
    super(code);
    this.code = code;
    this.status = status;
  }
}

export function normalizeName(value) {
  if (typeof value !== "string" || value.length > 200) {
    throw new InputError("invalid_names");
  }
  const name = value.normalize("NFKC").toLowerCase().replaceAll("ё", "е")
    .replace(/[\s\u00a0]+/gu, " ").trim();
  const tokens = name.split(" ");
  if (tokens.length < 2 || tokens.length > 5 || new Set(tokens).size < 2 ||
      tokens.some(token => !/^[\p{L}][\p{L}\p{M}'’\-]*$/u.test(token))) {
    throw new InputError("invalid_names");
  }
  return tokens.sort().join(" ");
}

export function validateNames(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload) ||
      Object.keys(payload).length !== 1 || !Array.isArray(payload.names) ||
      payload.names.length < 1 || payload.names.length > MAX_NAMES) {
    throw new InputError("invalid_names");
  }
  return [...new Set(payload.names.map(normalizeName))];
}

/** Hash both sides to fixed-sized buffers; never compare bearer secrets as text. */
export function validBearer(header, token) {
  if (typeof token !== "string" || !/^[A-Za-z0-9_-]{32,256}$/.test(token) ||
      typeof header !== "string" || header.length > 280 ||
      !header.startsWith("Bearer ")) return false;
  const digest = value => createHash("sha256").update(value).digest();
  return timingSafeEqual(digest(header.slice(7)), digest(token));
}

export function databaseConfig(raw, ca = "") {
  const url = new URL(raw);
  if (!["postgres:", "postgresql:"].includes(url.protocol) || !url.hostname ||
      !url.username || !url.password) throw new Error("invalid_database_config");
  // pg's parsed URL options can override explicit ssl/options/host settings.
  // Keep the connection's authority/path and use only the fixed options below.
  url.search = "";
  const privateHost = url.hostname.endsWith(".railway.internal");
  return {
    connectionString: url.toString(),
    ssl: privateHost ? false : { rejectUnauthorized: true, ...(ca ? { ca } : {}) },
    max: 2,
    connectionTimeoutMillis: 3500,
    idleTimeoutMillis: 10000,
    statement_timeout: 3500,
    query_timeout: 4500,
    idle_in_transaction_session_timeout: 5000,
    application_name: "juma-student-birthdays",
    // A second read-only guard for every connection, before any transaction.
    options: "-c default_transaction_read_only=on",
  };
}

// Every requested token must be present in the stored full name. The assistant
// makes the final uniqueness/date checks; this bridge never guesses identities.
export const BIRTHDAY_SQL = `
  SELECT s.name, s.hall, s.birthdate
  FROM public.students AS s
  WHERE EXISTS (
    SELECT 1 FROM unnest($1::text[]) AS requested(name)
    WHERE regexp_split_to_array(
      replace(lower(normalize(btrim(s.name), NFKC)), 'ё', 'е'), '[[:space:]]+'
    ) @> string_to_array(requested.name, ' ')
  )
  LIMIT 501
`;

export async function readonlyQuery(pool, sql, values = []) {
  const client = await pool.connect();
  let failed = false;
  try {
    await client.query("BEGIN READ ONLY");
    await client.query("SET LOCAL statement_timeout = '3500ms'");
    await client.query("SET LOCAL lock_timeout = '1000ms'");
    const result = await client.query(sql, values);
    await client.query("COMMIT");
    return result.rows;
  } catch (error) {
    failed = true;
    try { await client.query("ROLLBACK"); } catch (_) { /* discard the client */ }
    throw error;
  } finally {
    // Destroy failed/timed-out clients instead of reusing a possibly active query.
    client.release(failed);
  }
}

function jsonResponse(status, payload, extra = {}) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store, private",
      "X-Content-Type-Options": "nosniff",
      "Referrer-Policy": "no-referrer",
      ...extra,
    },
  });
}

export async function readPayload(request) {
  if (!/^application\/json(?:\s*;|$)/i.test(request.headers.get("content-type") || "")) {
    throw new InputError("json_required", 415);
  }
  const advertised = request.headers.get("content-length");
  if (advertised && (!/^\d+$/.test(advertised) || Number(advertised) > MAX_BODY_BYTES)) {
    throw new InputError("body_too_large", 413);
  }
  if (!request.body) throw new InputError("invalid_json");
  const reader = request.body.getReader();
  let timer;
  let timedOut = false;
  try {
    timer = setTimeout(() => { timedOut = true; void reader.cancel(); }, 6000);
    const chunks = [];
    let size = 0;
    for (;;) {
      const { value, done } = await reader.read();
      if (timedOut) throw new InputError("request_timeout", 408);
      if (done) break;
      size += value.byteLength;
      if (size > MAX_BODY_BYTES) {
        await reader.cancel();
        throw new InputError("body_too_large", 413);
      }
      chunks.push(value);
    }
    const data = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks) { data.set(chunk, offset); offset += chunk.byteLength; }
    try { return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(data)); }
    catch (_) { throw new InputError("invalid_json"); }
  } finally {
    clearTimeout(timer);
    reader.releaseLock();
  }
}

/** Dependency injection keeps security/HTTP tests independent from production. */
export function createHandler({ pool, token, clock = () => Date.now() }) {
  const configured = Boolean(pool && typeof token === "string" && /^[A-Za-z0-9_-]{32,256}$/.test(token));
  let active = 0;
  let windowStart = 0;
  let requests = 0;
  return async request => {
    const url = new URL(request.url);
    if (url.pathname === "/healthz" && request.method === "GET") {
      return jsonResponse(200, { service: "student-birthdays", configured });
    }
    if (!["/v1/birthdays", "/v1/health"].includes(url.pathname)) {
      return jsonResponse(404, { error: "not_found" });
    }
    if (!validBearer(request.headers.get("authorization"), token)) {
      return jsonResponse(401, { error: "unauthorized" });
    }
    if (url.search) return jsonResponse(400, { error: "query_not_supported" });
    const method = url.pathname === "/v1/health" ? "GET" : "POST";
    if (request.method !== method) return jsonResponse(405, { error: "method_not_allowed" }, { Allow: method });
    if (!configured) return jsonResponse(503, { error: "source_unavailable" });
    const now = clock();
    if (now - windowStart >= 60000) { windowStart = now; requests = 0; }
    if (active >= MAX_ACTIVE || ++requests > 60) {
      return jsonResponse(429, { error: "rate_limited" }, { "Retry-After": "60" });
    }
    active++;
    try {
      if (url.pathname === "/v1/health") {
        await readonlyQuery(pool, "SELECT name, hall, birthdate FROM public.students LIMIT 0");
        return jsonResponse(200, { status: "ready", source: "juma_students" });
      }
      const names = validateNames(await readPayload(request));
      const rows = await readonlyQuery(pool, BIRTHDAY_SQL, [names]);
      if (rows.length > MAX_ROWS) return jsonResponse(409, { error: "too_many_matches" });
      const students = rows.map(row => ({
        name: row.name,
        hall: row.hall ?? "",
        birthdate: row.birthdate ?? "",
      }));
      // Reject malformed source values instead of returning accidental data or
      // truncating an identity/date into a plausible but incorrect value.
      if (students.some(row => typeof row.name !== "string" || row.name.length > 300 ||
          typeof row.hall !== "string" || row.hall.length > 200 ||
          typeof row.birthdate !== "string" || row.birthdate.length > 100)) {
        return jsonResponse(503, { error: "source_invalid" });
      }
      return jsonResponse(200, { students, truncated: false });
    } catch (error) {
      if (error instanceof InputError) return jsonResponse(error.status, { error: error.code });
      // Never log driver errors: they can contain usernames, SQL values or URLs.
      return jsonResponse(503, { error: "source_unavailable" });
    } finally { active--; }
  };
}

// Node imports this file for isolated tests; Bun runs the deployed function.
if (typeof Bun !== "undefined" && import.meta.main) {
  let pool = null;
  try {
    if (Bun.env.DATABASE_URL) {
      const { default: pg } = await import("pg@8.16.3");
      pool = new pg.Pool(databaseConfig(Bun.env.DATABASE_URL, Bun.env.JUMA_DATABASE_CA || ""));
      pool.on("error", () => { /* no sensitive driver logging */ });
    }
  } catch (_) { /* start closed so configured status remains observable */ }
  Bun.serve({
    hostname: "::",
    port: Number(Bun.env.PORT || 3000),
    maxRequestBodySize: MAX_BODY_BYTES,
    idleTimeout: 10,
    fetch: createHandler({ pool, token: Bun.env.JUMA_STUDENTS_TOKEN || "" }),
    error: () => jsonResponse(500, { error: "internal_error" }),
  });
}
