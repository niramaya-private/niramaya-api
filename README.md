# niramaya-api

FastAPI backend and system of record for the Niramaya capstone. Decision support only, synthetic data only.

## Stack
Python 3.12, FastAPI, SQLAlchemy (async), Postgres 16 + pgvector, Neo4j 5, S3 (adobe/s3mock locally), OpenRouter (chat, OCR, embeddings) and Sarvam.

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
`POST /api/agent/run` streams `step`, `answer` and `done` events. The model comes from `LLM_PROVIDER` (auto, openrouter, gemini, fake): `OPENROUTER_API_KEY` and `OPENROUTER_MODEL` (default google/gemini-2.5-flash; an optional `GEMINI_API_KEY` is only a last resort fallback), else the offline planner, which still searches the knowledge base and case memories. A quota or network failure falls back to the offline planner with a note. Browser microphone clips (webm, ogg, wav) go to `POST /api/consults/{id}/audio?seq=n` and need ffmpeg, which the image installs. Recording needs the patient's `record` scope.

All model calls go through OpenRouter (`app/providers/openrouter.py`, with a circuit breaker): chat `OPENROUTER_MODEL`, lab report OCR `OPENROUTER_OCR_MODEL`, 256 wide embeddings `OPENROUTER_EMBED_MODEL`. Without `OPENROUTER_API_KEY` the offline fakes answer. Vectors from different embedding models are not comparable: after changing the key state or the embed model run `python -m scripts.reindex_embeddings --yes`.

## Checking your work
There are no test suites in this repo on purpose. Run the stack, then exercise the feature for real: curl against `http://localhost:8000/api`, the browser for the web app, the device simulator in niramaya-firmware for the desk device. See Demo data below for `scripts.seed_demo`.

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

## Clean database and demo data
The database holds only the 15 team accounts by default (a doctor, patient and admin login per team member, plus addresses on Thapar emails).
- Clean start: `docker compose exec -T api python -m scripts.reset_team` (empties everything except the drug tables, recreates the 15 accounts).
- Demo data: `docker compose exec -T api python -m scripts.seed_demo` fills the team accounts with synthetic Indian clinic data (14 patients for doctor Om: appointments today with waiting times, 2 consults in progress, 9 finished consults with signed prescriptions, care plans, vitals, labs with Draft values, messages, knowledge base, case memories, a demo desk device, approvals and break-glass entries for the admin console). Add `--wipe` to run `reset_team` first. Running it again without `--wipe` does nothing. It also creates 10 extra patients (`demo.patient1@niramaya.demo` to `demo.patient10@niramaya.demo`) that exist only after the seed. The `Demo desk device` is a database row, not a real ESP32, and shows as connected for 5 minutes after the seed. Local stack only. Then sign in as `orajpal_be23+doctor@thapar.edu`.

## Voice for the doctor assistant
Doctor role only. Neither route stores or audits the text, only sizes, language and engine (`agent.transcribe`, `agent.speak`). Rate limit 20 per minute per doctor each.
- `POST /api/agent/transcribe?lang=auto|hi|en|...` with the raw recording as the body (webm, ogg, wav, mp3 or mp4, up to 3 MB, about 30 seconds). Returns `{text, language, engine, simulated}` in the usual envelope. With no `SARVAM_API_KEY` the offline fake returns a clearly marked text with `simulated: true`. Errors: `AUDIO_INVALID` (empty, not audio, too large, too long), `NO_SPEECH`, `STT_UNAVAILABLE`, `AGENT_RATE_LIMIT`.
- `POST /api/agent/speak` with `{"text": "...", "language": "en"}` (text clipped to 1500 characters) returns the audio bytes as `audio/wav` with headers `X-Engine` (cartesia, sarvam or fake), `X-Language` and `X-Simulated: 1` when the offline stand-in tones were used. Privacy: with a key set the text goes to the speech provider, so the web page keeps this off by default. Errors: `TTS_UNAVAILABLE`, `VALIDATION_ERROR`, `AGENT_RATE_LIMIT`.
