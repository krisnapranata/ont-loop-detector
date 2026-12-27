"""Baca daftar ONT beserta tabel host-nya dari GenieACS (NBI, hanya GET)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import httpx

from ..config import Config
from ..util import norm_mac, parse_uptime_hours

PROJECTION = ",".join(
    [
        "_id",
        "_lastInform",
        "_tags",
        "_deviceId",
        "VirtualParameters.IPTR069",
        "VirtualParameters.PonMac",
        "VirtualParameters.pppoeUsername",
        "VirtualParameters.getdeviceuptime",
        "VirtualParameters.RXPower",
        "InternetGatewayDevice.LANDevice.1.Hosts.Host",
        # nama Wi-Fi (biasanya memuat nama tempat/pelanggan) dan klien yang tersambung ke Wi-Fi ONT itu
        *(f"InternetGatewayDevice.LANDevice.1.WLANConfiguration.{i}.{k}"
          for i in range(1, 9) for k in ("SSID", "AssociatedDevice")),
    ]
)
# SSID bawaan pabrik: tidak berguna sebagai petunjuk lokasi
_DEFAULT_SSID = re.compile(r"^(fh_|ssid-?\d*$)", re.I)
_BAND = re.compile(r"[\s_-]*5\s*g(hz)?$", re.I)


@dataclass
class Host:
    mac: str
    ip: str = ""
    name: str = ""
    iface: str = ""  # "Ethernet" | "802.11" | ""
    seen: str = ""  # timestamp ACS terakhir membaca entri ini


@dataclass
class Ont:
    id: str
    serial: str = ""
    model: str = ""
    vendor: str = ""
    tr069_ip: str = ""
    pon_mac: str = ""
    pppoe: str = ""
    tags: list[str] = field(default_factory=list)
    uptime_hours: float | None = None
    rx_power: str = ""
    last_inform: str = ""
    hosts: list[Host] = field(default_factory=list)
    has_host_data: bool = False
    wifi_names: list[str] = field(default_factory=list)  # SSID selain bawaan pabrik
    wifi_macs: dict[str, str] = field(default_factory=dict)  # klien Wi-Fi ONT ini: mac -> timestamp ACS
    client_ssid: dict[str, str] = field(default_factory=dict)  # klien Wi-Fi: mac -> SSID tempatnya tersambung

    @property
    def place(self) -> str:
        """Petunjuk lokasi dari nama Wi-Fi: 'WIFI CONTOH@KIOS 12' -> 'KIOS 12'."""
        for n in self.wifi_names:
            tail = n.split("@", 1)[1].strip() if "@" in n else ""
            if tail:
                return tail
        return self.wifi_names[0] if self.wifi_names else ""

    @property
    def label(self) -> str:
        return self.pppoe or (", ".join(self.tags) if self.tags else "") or self.place or self.serial


def _val(obj: dict, key: str):
    x = obj.get(key) if isinstance(obj, dict) else None
    if isinstance(x, dict):
        return x.get("_value")
    return None


def _real(v) -> str:
    """Sebagian ONT melaporkan teks "NULL" untuk nilai kosong."""
    s = str(v or "").strip()
    return "" if s.upper() == "NULL" else s


def _parse_wifi(ont: Ont, wlans: dict) -> None:
    bases = set()
    for idx, w in sorted((wlans or {}).items()):
        if idx.startswith("_") or not isinstance(w, dict):
            continue
        ssid = _real(_val(w, "SSID"))
        base = _BAND.sub("", ssid).lower()
        if ssid and not _DEFAULT_SSID.match(ssid) and base not in bases:
            bases.add(base)
            ont.wifi_names.append(ssid)
        for i, c in (w.get("AssociatedDevice") or {}).items():
            if i.startswith("_") or not isinstance(c, dict):
                continue
            mac = norm_mac(_val(c, "AssociatedDeviceMACAddress"))
            if mac:
                ont.wifi_macs[mac] = (c.get("AssociatedDeviceMACAddress") or {}).get("_timestamp") or ""
                ont.client_ssid[mac] = ssid


def parse_devices(devices: list[dict]) -> list[Ont]:
    out: list[Ont] = []
    for d in devices:
        did = d.get("_id", "")
        parts = did.split("-", 2)
        ident = d.get("_deviceId") or {}
        vp = d.get("VirtualParameters") or {}
        ont = Ont(
            id=did,
            serial=ident.get("_SerialNumber") or (parts[2] if len(parts) == 3 else did),
            model=ident.get("_ProductClass") or (parts[1] if len(parts) == 3 else ""),
            vendor=ident.get("_Manufacturer") or "",
            tr069_ip=str(_val(vp, "IPTR069") or ""),
            pon_mac=norm_mac(_val(vp, "PonMac")),
            pppoe=_real(_val(vp, "pppoeUsername")),
            tags=list(d.get("_tags") or []),
            uptime_hours=parse_uptime_hours(_val(vp, "getdeviceuptime")),
            rx_power=str(_val(vp, "RXPower") or ""),
            last_inform=d.get("_lastInform") or "",
        )
        lan = (d.get("InternetGatewayDevice") or {}).get("LANDevice", {}).get("1", {})
        _parse_wifi(ont, lan.get("WLANConfiguration") or {})
        hosts = lan.get("Hosts", {}).get("Host", {})
        for idx, h in (hosts or {}).items():
            if idx.startswith("_") or not isinstance(h, dict):
                continue
            mac = norm_mac(_val(h, "MACAddress"))
            if not mac:
                continue
            ont.hosts.append(
                Host(
                    mac=mac,
                    ip=str(_val(h, "IPAddress") or ""),
                    name=str(_val(h, "HostName") or ""),
                    iface=str(_val(h, "InterfaceType") or ""),
                    seen=(h.get("MACAddress") or {}).get("_timestamp") or "",
                )
            )
        ont.has_host_data = bool(ont.hosts)
        out.append(ont)
    return out


def fetch(cfg: Config, timeout: float = 90.0) -> list[Ont]:
    auth = (cfg.genieacs_user, cfg.genieacs_password) if cfg.genieacs_user else None
    url = cfg.genieacs_url.rstrip("/") + "/devices/"
    with httpx.Client(timeout=timeout, auth=auth) as c:
        r = c.get(url, params={"projection": PROJECTION})
        r.raise_for_status()
        return parse_devices(r.json())
