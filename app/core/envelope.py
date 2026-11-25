from app.core.context import request_id_var


def ok(data=None, meta: dict | None = None) -> dict:
    m = {"request_id": request_id_var.get()}
    if meta:
        m.update(meta)
    return {"data": data, "error": None, "meta": m}
