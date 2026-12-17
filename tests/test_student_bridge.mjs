import assert from "node:assert/strict";
import { test } from "node:test";
import {
  createHandler, databaseConfig, normalizeName, validateNames, validBearer,
  readonlyQuery, BIRTHDAY_SQL, MAX_BODY_BYTES, MAX_ROWS,
} from "../integration/student-birthdays.ts";

const TOKEN = "test_token_for_isolated_bridge_tests_00000000";
const fakePool = (rows = [], fail = false) => {
  const calls = [];
  let releases = [];
  return {
    calls,
    releases,
    async connect() {
      calls.push({ text: "CONNECT" });
      return {
        async query(text, values) {
          calls.push({ text, values });
          if (fail && text === BIRTHDAY_SQL) throw new Error("secret_driver_detail");
          return { rows: text === BIRTHDAY_SQL ? rows : [] };
        },
        release(destroy) { releases.push(destroy); },
      };
    },
  };
};
const request = (body = { names: ["Тестов Андрей"] }, options = {}) => new Request(
  "https://bridge.example/v1/birthdays",
  { method: "POST", body: JSON.stringify(body), headers: {
    "content-type": "application/json", "authorization": `Bearer ${TOKEN}`,
    ...(options.headers || {}),
  }, ...Object.fromEntries(Object.entries(options).filter(([key]) => key !== "headers")) },
);

test("normalizes full names without fuzzy matching or initials", () => {
  assert.equal(normalizeName("  Ёлкин\u00a0Пётр "), "елкин петр");
  assert.equal(normalizeName("Пётр Ёлкин"), "елкин петр");
  assert.equal(normalizeName("Пётр Ёлкин Иванович"), "елкин иванович петр");
  assert.throws(() => normalizeName("Тестов"));
  assert.throws(() => normalizeName("Тестов А."));
  assert.throws(() => normalizeName("Тестов Андрей; DROP TABLE students"));
  assert.throws(() => normalizeName("Андрей Андрей"));
});

test("request must contain only bounded concrete names", () => {
  assert.deepEqual(validateNames({ names: ["Тестов Андрей", "Андрей Тестов"] }), ["андрей тестов"]);
  for (const payload of [null, [], { names: [] }, { names: [null] },
      { names: ["Тестов Андрей"], sql: "SELECT *" }, { names: Array(101).fill("Тестов Андрей") }]) {
    assert.throws(() => validateNames(payload));
  }
});

test("bearer is mandatory and unconfigured or malformed secrets fail closed", () => {
  assert.equal(validBearer(`Bearer ${TOKEN}`, TOKEN), true);
  for (const header of [null, TOKEN, `Basic ${TOKEN}`, `Bearer ${TOKEN}x`, `Bearer ${TOKEN}\n`]) {
    assert.equal(validBearer(header, TOKEN), false);
  }
  assert.equal(validBearer("Bearer short", "short"), false);
  assert.equal(validBearer("Bearer ", ""), false);
});

test("database transport cannot downgrade public TLS through query options", () => {
  const external = databaseConfig("postgres://test:password@db.example/test?sslmode=no-verify&options=unsafe&host=localhost");
  assert.deepEqual(external.ssl, { rejectUnauthorized: true });
  assert.equal(new URL(external.connectionString).search, "");
  assert.equal(external.options, "-c default_transaction_read_only=on");
  assert.equal(databaseConfig("postgres://test:password@postgres.railway.internal/test").ssl, false);
  assert.deepEqual(databaseConfig("postgres://test:password@db.example/test", "test-ca").ssl,
    { rejectUnauthorized: true, ca: "test-ca" });
  assert.throws(() => databaseConfig("https://test:password@db.example/test"));
});

test("public health and unauthenticated requests never touch student DB", async () => {
  const pool = fakePool();
  const handle = createHandler({ pool, token: TOKEN });
  const health = await handle(new Request("https://bridge.example/healthz"));
  assert.deepEqual(await health.json(), { service: "student-birthdays", configured: true });
  const unauthorized = await handle(request(undefined, { headers: { authorization: "" } }));
  assert.equal(unauthorized.status, 401);
  assert.equal(pool.calls.length, 0);
  assert.equal(health.headers.get("access-control-allow-origin"), null);
  assert.match(health.headers.get("cache-control"), /no-store/);
});

test("configuration failure stays closed", async () => {
  const handle = createHandler({ pool: null, token: TOKEN });
  const res = await handle(request());
  assert.equal(res.status, 503);
  assert.deepEqual(await res.json(), { error: "source_unavailable" });
});

test("successful lookup returns only allowed fields and parameterizes names", async () => {
  const pool = fakePool([{ name: "Тестов Андрей Иванович", hall: "Тестовый зал", birthdate: "2015-03-04", parent_contact: "never expose" }]);
  const res = await createHandler({ pool, token: TOKEN })(request());
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), { students: [{ name: "Тестов Андрей Иванович", hall: "Тестовый зал", birthdate: "2015-03-04" }], truncated: false });
  const query = pool.calls.find(item => item.text === BIRTHDAY_SQL);
  assert.deepEqual(query.values, [["андрей тестов"]]);
  assert.equal(query.text.includes("Тестов"), false);
  assert.ok(pool.calls.some(item => item.text === "BEGIN READ ONLY"));
  assert.ok(pool.calls.some(item => item.text === "COMMIT"));
  assert.deepEqual(pool.releases, [false]);
});

test("private health verifies minimal schema without reading student rows", async () => {
  const pool = fakePool();
  const res = await createHandler({ pool, token: TOKEN })(new Request("https://bridge.example/v1/health", {
    headers: { authorization: `Bearer ${TOKEN}` },
  }));
  assert.deepEqual(await res.json(), { status: "ready", source: "juma_students" });
  assert.ok(pool.calls.some(item => item.text === "SELECT name, hall, birthdate FROM public.students LIMIT 0"));
});

test("wrong method and query credentials are rejected before DB access", async () => {
  const pool = fakePool();
  const handle = createHandler({ pool, token: TOKEN });
  const get = await handle(new Request("https://bridge.example/v1/birthdays", {
    headers: { authorization: `Bearer ${TOKEN}` },
  }));
  assert.equal(get.status, 405);
  const query = await handle(new Request("https://bridge.example/v1/health?names=secret", {
    headers: { authorization: `Bearer ${TOKEN}` },
  }));
  assert.equal(query.status, 400);
  assert.equal(pool.calls.length, 0);
});

test("JSON size limits cover content-length and streamed bodies", async () => {
  const pool = fakePool();
  const handle = createHandler({ pool, token: TOKEN });
  const wrongType = await handle(request(undefined, { headers: { "content-type": "text/plain" } }));
  assert.equal(wrongType.status, 415);
  const bigHeader = await handle(request(undefined, { headers: { "content-length": String(MAX_BODY_BYTES + 1) } }));
  assert.equal(bigHeader.status, 413);
  const streamed = new Request("https://bridge.example/v1/birthdays", {
    method: "POST", duplex: "half", body: new ReadableStream({ start(c) { c.enqueue(new Uint8Array(MAX_BODY_BYTES + 1)); c.close(); } }),
    headers: { "content-type": "application/json", authorization: `Bearer ${TOKEN}` },
  });
  assert.equal((await handle(streamed)).status, 413);
  assert.equal(pool.calls.length, 0);
});

test("invalid JSON and unknown fields cannot become SQL", async () => {
  const pool = fakePool();
  const handle = createHandler({ pool, token: TOKEN });
  assert.equal((await handle(request(undefined, { body: "{" }))).status, 400);
  assert.equal((await handle(request({ names: ["Тестов Андрей"], sql: "SELECT * FROM users" }))).status, 400);
  assert.equal(pool.calls.length, 0);
});

test("query failures roll back, discard connection and redact details", async () => {
  const pool = fakePool([], true);
  const res = await createHandler({ pool, token: TOKEN })(request());
  assert.equal(res.status, 503);
  assert.deepEqual(await res.json(), { error: "source_unavailable" });
  assert.ok(pool.calls.some(item => item.text === "ROLLBACK"));
  assert.deepEqual(pool.releases, [true]);
});

test("excess matches never return a misleading partial directory", async () => {
  const pool = fakePool(Array(MAX_ROWS + 1).fill({ name: "Тестов Андрей", hall: "", birthdate: "" }));
  const res = await createHandler({ pool, token: TOKEN })(request());
  assert.equal(res.status, 409);
  assert.deepEqual(await res.json(), { error: "too_many_matches" });
});

test("invalid source types are rejected rather than silently coerced", async () => {
  const pool = fakePool([{ name: "Тестов Андрей", hall: "", birthdate: { unexpected: true } }]);
  const res = await createHandler({ pool, token: TOKEN })(request());
  assert.equal(res.status, 503);
  assert.deepEqual(await res.json(), { error: "source_invalid" });
});

test("per-minute request cap protects the source database", async () => {
  const pool = fakePool();
  let clock = 60000;
  const handle = createHandler({ pool, token: TOKEN, clock: () => clock });
  for (let i = 0; i < 60; i++) assert.equal((await handle(request())).status, 200);
  const before = pool.calls.length;
  assert.equal((await handle(request())).status, 429);
  assert.equal(pool.calls.length, before);
  clock += 60000;
  assert.equal((await handle(request())).status, 200);
});
