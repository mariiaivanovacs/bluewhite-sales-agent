"""Поддельный HubSpot для локальной проверки сценария n8n (без демо-портала).
Повторяет ровно те вызовы CRM v3, что делает n8n/crm_sync.json, и проверяет их форму.
Запуск: docker compose --profile dev up -d fake-hubspot. Состояние: GET /_state."""

import itertools

from fastapi import FastAPI, Header, HTTPException, Request

app = FastAPI()
_ids = itertools.count(1001)
DB: dict[str, dict] = {"contacts": {}, "deals": {}, "notes": {}}
CALLS: list[dict] = []
ASSOC = {("deals", "contacts"): 3, ("notes", "contacts"): 202, ("notes", "deals"): 214}


def _auth(authorization: str | None) -> None:
    if not (authorization or "").startswith("Bearer ") or len(authorization) < 12:
        raise HTTPException(401, "missing bearer token")


def _check_assoc(kind: str, assoc: list) -> None:
    for a in assoc or []:
        to = a["to"]["id"]
        t = a["types"][0]
        target = next(k for (src, k), v in ASSOC.items() if src == kind and v == t["associationTypeId"])
        if t["associationCategory"] != "HUBSPOT_DEFINED" or to not in DB[target]:
            raise HTTPException(400, f"bad association {a}")


def _new(kind: str, body: dict) -> dict:
    if not isinstance(body.get("properties"), dict):
        raise HTTPException(400, "properties required")
    _check_assoc(kind, body.get("associations"))
    oid = str(next(_ids))
    DB[kind][oid] = {"properties": dict(body["properties"]), "associations": body.get("associations") or []}
    return {"id": oid, "properties": body["properties"]}


@app.post("/crm/v3/objects/{kind}")
async def create(kind: str, req: Request, authorization: str | None = Header(None)):
    _auth(authorization)
    body = await req.json()
    CALLS.append({"op": "create", "kind": kind, "body": body})
    if kind == "contacts":
        email = body["properties"].get("email")
        if email and any(c["properties"].get("email") == email for c in DB["contacts"].values()):
            raise HTTPException(409, "Contact already exists")
    return _new(kind, body)


@app.patch("/crm/v3/objects/{kind}/{oid}")
async def update(kind: str, oid: str, req: Request, authorization: str | None = Header(None)):
    _auth(authorization)
    body = await req.json()
    CALLS.append({"op": "update", "kind": kind, "id": oid, "body": body})
    if oid not in DB[kind]:
        raise HTTPException(404, "not found")
    DB[kind][oid]["properties"].update(body["properties"])
    return {"id": oid, "properties": DB[kind][oid]["properties"]}


@app.post("/crm/v3/objects/contacts/batch/upsert")
async def upsert(req: Request, authorization: str | None = Header(None)):
    _auth(authorization)
    body = await req.json()
    CALLS.append({"op": "upsert", "kind": "contacts", "body": body})
    out = []
    for i in body["inputs"]:
        if i.get("idProperty") != "email":
            raise HTTPException(400, "idProperty must be email")
        hit = next((k for k, c in DB["contacts"].items() if c["properties"].get("email") == i["id"]), None)
        if hit:
            DB["contacts"][hit]["properties"].update(i["properties"])
        else:
            hit = _new("contacts", {"properties": {**i["properties"], "email": i["id"]}})["id"]
        out.append({"id": hit, "properties": DB["contacts"][hit]["properties"]})
    return {"status": "COMPLETE", "results": out}


@app.get("/_state")
def state():
    return {"db": DB, "calls": CALLS}


@app.post("/_reset")
def reset():
    for v in DB.values():
        v.clear()
    CALLS.clear()
    return {"ok": True}
