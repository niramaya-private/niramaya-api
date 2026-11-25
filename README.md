# niramaya-api

FastAPI backend and system of record for the Niramaya capstone. Decision support only, synthetic data only.

## Stack
Python 3.12, FastAPI, SQLAlchemy (async), Postgres 16 + pgvector, Neo4j 5, S3 (adobe/s3mock locally), Gemini and Sarvam (later phases).

## Run locally
```
cp .env.example .env
docker compose up -d --build
docker compose exec api python -m scripts.seed
```
API at http://localhost:8000/api, docs at http://localhost:8000/api/docs. Everything is under the `/api` prefix, as on AWS.

Seeded logins (request a code at `/api/auth/otp/request`, the code is returned as `dev_code` while `OTP_RETURN_CODE=true`):
`doctor@niramaya.demo`, `admin@niramaya.demo`, `desk@niramaya.demo`, `ravi.kumar@niramaya.demo`.

## Verify (no unit tests, phase scripts instead)
```
docker compose exec api python -m scripts.verify_phase1   # 65 checks: errors, OTP, tokens, roles, audit, races
docker compose exec api python -m scripts.verify_phase2   # 128 checks: consent gate, clinical data, vitals, documents, labs, graph
docker compose exec api python -m scripts.verify_phase3   # 74 checks: QR, device signing, scan to live event, capture, websocket
./scripts/verify_failures.sh                              # stops neo4j, postgres and storage, checks 503s, clean failure and recovery (21 checks)
```

## Conventions
- One envelope: `{data, error: {code, message, details?}, meta: {request_id}}`. Stable UPPER_SNAKE codes.
- Every response carries `X-Request-Id`. Unhandled errors return `INTERNAL_ERROR` with no internals leaked. Unreachable dependencies return 503 `DEPENDENCY_UNAVAILABLE` with `Retry-After`.
- Config only from env vars named like the SSM parameters. Outside `ENV=dev` the app refuses to start on the default `JWT_SECRET`.
- OTP: 30 s resend gap, 10 per hour, 5 wrong attempts lock the code. Refresh tokens rotate, and reusing an old one revokes the whole session family.

## Error codes so far
`AUTH_REQUIRED`, `TOKEN_INVALID`, `TOKEN_EXPIRED`, `ACCOUNT_DISABLED`, `FORBIDDEN`, `REFRESH_INVALID`, `REFRESH_EXPIRED`, `REFRESH_REUSED`, `OTP_NOT_REQUESTED`, `OTP_INVALID`, `OTP_EXPIRED`, `OTP_LOCKED`, `OTP_TOO_SOON`, `OTP_HOURLY_LIMIT`, `OTP_DELIVERY_NOT_CONFIGURED`, `INVALID_IDENTIFIER`, `INVALID_JSON`, `VALIDATION_ERROR`, `NOT_FOUND`, `METHOD_NOT_ALLOWED`, `NOT_READY`, `DEPENDENCY_UNAVAILABLE`, `DATABASE_UNAVAILABLE`, `INTERNAL_ERROR`.

## Deploy
Images are pushed to ECR and run by `niramaya-infra`. Build with `docker buildx build --platform linux/arm64 ...`.

## Consent model
Doctors only see a patient while the patient has an active, unexpired grant with the right scope (`read`, `write`). Admin and front desk have no clinical access. Denials and all writes are audited. Machine output (lab values from OCR) stays `draft` until a doctor confirms it.

## QR and devices
Patients make a QR with the scopes and duration they choose. A registered, signed desk device scans it, the assigned doctor gets a time-limited grant and a live WebSocket event. See the `device-protocol` skill in niramaya-docs. A stdlib-only device simulator lives in niramaya-firmware/tools/sim_device.py and was cross-checked against the API from the host.
