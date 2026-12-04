# niramaya-api

Backend and system of record for **Niramaya**, a clinic assistant built as a capstone project at TIET Patiala (CPG 2026-28). It is a FastAPI service that owns authentication, patient consent, consults, prescriptions, drug safety checks, a cited question answering assistant, a patient graph and the signed protocol used by desk devices. Every client in the project is a thin client: clinical decisions are made here.

## Architecture

```
 doctor web   admin console   patient iOS app   Telegram bot   desk device (ESP32 or simulator)
      \             |               |                |                  /
       +------------+---------------+----------------+-----------------+
                                    |   HTTPS, everything under /api
                              +-----v------+
                              |  niramaya  |  FastAPI, async SQLAlchemy
                              |    -api    |
                              +--+---+---+-+
                                 |   |   |
                  Postgres 16 + pgvector  Neo4j 5    S3 (s3mock locally)
                  (system of record,      (patient and drug graph)  (documents, audio)
                   embeddings)
                                 |
                     Gemini / OpenRouter (LLM, OCR, embeddings), Sarvam / Cartesia (speech)
```

All repositories live under the `niramaya-private` GitHub organization.

| Repo | Role |
|---|---|
| niramaya-api | This repo. Backend and system of record. |
| niramaya-web | Doctor dashboard (Next.js). |
| niramaya-admin | Admin console: staff, approvals, audit, devices (Next.js, authenticator sign in). |
| niramaya-ios | Patient app (SwiftUI, HealthKit). |
| niramaya-bot | Telegram patient bot (TypeScript, grammY). Talks to the API with a shared service key. |
| niramaya-firmware | Desk device (ESP32-S3, PlatformIO) and a device simulator. |
| niramaya-infra | AWS deployment with Terraform: one EC2 host running docker compose. |
| niramaya-docs | Specification, API contract and demo script. |

The API serves everything under the `/api` prefix and the proxy does not strip it, because devices sign the full request path.

## Stack

- Python 3.12, FastAPI, Uvicorn, Pydantic v2
- SQLAlchemy 2 (async) on Postgres 16 with pgvector
- Neo4j 5 for the patient graph and the drug interaction graph
- S3 through boto3 (adobe/s3mock for local runs)
- Gemini for LLM, OCR and embeddings (OpenRouter is an alternative LLM route); Sarvam for speech to text, translation and text to speech (Cartesia optional for speech output)
- WeasyPrint for prescription PDFs, an ONNX speaker model (CPU) to tell doctor from patient by voice, ffmpeg for browser audio
- Dependencies managed with uv (`pyproject.toml`, `uv.lock`); the image builds for linux/arm64 and linux/amd64

## Features

**Auth.** One time codes by email (Resend) or returned in the response in dev, JWT access tokens, rotating refresh tokens where reuse of an old token revokes the whole session family, and rate limits and lockouts on codes. Roles: patient, doctor, front desk, admin. The admin console signs in with an authenticator app (RFC 6238 TOTP).

**Consent and QR.** A doctor sees a patient only while the patient has an active, unexpired grant with the right scope (`read`, `write`, `record`). Patients create a QR code choosing scopes and duration. Admin and front desk roles have no clinical access. Every patient data read is consent checked and every denial and write is written to an audit log. A break-glass path for emergencies is itself audited and visible to admins.

**Signed device protocol.** Desk devices are registered by an admin and sign each request with HMAC-SHA256 over method, path with query, timestamp, nonce and body hash. Requests outside a 5 minute clock skew window or that reuse a nonce are rejected. A device scans a patient QR, the assigned doctor receives a time limited grant, and a live WebSocket event notifies the doctor's dashboard. A browser fallback shares the same scan flow.

**Consult scribe.** Audio is captured live or uploaded in chunks, transcribed (Sarvam, with an offline fake), split by speaker, translated, and turned into structured draft output: symptoms, orders and a prescription. The doctor edits and signs. Machine output is stored as **Draft** and shown as Draft, Confirmed or Unknown, never presented as confirmed until a clinician confirms it. Signed prescriptions are rendered as PDFs in the patient's language. Lab documents go through OCR and their values stay Draft until confirmed.

**Drug safety engine.** A deterministic checker with no model in the loop. It checks drug to drug interactions, duplicate therapy, allergy and cross-allergy, condition and lab based rules, and dose limits. It can load about 254k Indian brand names and the DDInter 2.0 interaction data (optional import), and mirrors the catalog into Neo4j. Results are ranked info, warning or critical, and anything not covered is reported as partly checked or unknown, never as safe.

**Cited RAG with refusal.** The assistant retrieves from the clinic knowledge base, the patient's own record (consent checked) and case memories using hybrid keyword and vector search. Every answer carries citations; if nothing relevant is retrieved it refuses instead of guessing. Rules run before any model: emergency phrases get fixed advice to seek urgent care, and requests to change medicines are redirected to the doctor, in 8 languages (en, hi, ml, ta, te, kn, bn, mr). `POST /api/agent/run` streams the multi step doctor assistant as server sent events.

**Patient graph.** Patients, conditions, allergies, medications, consults and documents are synced into Neo4j so the dashboard can show relationships and the safety engine can traverse drug interactions. Postgres stays the source of truth for current medicines.

**Also included.** Appointments, vitals and care plans, patient and doctor messaging, a Telegram bot link and outbox, data export and erasure, field level encryption of sensitive columns (`FIELD_KEY`), and a stale consult sweeper.

## Response envelope

Every response, including errors, has the same shape:

```json
{
  "data": { },
  "error": null,
  "meta": { "request_id": "..." }
}
```

On failure `data` is null and `error` is `{ "code": "CONSENT_REQUIRED", "message": "..." }` (codes are stable UPPER_SNAKE strings; `details` is optional). Every response carries an `X-Request-Id` header. Unhandled errors return `INTERNAL_ERROR` without internals, and unreachable dependencies return 503 `DEPENDENCY_UNAVAILABLE` with `Retry-After`. Interactive docs are served at `/api/docs`.

## Run locally

Requires Docker (OrbStack or Docker Desktop).

```bash
cp .env.example .env
# Generate real values for the two secrets and paste them into .env:
openssl rand -hex 32   # use for JWT_SECRET
openssl rand -hex 32   # use for FIELD_KEY

docker compose up -d --build
docker compose exec api python -m scripts.seed
```

The API is at http://localhost:8000/api and the docs at http://localhost:8000/api/docs. The compose file starts Postgres with pgvector, Neo4j, an S3 mock and the API with auto reload.

With `ENV=dev` and `OTP_RETURN_CODE=true`, sign in by requesting a code at `POST /api/auth/otp/request`; the code comes back in the response as `dev_code`. Seeded logins: `doctor@niramaya.demo`, `admin@niramaya.demo`, `desk@niramaya.demo`, `ravi.kumar@niramaya.demo`. Outside `ENV=dev` the app refuses to start on a placeholder or short `JWT_SECRET` or `FIELD_KEY`.

Optional data scripts, all for local use only:

```bash
docker compose exec -T api python -m scripts.seed_demo            # synthetic clinic data (add --wipe to reset first)
docker compose exec -T api python -m scripts.reset_team           # empty the database except drug tables
docker compose exec -T api python -m scripts.import_drugs --dir /tmp/drugdata   # Indian brands and DDInter files, copied in first
```

DDInter data is licensed CC BY-NC-SA 4.0 (non-commercial) and is never committed.

### Configuration

Configuration comes only from environment variables, named like the AWS SSM parameters. See `.env.example`.

- Core: `ENV`, `DATABASE_URL`, `POSTGRES_PASSWORD`, `NEO4J_URI`, `NEO4J_USER`, `NEO4J_PASSWORD`, `S3_BUCKET`, `S3_ENDPOINT_URL`, `AWS_REGION`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`
- Secrets: `JWT_SECRET`, `FIELD_KEY`
- Providers (all optional): `GEMINI_API_KEY`, `SARVAM_API_KEY`, `OPENROUTER_API_KEY`, `OPENROUTER_MODEL`, `LLM_PROVIDER`, `CARTESIA_API_KEY`, `RESEND_API_KEY`, `MAIL_FROM`, `MAIL_ONLY_TO`
- Other: `OTP_RETURN_CODE`, `BOT_API_KEY`, `TELEGRAM_BOT_USERNAME`

**Offline fakes.** With no provider keys set, everything still runs: speech, translation, OCR, embeddings and the LLM fall back to deterministic offline fakes (outputs are clearly marked simulated), and the assistant uses an offline planner that still searches the knowledge base and case memories. A quota or network failure at a real provider falls back to the same planner with a note.

There is no automated test suite in this repo by design. Features are checked by running the stack and exercising them with curl, the web apps and the device simulator in niramaya-firmware.

## Project structure

```
app/
  main.py          app wiring, routers, lifespan tasks
  config.py        settings from environment variables
  models.py        SQLAlchemy models
  core/            envelope, errors, auth dependencies, crypto, middleware
  auth/ admin/     one time codes, sessions, TOTP, staff, break-glass
  patients/ clinical/ appointments/ careplan/ documents/ messages/
  hardware/        device auth (HMAC), QR, scan flow, device admin, camera socket
  consults/        scribe: audio, diarization, extraction, wrap-up, sweeper
  prescriptions/   drafting, signing, PDF
  drugs/ safety/   drug catalog and the deterministic safety engine
  rag/ kb/         hybrid retrieval, citation gate, knowledge base
  agents/          doctor assistant harness, tools, voice routes
  providers/       Gemini, Sarvam, OpenRouter, Resend adapters and offline fakes
  graph.py graph_sync.py   Neo4j driver and patient graph sync
  audit/ privacy/ telegram/ realtime/ procedures/ doctor/ me/ health/
scripts/           seed, demo data, drug import, OpenAPI export
Dockerfile  docker-compose.yml  pyproject.toml  uv.lock
```

## Team

Om Rajpal, Jasvin Taneja, Dhruv Gupta, Mudrika Kumawat and Jasleen Kaur. Mentor: Dr. Payal Mittal. Thapar Institute of Engineering and Technology, Patiala, CPG 2026-28.

No license file is included yet; all rights are reserved by the authors until one is added.

---

Niramaya is a university project for decision support only. All data in this repository and its demos is synthetic. It is not a medical device and must not be used for real clinical care.
