"""Mesin skor: menggabungkan data GenieACS, switch dan router menjadi daftar ONT tersangka.

Fungsi di sini murni (tanpa I/O) supaya mudah dites dengan data rekaman.
"""
from __future__ import annotations

import time
from collections import defaultdict
from datetime import datetime

from . import chains as ch
from .collectors.cisco import SwitchData
from .collectors.genieacs import Ont
from .collectors.mikrotik import RouterData
from .config import Config
from .util import is_random_mac, mac_add, oui

LEVEL_STRONG, LEVEL_RISK, LEVEL_NORMAL = "kuat", "berisiko", "normal"


# HP yang pindah tempat sempat tercatat di dua ONT. Dua catatan hanya dianggap bersamaan bila waktunya berdekatan.
SAME_TIME_SEC = 15 * 60
RECENT_SEC = 60  # tanda "loop sedang terjadi" harus sebaru ini; yang lebih lama hanya sisa kejadian
# alasan yang menunjukkan ONT ikut dalam loop yang sedang terjadi (bukan sekadar punya AP di port LAN)
_INVOLVED = {"flap_lan", "flap_wifi", "foreign_wifi", "cross_trunk", "multi_ont"}


def _same_time(a: str, b: str) -> bool:
    try:
        ta, tb = (datetime.fromisoformat(x.replace("Z", "+00:00")) for x in (a, b))
        return abs((ta - tb).total_seconds()) <= SAME_TIME_SEC
    except (ValueError, TypeError):
        return True  # waktu tidak dilaporkan


def _links(o: Ont, lan_at: dict, wifi_at: dict, flapping: dict) -> list[dict]:
    """ONT lain yang perangkatnya juga terlihat di port LAN ONT ini.

    lan  = perangkat yang sama ada di port LAN keduanya: keduanya menempel ke kabel/AP/switch yang sama.
    wifi = klien Wi-Fi ONT lain masuk lewat kabel LAN ONT ini: ada kabel yang membawa jaringan lain ke sini."""
    found: dict[tuple[str, str], set[str]] = defaultdict(set)
    for h in o.hosts:
        if not h.iface.lower().startswith("eth"):
            continue
        for kind, index in (("lan", lan_at), ("wifi", wifi_at)):
            for other, seen in index.get(h.mac, {}).items():
                if other != o.id and _same_time(h.seen, seen):
                    found[(other, kind)].add(h.mac)
    return [{"id": i, "kind": k, "macs": sorted(m), "flapping": any(x in flapping for x in m)}
            for (i, k), m in found.items()]


def _suspect_ssids(suspects: list[dict], flap_list: list[dict], culprit: dict | None) -> list[dict]:
    """SSID yang patut diperiksa saat loop, dari yang paling kuat: milik tersangka, milik ONT yang terkait
    dengannya, lalu tempat perangkat yang berpindah-pindah tersambung. Dua yang terakhir hanya petunjuk."""
    out: dict[tuple[str, str], dict] = {}

    def add(ssid: str, o: dict, role: str, why: str) -> None:
        if ssid:
            out.setdefault((o["id"], ssid), {"ssid": ssid, "id": o["id"], "serial": o["serial"], "name": o["name"],
                                             "trunk": o["trunk"], "role": role, "why": why})

    main = [s for s in suspects if s["level"] == LEVEL_STRONG or (culprit and s["id"] == culprit["id"])]
    main.sort(key=lambda s: not (culprit and s["id"] == culprit["id"]))
    for s in main:
        for n in s["wifi"]:
            strong = s["level"] == LEVEL_STRONG
            add(n, s, "tersangka" if strong else "dugaan", "Wi-Fi modem tersangka" if strong else "Wi-Fi modem yang diduga")
    for s in main:
        for k in s["links"]:
            for n in k["wifi"]:
                add(n, k, "terkait", f"perangkatnya terlihat di port LAN {s['name']}")
    for f in flap_list:
        for w in f["wifi"]:
            add(w["ssid"], w, "petunjuk", f"{f['mac']} yang berpindah-pindah tersambung di sini")
    return list(out.values())[:12]


def _culprit(suspects: list[dict], flap_list: list[dict]) -> dict | None:
    """Kesimpulan untuk teknisi: ONT mana yang didatangi dulu, dan ONT mana yang diduga tersambung dengannya."""
    def involved(s: dict) -> int:
        return sum(r["points"] for r in s["reasons"] if r["code"] in _INVOLVED)

    pool = [s for s in suspects if s["level"] == LEVEL_STRONG]
    sure = bool(pool)
    if not pool:
        pool = [s for s in suspects if s["level"] == LEVEL_RISK and involved(s)]
    if not pool:
        return None
    top = max(pool, key=lambda s: (involved(s), s["score"]))
    return {
        "id": top["id"],
        "sure": sure,
        # perangkat penyambung yang tidak terdaftar di ACS: MAC-nya bisa dicocokkan dengan stiker di lokasi
        "devices": [{"mac": f["mac"], "kind": f["kind"]} for f in flap_list if "bukan ONT terdaftar" in f["kind"]],
    }


def _trunk_of(ont: Ont, cfg: Config, switch: SwitchData | None, router: RouterData | None) -> str:
    """Trunk OLT tempat ONT berada: IP TR069 -> MAC (ARP router) -> port (tabel MAC switch)."""
    if not switch:
        return ""
    table = switch.mac_ports.get(cfg.tr069_vlan, {})
    cands = []
    if router and ont.tr069_ip:
        cands.append(router.arp.get(ont.tr069_ip, ""))
    if ont.pon_mac:
        cands += [mac_add(ont.pon_mac, 1), ont.pon_mac, mac_add(ont.pon_mac, 2)]
    for m in cands:
        if m and m in table:
            return table[m]
    return ""


def analyze(
    cfg: Config,
    onts: list[Ont] | None,
    switch: SwitchData | None,
    router: RouterData | None,
    now: float | None = None,
    nodes: list[dict] | None = None,
    causes: dict[str, int] | None = None,
) -> dict:
    onts = onts or []
    now = now or time.time()
    trunks = set(cfg.olt_trunks)

    # ---------------------------------------------------------- MAC flapping
    events: dict[str, int] = defaultdict(int)
    ports: dict[str, set[str]] = defaultdict(set)
    flap_events_total = 0
    recent: set[str] = set()
    for ev in switch.flaps if switch else []:
        if ev.age_sec > cfg.flap_window_sec:
            continue
        flap_events_total += 1
        events[ev.mac] += 1
        if ev.age_sec <= RECENT_SEC:
            recent.add(ev.mac)
        ports[ev.mac].update((ev.port_a, ev.port_b))
    router_macs = {v.mac for v in (router.vlans if router else []) if v.mac}
    router_mac_flapping = sorted(m for m in events if m in router_macs)
    flapping = {m: n for m, n in events.items() if n >= cfg.flap_min_events and m not in router_macs}

    # ---------------------------------------------------------- status loop
    blocked = [v.name for v in (router.vlans if router else []) if v.blocked]
    loop_reasons = []
    if blocked:
        loop_reasons.append("Loop-protect router memblokir: " + ", ".join(blocked))
    if recent & router_macs:
        loop_reasons.append("MAC router sendiri kembali lewat trunk OLT (frame berputar)")
    if len(recent) >= cfg.loop_min_moving_macs:
        loop_reasons.append(f"{len(recent)} perangkat berpindah antar-port di switch dalam satu menit terakhir")
    for port, pps in sorted((switch.bcast_pps if switch else {}).items()):
        if pps >= cfg.storm_pps:
            loop_reasons.append(f"Badai broadcast dari {port}: {pps:.0f} paket per detik")
    loop_active = bool(loop_reasons)
    # beberapa MAC bolak-balik tanpa blokir, badai, atau perpindahan massal: layanan jalan, jangan disebut loop
    residual = len(flapping) if not loop_active and len(flapping) >= cfg.loop_min_flapping_macs else 0
    if loop_active and len(flapping) >= cfg.loop_min_flapping_macs:
        loop_reasons.append(f"{len(flapping)} MAC terus berpindah antar-port di switch")

    # ---------------------------------------------------------- per ONT
    hotspot_table = switch.mac_ports.get(cfg.hotspot_vlan, {}) if switch else {}
    seen_on: dict[str, set[str]] = defaultdict(set)
    vendor_by_oui: dict[str, str] = {}
    for o in onts:
        for h in o.hosts:
            seen_on[h.mac].add(o.id)
        if o.vendor:
            for m in (o.pon_mac, router.arp.get(o.tr069_ip, "") if router else ""):
                if m:
                    vendor_by_oui.setdefault(oui(m), o.vendor)

    parents = ch.parent_serials(nodes or [])
    trunk_by_id = {o.id: _trunk_of(o, cfg, switch, router) for o in onts}
    lan_at: dict[str, dict[str, str]] = defaultdict(dict)  # mac -> {ont: waktu terlihat di port LAN}
    wifi_at: dict[str, dict[str, str]] = defaultdict(dict)  # mac -> {ont: waktu tersambung ke Wi-Fi}
    for o in onts:
        for h in o.hosts:
            if h.iface.lower().startswith("eth"):
                lan_at[h.mac][o.id] = h.seen
        for m, seen in o.wifi_macs.items():
            wifi_at[m][o.id] = seen
    port_names = switch.port_names if switch else {}
    ppp_notes = router.ppp_notes if router else {}

    def identity(o: Ont) -> dict:
        """Siapa dan di mana ONT ini, dari semua sumber yang ada."""
        t = trunk_by_id[o.id]
        note = ppp_notes.get(o.pppoe, "") if o.pppoe else ""
        return {"id": o.id, "serial": o.serial, "name": note or o.place or o.label, "note": note,
                "wifi": o.wifi_names[:3], "pppoe": o.pppoe, "trunk": t, "trunk_name": port_names.get(t, "")}

    onts_by_id = {o.id: o for o in onts}
    suspects = []
    for o in onts:
        trunk = trunk_by_id[o.id]
        reasons, score, flagged = [], 0, {}

        def flag(mac: str, f: str) -> None:
            flagged.setdefault(mac, set()).add(f)

        eth_hot = [h for h in o.hosts if cfg.is_hotspot_ip(h.ip) and h.iface.lower().startswith("eth")]
        flap_eth = [h for h in o.hosts if h.mac in flapping and h.iface.lower().startswith("eth")]
        flap_wifi = [h for h in o.hosts if h.mac in flapping and not h.iface.lower().startswith("eth")]

        if flap_eth:
            pts = min(60, 40 + 10 * (len(flap_eth) - 1))
            score += pts
            reasons.append(
                {
                    "code": "flap_lan",
                    "points": pts,
                    "text": f"{len(flap_eth)} perangkat di port LAN ONT ini sedang berpindah-pindah port di switch",
                }
            )
            for h in flap_eth:
                flag(h.mac, "flap")
        if flap_wifi:
            score += 15
            reasons.append(
                {
                    "code": "flap_wifi",
                    "points": 15,
                    "text": f"{len(flap_wifi)} klien Wi-Fi ONT ini ikut berpindah-pindah (kemungkinan ujung lain dari sambungan)",
                }
            )
            for h in flap_wifi:
                flag(h.mac, "flap")
        # modem induk memang memberi hotspot lewat port LAN-nya; itu bukan tanda bahaya
        if eth_hot and o.serial.upper() not in parents:
            score += 30
            reasons.append(
                {
                    "code": "hotspot_lan",
                    "points": 30,
                    "text": f"{len(eth_hot)} klien hotspot terlihat lewat port LAN (ada AP/repeater/switch tercolok dan ter-bridge ke hotspot)",
                }
            )
            for h in eth_hot:
                flag(h.mac, "hotspot_lan")
        cross = [
            h
            for h in o.hosts
            if trunk
            # hanya host di port LAN atau yang sedang flapping; klien Wi-Fi yang roaming wajar muncul di trunk lain
            and (h.mac in flapping or (cfg.is_hotspot_ip(h.ip) and h.iface.lower().startswith("eth")))
            and hotspot_table.get(h.mac) in trunks
            and hotspot_table.get(h.mac) != trunk
        ]
        if cross:
            score += 20
            reasons.append(
                {
                    "code": "cross_trunk",
                    "points": 20,
                    "text": f"{len(cross)} host ONT ini tercatat di switch pada trunk OLT lain ({', '.join(sorted({hotspot_table[h.mac] for h in cross}))})",
                }
            )
            for h in cross:
                flag(h.mac, "cross")
        multi = [h for h in o.hosts if h.iface.lower().startswith("eth") and len(seen_on[h.mac]) > 1]
        if multi:
            score += 15
            reasons.append(
                {
                    "code": "multi_ont",
                    "points": 15,
                    "text": f"{len(multi)} perangkat di port LAN juga muncul di ONT lain",
                }
            )
            for h in multi:
                flag(h.mac, "multi")
        links = _links(o, lan_at, wifi_at, flapping)
        foreign = {m for k in links if k["kind"] == "wifi" for m in k["macs"]}
        if foreign:
            score += 20
            reasons.append(
                {
                    "code": "foreign_wifi",
                    "points": 20,
                    "text": f"{len(foreign)} klien Wi-Fi milik ONT lain masuk lewat kabel LAN ONT ini",
                }
            )
            for m in foreign:
                flag(m, "foreign")
        if score and o.uptime_hours is not None and o.uptime_hours < cfg.recent_reboot_hours:
            score += 10
            reasons.append(
                {
                    "code": "reboot",
                    "points": 10,
                    "text": f"ONT baru menyala {o.uptime_hours:.1f} jam yang lalu",
                }
            )
        if not score:
            continue
        score = min(100, score)
        # "kuat" hanya bila loop sedang terjadi dan ada bukti lewat ONT ini (perangkat di port LAN-nya flapping).
        # Klien ONT lain di port LAN bukan bukti: modem turunan yang sah juga begitu. Tanpa bukti paling tinggi "berisiko", berapa pun skornya.
        has_proof = loop_active and any(r["code"] == "flap_lan" for r in reasons)
        if score >= cfg.score_strong and has_proof:
            level = LEVEL_STRONG
        elif score >= cfg.score_risk:
            level = LEVEL_RISK
        else:
            level = LEVEL_NORMAL
        suspects.append(
            {
                **identity(o),
                "model": o.model,
                "vendor": o.vendor,
                "label": o.label,
                "tags": o.tags,
                "tr069_ip": o.tr069_ip,
                "rx_power": o.rx_power,
                "links": sorted(
                    ({**identity(onts_by_id[k["id"]]), **k} for k in links),
                    key=lambda k: (k["kind"] != "lan", not k["flapping"], -len(k["macs"]), k["trunk"] == trunk, k["serial"]),
                )[:6],
                "uptime_hours": o.uptime_hours,
                "last_inform": o.last_inform,
                "score": score,
                "level": level,
                "reasons": reasons,
                "hosts": [
                    {
                        "mac": h.mac,
                        "ip": h.ip,
                        "name": h.name,
                        "iface": h.iface,
                        "port": hotspot_table.get(h.mac, ""),
                        "flags": sorted(flagged.get(h.mac, ())),
                    }
                    for h in o.hosts
                ],
            }
        )
    suspects.sort(key=lambda s: (-s["score"], s["serial"]))

    # ---------------------------------------------------------- daftar MAC flapping
    by_id = {o.id: o for o in onts}
    def describe(m: str, n: int) -> dict:
        owners = sorted(by_id[i].serial for i in seen_on.get(m, ()) if i in by_id)
        if m in router_macs:
            kind = "MAC router sendiri"
        elif owners:
            kind = "host ONT"
        elif oui(m) in vendor_by_oui:
            kind = f"perangkat {vendor_by_oui[oui(m)]} (bukan ONT terdaftar)"
        elif is_random_mac(m):
            kind = "MAC acak (HP/laptop)"
        else:
            kind = "tidak dikenal"
        wifi = [{**identity(onts_by_id[i]), "ssid": onts_by_id[i].client_ssid.get(m, "")} for i in sorted(wifi_at.get(m, ()))]
        lan = [identity(onts_by_id[i]) for i in sorted(lan_at.get(m, ()))]
        return {"mac": m, "events": n, "ports": sorted(ports[m]), "kind": kind, "onts": owners, "wifi": wifi, "lan": lan}

    flap_list = [describe(m, n) for m, n in sorted(flapping.items(), key=lambda kv: -kv[1])]
    # semua MAC yang pindah port di jendela ini (termasuk sekali pindah); jumlah events-nya = flap_events
    moved = [
        {**describe(m, n), "flapping": m in flapping}
        for m, n in sorted(events.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    items = ch.evaluate(nodes or [], {o.serial.upper(): trunk_by_id[o.id] for o in onts}, hotspot_table, trunks,
                        events, set(flapping), causes or {},
                        {o.serial.upper(): o.id for o in onts})
    culprit = _culprit(suspects, flap_list) if loop_active else None
    strong = sum(1 for s in suspects if s["level"] == LEVEL_STRONG)
    risk = sum(1 for s in suspects if s["level"] == LEVEL_RISK)
    return {
        "ts": int(now),
        "loop": {
            "active": loop_active,
            "residual": residual,
            "reasons": loop_reasons,
            "blocked_vlans": blocked,
            "router_mac_flapping": bool(router_mac_flapping),
        },
        "counts": {
            "strong": strong,
            "risk": risk,
            "flapping_macs": len(flapping),
            "flap_events": flap_events_total,
            "hotspot_active": router.hotspot_active if router else None,
            "total_onts": len(onts),
            "lan_reporting": sum(1 for o in onts if any(h.iface.lower().startswith("eth") for h in o.hosts)),
            "no_host_data": sum(1 for o in onts if not o.has_host_data),
        },
        "suspects": suspects,
        "culprit": culprit,
        "chains": ch.suspicious(items, loop_active),
        "chain_items": items,
        "suspect_ssids": _suspect_ssids(suspects, flap_list, culprit) if loop_active else [],
        "flapping": flap_list,
        "moved": moved,
        "vlans": [
            {"name": v.name, "vlan_id": v.vlan_id, "lp_status": v.lp_status, "running": v.running, "blocked": v.blocked}
            for v in (router.vlans if router else [])
            if v.loop_protect == "on" or v.blocked
        ],
        "loop_logs": [
            {"time": l.time, "iface": l.iface, "src_mac": l.src_mac} for l in (router.loop_logs if router else [])[-10:]
        ],
    }
