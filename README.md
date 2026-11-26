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

## Agent harness and language model
`POST /api/agent/run` streams `step`, `answer` and `done` events. The model comes from `LLM_PROVIDER` (auto, openrouter, gemini, fake): `OPENROUTER_API_KEY` and `OPENROUTER_MODEL`, else `GEMINI_API_KEY`, else the offline planner, which still searches the knowledge base and case memories. A quota or network failure falls back to the offline planner with a note. Browser microphone clips (webm, ogg, wav) go to `POST /api/consults/{id}/audio?seq=n` and need ffmpeg, which the image installs. Recording needs the patient's `record` scope.

## Checking your work
There are no test suites in this repo on purpose. Run the stack, then exercise the feature for real: curl against `http://localhost:8000/api`, the browser for the web app, the device simulator in niramaya-firmware for the desk device. `docker compose exec -T api python -m scripts.seed_demo` creates the demo story and prints a device id, secret and QR.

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

## Indian drug data (optional, large)
`docker compose exec -T api python -m scripts.import_drugs --dir /tmp/drugdata` loads about 254k Indian brands (junioralive/Indian-Medicine-Dataset, `brands.csv`) and the DDInter 2.0 interaction files (`dd_*.csv`, https://ddinter2.scbdd.com/download/, CC BY-NC-SA 4.0, non-commercial). Copy the files into the container first (`docker cp`). The data is public and unreviewed, never committed, and the safety check labels everything from it as partly checked.
