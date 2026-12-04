"""Print the OpenAPI document. Run: docker compose exec -T api python -m scripts.export_openapi > ../niramaya-docs/contract/openapi.json"""
import json

from app.main import app

print(json.dumps(app.openapi(), indent=2, sort_keys=True))
