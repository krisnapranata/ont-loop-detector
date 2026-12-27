"""Notifikasi Telegram dengan jeda anti-spam."""
from __future__ import annotations

import logging
import time

import httpx

from .config import Config

log = logging.getLogger("notifier")


class Notifier:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._last: dict[str, float] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.telegram_bot_token and self.cfg.telegram_chat_id)

    def send(self, text: str, key: str | None = None) -> bool:
        """Kirim pesan. Bila `key` diberikan, pesan dengan key yang sama tidak diulang selama masa jeda."""
        if not self.enabled:
            return False
        now = time.time()
        if key and now - self._last.get(key, 0) < self.cfg.telegram_cooldown_min * 60:
            return False
        try:
            r = httpx.post(
                f"https://api.telegram.org/bot{self.cfg.telegram_bot_token}/sendMessage",
                json={"chat_id": self.cfg.telegram_chat_id, "text": text, "disable_web_page_preview": True},
                timeout=15,
            )
            r.raise_for_status()
        except Exception as e:  # jangan sampai kegagalan Telegram menghentikan pemantauan
            log.warning("gagal kirim Telegram: %s", type(e).__name__)
            return False
        if key:
            self._last[key] = now
        return True


def fmt_suspect(s: dict) -> str:
    olt = " / ".join(x for x in (s["trunk_name"], s["trunk"]) if x) or "-"
    lines = [
        f"📍 {s['name']}",
        f"  modem: {s['serial']} ({s['model']}), skor {s['score']}",
        f"  Wi-Fi: {', '.join(s['wifi']) or '-'} | PPPoE: {s['pppoe'] or '-'}",
        f"  OLT: {olt} | TR069: {s['tr069_ip'] or '-'}",
        *(f"  - {r['text']}" for r in s["reasons"]),
    ]
    lines += [f"  ↔ {fmt_link(k)}" for k in s["links"][:3]]
    return "\n".join(lines)


def fmt_link(k: dict) -> str:
    n = len(k["macs"])
    how = (f"{n} perangkat ada di port LAN keduanya" if k["kind"] == "lan"
           else f"{n} klien Wi-Fi-nya masuk lewat kabel LAN modem ini")
    return f"{k['name']} ({k['serial']}, {k['trunk'] or 'trunk ?'}): {how}"


CHAIN_WHY = {"two_paths": "terlihat bolak-balik di dua OLT", "other_trunk": "muncul di OLT yang bukan jalurnya",
             "": "pernah jadi penyebab"}


def fmt_chain(x: dict) -> str:
    cut = f" Cabut kabel {x['cable']}." if x["cable"] else ""
    return f"{' › '.join(x['path'])}: {CHAIN_WHY[x['issue']]}.{cut}"


def msg_loop_start(a: dict) -> str:
    lines = ["🔴 LOOP TERDETEKSI", *("- " + r for r in a["loop"]["reasons"]), ""]
    if a.get("chains"):
        lines += ["Rantai modem yang perlu dicek dulu:", *(f"🔗 {fmt_chain(x)}" for x in a["chains"][:4]), ""]
    strong = [s for s in a["suspects"] if s["level"] == "kuat"]
    if strong:
        lines += ["ONT tersangka kuat:", *(fmt_suspect(s) for s in strong[:3])]
    else:
        lines.append("Belum ada ONT tersangka kuat; lihat dashboard untuk ONT berisiko.")
    if a.get("suspect_ssids"):
        lines += ["", "SSID yang mencurigakan:", *(f"📶 {w['ssid']} ({w['role']}, {w['serial']})" for w in a["suspect_ssids"][:6])]
    return "\n".join(lines)


def msg_new_suspect(s: dict) -> str:
    return "🟠 Tersangka kuat baru\n" + fmt_suspect(s)


def msg_loop_end(minutes: float) -> str:
    return f"🟢 Loop sudah hilang (berlangsung ±{minutes:.0f} menit)."
