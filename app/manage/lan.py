"""Port LAN sebuah ONT lewat ACS: baca keadaannya, matikan, dan nyalakan lagi."""
from __future__ import annotations

import re

from . import ManageError

BASE = "InternetGatewayDevice.LANDevice.1.LANEthernetInterfaceConfig"
_KEY = re.compile(re.escape(BASE) + r"\.(\d+)\.(Enable|Status|Stats\.PacketsReceived|Stats\.PacketsSent)$")
_FIELD = {"Enable": "enable", "Status": "status", "Stats.PacketsReceived": "rx", "Stats.PacketsSent": "tx"}
SAMPLE = [{"port": i, "enable": True, "status": "Up" if i == 2 else "NoLink", "rx": None, "tx": None, "writable": True}
          for i in range(1, 5)]


def _bool(v):
    return None if v is None or v == "" else str(v).lower() in ("1", "true")


def parse_ports(doc: dict) -> list[dict]:
    out: dict[int, dict] = {}
    for k, v in doc.items():
        m = _KEY.match(k)
        if not m or not isinstance(v, dict):
            continue
        p = out.setdefault(int(m[1]), {"port": int(m[1]), "enable": None, "status": "", "rx": None, "tx": None, "writable": False})
        val = v.get("value")
        val = val[0] if isinstance(val, list) and val else None
        name = _FIELD[m[2]]
        if name == "enable":
            p["enable"], p["writable"] = _bool(val), bool(v.get("writable"))
        elif name == "status":
            p["status"] = str(val or "")
        else:
            p[name] = int(val) if str(val).isdigit() else None
    return [out[k] for k in sorted(out)]


def _states(r: dict) -> set[str]:
    return {str(t.get("status") or "") for t in r["tasks"] if isinstance(t, dict)}


def read(acs, device_id: str) -> list[dict]:
    """Minta ONT melaporkan port LAN-nya sekarang (hanya membaca)."""
    st = _states(acs.post_tasks(device_id, [{"name": "refreshObject", "objectName": BASE}]))
    if "fault" in st:
        raise ManageError("Modem ini tidak menyediakan pengaturan port LAN lewat ACS. Kabelnya harus dicabut di lokasi.")
    if st != {"done"}:
        raise ManageError("Modem belum menjawab ACS, jadi keadaan port LAN-nya tidak bisa dibaca sekarang.")
    ports = parse_ports(acs.device(device_id))
    if not ports:
        raise ManageError("Modem menjawab, tetapi tidak melaporkan satu pun port LAN.")
    return ports


def switch(acs, device_id: str, port, on) -> bool:
    """Nyalakan/matikan satu port. True bila ONT sudah membuktikan nilainya berubah, False bila perintah masih antre."""
    if isinstance(port, bool) or not isinstance(port, int) or not isinstance(on, bool):
        raise ManageError("Port LAN tidak sah.")
    now = next((p for p in parse_ports(acs.device(device_id)) if p["port"] == port), None)
    if not now or not now["writable"]:
        raise ManageError(f"LAN {port} di modem ini tidak bisa diatur lewat ACS.")
    path = f"{BASE}.{port}.Enable"
    st = _states(acs.post_tasks(device_id, [
        {"name": "setParameterValues", "parameterValues": [[path, on, "xsd:boolean"]]},
        {"name": "getParameterValues", "parameterNames": [path]}]))
    if "fault" in st:
        raise ManageError(f"Modem menolak perintah untuk LAN {port}. Baca ulang keadaan portnya.")
    if st != {"done"}:
        return False
    after = next((p for p in parse_ports(acs.device(device_id)) if p["port"] == port), {})
    if after.get("enable") is not on:
        raise ManageError(f"Modem menerima perintah, tetapi LAN {port} tidak berubah. Kabelnya harus dicabut di lokasi.")
    return True
