"""Rute rantai modem dan catatan penyebab loop. Hanya mengubah database aplikasi, bukan perangkat."""
from __future__ import annotations

from fastapi import Body, Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse

from . import chains
from .monitor import Monitor


def register(app: FastAPI, monitor: Monitor, json_only) -> None:
    store, mutate = monitor.store, [Depends(json_only)]

    def bad(e: Exception) -> JSONResponse:
        return JSONResponse({"ok": False, "message": str(e)}, status_code=422)

    @app.get("/api/chains")
    def chains_get():
        seen = {x["id"]: x for x in monitor.snapshot().get("chain_items", [])}
        nodes = store.chains()
        by_id = {n["id"]: n for n in nodes}
        out = [{**{k: seen.get(n["id"], {}).get(k) for k in ("trunk", "seen_mac", "seen_at", "issue")},
                **n, "label": chains.label(n["id"], by_id)} for n in nodes]
        ids = {o.serial.upper(): o.id for o in monitor.acs.data or []}
        for n in out:
            n["device_id"] = ids.get(n["serial"], "")
        onts = sorted(({"serial": o.serial, "name": o.place or o.label} for o in monitor.acs.data or []),
                      key=lambda o: o["name"].lower())
        return {"nodes": out, "onts": onts}

    @app.post("/api/chains", dependencies=mutate)
    def chains_save(payload: dict = Body(...)):
        try:
            n = chains.build(payload, store.chains())
        except chains.ChainError as e:
            return bad(e)
        store.save_chain(n)
        monitor.recheck()
        return {"ok": True, "id": n["id"]}

    @app.post("/api/chains/{nid}/delete", dependencies=mutate)
    def chains_delete(nid: str):
        nodes = store.chains()
        if any(n["parent"] == nid for n in nodes):
            return bad(ValueError("Modem ini masih punya turunan. Hapus atau pindahkan turunannya dulu."))
        store.delete_chain(nid)
        monitor.recheck()
        return {"ok": True}

    @app.get("/api/incidents/{inc_id}")
    def incident(inc_id: int):
        i = store.incident(inc_id)
        if not i:
            raise HTTPException(404, "Kejadian tidak ditemukan")
        return i

    @app.put("/api/incidents/{inc_id}/cause", dependencies=mutate)
    def cause(inc_id: int, payload: dict = Body(...)):
        if not store.incident(inc_id):
            raise HTTPException(404, "Kejadian tidak ditemukan")
        by_id = {n["id"]: n for n in store.chains()}
        nid = str(payload.get("node_id") or "")
        note = str(payload.get("note") or "").strip()
        if nid and nid not in by_id:
            return bad(ValueError("Modem itu tidak ada di daftar rantai."))
        if len(note) > 300:
            return bad(ValueError("Catatan maksimal 300 karakter."))
        store.set_cause(inc_id, nid, chains.label(nid, by_id) if nid else "", note)
        monitor.recheck()
        return {"ok": True}
