# JUMA student birthdays bridge

`student-birthdays.ts` is a standalone Railway Function (Bun). It reads only
`public.students.name`, `hall`, and `birthdate`. It has no database write route,
arbitrary SQL route, student export route, or browser access to the bearer token.

Deploy in the club database's Railway project and production environment. Set
`DATABASE_URL` with the service reference `${{Postgres.DATABASE_URL}}`, and set a
fresh random base64url/hex `JUMA_STUDENTS_TOKEN` of at least 32 characters. Keep
the token in Railway variables only. The assistant uses the same token plus the
bridge's HTTPS base URL in `JUMA_STUDENTS_URL`. Do not commit credentials or lists.

- `GET /healthz`: public process/configuration status; no database read.
- `GET /v1/health`: bearer protected minimal schema/readability check.
- `POST /v1/birthdays`: bearer protected `{"names":["Фамилия Имя"]}` request;
  returns relevant `students` candidates and `truncated: false`.

Every name must contain at least two concrete tokens. Names are matched after
Unicode normalization, case folding, whitespace normalization, and ё/е folding;
word order does not matter. The assistant checks uniqueness and valid dates
before changing a note. Nothing falls back to approximate identity matching.

Reads are parameterized and use a single-client read-only transaction with
short statement/lock timeouts. More than 500 candidates fails closed. Requests
are bounded to 100 names / 32 KiB and 60 authenticated requests per minute. Public
database hosts require verified TLS; Railway internal hosts use the encrypted
private network. The function emits no driver errors or private data in logs.

Run the isolated tests with `node --test tests/test_student_bridge.mjs` (Node 24).
They exercise the actual HTTP handler with a fake database client. Live database
connectivity/schema remains a deployment check through the protected health API.

Official references used for the implementation:

- https://node-postgres.com/features/transactions
- https://node-postgres.com/features/queries
- https://node-postgres.com/features/ssl
- https://node-postgres.com/apis/client
- https://docs.railway.com/networking/private-networking
- https://bun.sh/docs/runtime/auto-install
