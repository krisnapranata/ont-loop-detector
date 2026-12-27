"""Rantai modem: OLT -> modem induk -> port LAN (VLAN hotspot) -> modem turunan -> turunan berikutnya.

Modem turunan biasanya tidak terdaftar di ACS, jadi rantainya diisi operator. Fungsi di sini murni (tanpa I/O).
"""
from __future__ import annotations

import re
import secrets

from .util import mac_add, norm_mac

MAX_NODES, MAX_DEPTH = 1000, 10
MAC_SPREAD = 4  # satu modem memakai beberapa MAC berurutan; yang di stiker belum tentu yang terlihat di switch
_TEXT = re.compile(r"^[^\x00-\x1f\x7f]*$")


class ChainError(ValueError):
    """Isian ditolak; pesannya layak ditampilkan ke pengguna."""


def _text(v, label: str, limit: int) -> str:
    s = str(v or "").strip()
    if len(s) > limit or not _TEXT.match(s):
        raise ChainError(f"{label} maksimal {limit} karakter dan tanpa baris baru.")
    return s


def build(payload: dict, nodes: list[dict]) -> dict:
    """Validasi isian formulir menjadi satu modem dalam rantai (baru, atau pengganti bila id sudah ada)."""
    by_id = {n["id"]: n for n in nodes}
    nid = str(payload.get("id") or "")
    if nid and nid not in by_id:
        raise ChainError("Modem ini sudah tidak ada di daftar. Muat ulang halaman.")
    if not nid and len(nodes) >= MAX_NODES:
        raise ChainError(f"Daftar sudah penuh ({MAX_NODES} modem).")
    parent = str(payload.get("parent") or "")
    if parent and parent not in by_id:
        raise ChainError("Modem induk tidak ditemukan.")
    name = _text(payload.get("name"), "Nama lokasi", 60)
    if not name:
        raise ChainError("Nama lokasi wajib diisi.")
    serial = _text(payload.get("serial"), "Serial", 40).upper()
    if not parent and not serial:
        raise ChainError("Modem induk harus punya serial seperti di ACS, supaya diketahui ada di OLT mana.")
    raw = str(payload.get("mac") or "").strip()
    mac = norm_mac(raw)
    if raw and not mac:
        raise ChainError("MAC harus 12 digit heksadesimal, misalnya 0c:37:47:12:34:56.")
    for n in nodes:
        if n["id"] == nid:
            continue
        if mac and n["mac"] == mac:
            raise ChainError(f"MAC itu sudah dipakai {n['name']}.")
        if serial and n["serial"] == serial:
            raise ChainError(f"Serial itu sudah dipakai {n['name']}.")
    depth, up = 1, parent
    while up:
        if up == nid:
            raise ChainError("Modem tidak bisa menjadi turunan dari dirinya sendiri.")
        depth, up = depth + 1, by_id.get(up, {}).get("parent", "")
        if depth > MAX_DEPTH:
            raise ChainError(f"Rantai maksimal {MAX_DEPTH} tingkat.")
    return {"id": nid or secrets.token_hex(4), "parent": parent, "name": name, "serial": serial, "mac": mac,
            "port": _text(payload.get("port"), "Port LAN", 20), "note": _text(payload.get("note"), "Catatan", 200)}


def path(nid: str, by_id: dict[str, dict]) -> list[dict]:
    """Dari modem induk sampai modem ini."""
    out: list[dict] = []
    while nid in by_id and len(out) <= MAX_DEPTH:
        out.append(by_id[nid])
        nid = by_id[nid]["parent"]
    return out[::-1]


def port_number(text: str) -> int:
    m = re.search(r"\d+", text or "")
    return int(m[0]) if m else 0


def cut_point(p: list[dict], ids: dict[str, str]) -> dict:
    """Port LAN terdekat ke ujung yang bisa dimatikan lewat ACS: milik modem terdekat di atasnya yang ada di ACS."""
    for up, child in zip(p[-2::-1], p[:0:-1]):
        if up["serial"] in ids:
            return {"id": ids[up["serial"]], "name": up["name"], "port": port_number(child["port"])}
    return {"id": ids[p[0]["serial"]], "name": p[0]["name"], "port": 0} if p and p[0]["serial"] in ids else {}


def label(nid: str, by_id: dict[str, dict]) -> str:
    return " › ".join(n["name"] for n in path(nid, by_id))


def parent_serials(nodes: list[dict]) -> set[str]:
    """Serial modem yang memang memberi jaringan ke modem lain lewat port LAN."""
    have_child = {n["parent"] for n in nodes if n["parent"]}
    return {n["serial"] for n in nodes if n["serial"] and n["id"] in have_child}


def evaluate(nodes: list[dict], trunk_by_serial: dict[str, str], table: dict[str, str], trunks: set[str],
             events: dict[str, int], flapping: set[str], causes: dict[str, int], ids: dict[str, str]) -> list[dict]:
    """Keadaan tiap modem dalam rantai menurut switch.

    issue: 'two_paths' = MAC-nya bolak-balik antar-trunk; 'other_trunk' = muncul di trunk yang bukan jalur induknya."""
    by_id = {n["id"]: n for n in nodes}
    own = {n["mac"] for n in nodes if n["mac"]}
    near = [0] + [d * s for d in range(1, MAC_SPREAD + 1) for s in (1, -1)]
    out = []
    for n in nodes:
        p = path(n["id"], by_id)
        expected = trunk_by_serial.get(p[0]["serial"], "") if p else ""
        cands = [m for m in (mac_add(n["mac"], d) for d in near) if m == n["mac"] or m not in own] if n["mac"] else []
        seen = [m for m in cands if m in table or m in events]
        flap = next((m for m in seen if m in flapping), "")
        here = flap or (seen[0] if seen else "")
        at = table.get(here, "")
        issue = "two_paths" if flap else "other_trunk" if expected and at in trunks and at != expected else ""
        up = by_id.get(n["parent"])
        out.append({**n, "path": [x["name"] for x in p], "depth": len(p), "trunk": expected, "seen_mac": here, "seen_at": at,
                    "issue": issue, "cut": cut_point(p, ids), "caused": causes.get(n["id"], 0),
                    "cable": f"{up['name']}{' (' + up_port + ')' if (up_port := n['port']) else ''} → {n['name']}" if up else ""})
    return out


def suspicious(items: list[dict], loop_active: bool) -> list[dict]:
    """Yang perlu ditampilkan: jalur ganda kapan pun, dan saat loop juga lokasi yang pernah jadi penyebab."""
    rank = {"two_paths": 0, "other_trunk": 1, "": 2}
    pick = [x for x in items if x["issue"] or (loop_active and x["caused"])]
    # dari ujung rantai lebih dulu: mencabut di ujung memutus paling sedikit pelanggan
    return sorted(pick, key=lambda x: (rank[x["issue"]], -x["caused"], -x["depth"], x["name"]))[:8]
