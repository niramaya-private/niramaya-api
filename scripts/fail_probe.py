"""Used by verify_failures.sh: python -m scripts.fail_probe <neo4j|s3>. Prints one result line per probe."""
import sys
import uuid

import httpx

from scripts._lib import BASE, err, login

mode = sys.argv[1]
c = httpx.Client(base_url=BASE, timeout=30)
P = login(c, f"probe.{uuid.uuid4().hex[:8]}@example.com")
h = P["h"]
if mode == "neo4j":
    r = c.post("/api/patients/me/allergies", headers=h, json={"substance": "Dust"})
    print("write_with_neo4j_down", r.status_code)
    r = c.get("/api/patients/me/graph", headers=h)
    print("graph_when_down", r.status_code, err(r))
    print("reads_still_work", c.get("/api/patients/me/allergies", headers=h).status_code)
elif mode == "s3":
    r = c.post("/api/patients/me/documents", headers=h, files={"file": ("a.txt", b"Sodium 140 mmol/L (135-145)\n", "text/plain")})
    print("upload_with_s3_down", r.status_code, err(r))
    docs = c.get("/api/patients/me/documents", headers=h).json()["data"]
    print("documents_left_behind", len(docs))
    print("other_routes_fine", c.get("/api/patients/me/allergies", headers=h).status_code)
