"""Penjadwal: mengambil data berkala, menjalankan deteksi, mencatat kejadian, mengirim notifikasi."""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from . import notifier as N
from .collectors import cisco, genieacs, mikrotik
from .config import Config
from . import chains
from .detector import analyze
from .store import Store

log = logging.getLogger("monitor")
# Router membuka blokir VLAN sebentar lalu memblokir lagi bila loop masih ada, jadi kejadian baru ditutup
# setelah sekian detik tanpa tanda loop. Dashboard sudah berhenti menyebut "loop" sejak tanda itu hilang.
CLEAR_SEC = 120
FLAP_LONG_SEC = 900  # MAC yang bolak-balik selama ini tanpa mereda perlu ditelusuri, walau hanya satu
# Loop-protect menahan VLAN sampai 5 menit walau kabelnya sudah dicabut, jadi hasil mematikan port LAN baru bisa
# dinilai setelah router sempat membukanya lagi.
CUT_WAIT_SEC = 420


class Source:
    """Satu sumber data beserta status kesehatannya (ditampilkan di dashboard)."""

    def __init__(self, name: str, label: str, enabled: bool, fetch: Callable[[], object]):
        self.name, self.label, self.enabled, self._fetch = name, label, enabled, fetch
        self.data = None
        self.ok: bool | None = None
        self.error = ""
        self.last_ok = 0.0
        self.last_try = 0.0

    def refresh(self) -> None:
        if not self.enabled:
            return
        self.last_try = time.time()
        try:
            self.data = self._fetch()
            self.ok, self.error, self.last_ok = True, "", self.last_try
        except Exception as e:
            self.ok = False
            self.error = f"{type(e).__name__}: {e}"[:200]
            log.warning("sumber %s gagal: %s", self.name, self.error)

    def status(self) -> dict:
        return {"name": self.name, "label": self.label, "enabled": self.enabled, "ok": self.ok,
                "error": self.error, "last_ok": int(self.last_ok) or None}


class Monitor:
    def __init__(self, cfg: Config, store: Store, notifier: N.Notifier | None = None, replay: bool = False):
        self.cfg, self.store, self.replay = cfg, store, replay
        self.replay_dir = ""  # folder fixture; dipakai tab kelola perangkat di mode replay
        self.notifier = notifier or N.Notifier(cfg)
        self.acs = Source("genieacs", "GenieACS", bool(cfg.genieacs_url), lambda: genieacs.fetch(cfg))
        self.switch = Source("cisco", "Switch Cisco", bool(cfg.cisco_host), lambda: cisco.fetch(cfg))
        self.router = Source("mikrotik", "Router MikroTik", bool(cfg.mikrotik_host), lambda: mikrotik.fetch(cfg))
        self.state: dict = {}
        self._lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._force_acs = False
        self._incident: int | None = store.open_incident_id()
        self._incident_start = 0.0
        self._last_active = 0.0
        if self._incident is not None:
            self._incident_start, self._last_active = store.last_active(self._incident)
        self._known_strong: set[str] = set()
        self._last_prune = 0.0

    # ------------------------------------------------------------ satu putaran
    def tick(self, force_acs: bool = False) -> dict:
        with self._run_lock:
            now = time.time()
            if not self.replay:
                old = self.switch.data
                self.switch.refresh()
                if self.switch.ok and self.switch.data is not old:
                    cisco.set_bcast_rate(self.switch.data, old)
                self.router.refresh()
                every = self.cfg.acs_interval_sec
                if self._incident is not None:
                    every = min(every, self.cfg.acs_interval_loop_sec)
                acs_due = force_acs or self.acs.data is None or now - self.acs.last_try >= every
                if acs_due:
                    self.acs.refresh()
            nodes, causes = self.store.chains(), self.store.cause_counts()
            a = analyze(self.cfg, self.acs.data, self.switch.data, self.router.data, now, nodes, causes)
            # saat loop baru muncul, data host ACS mungkin sudah basi: ambil ulang sekali
            if a["loop"]["active"] and self._incident is None and not self.replay and now - self.acs.last_try > 60:
                self.acs.refresh()
                a = analyze(self.cfg, self.acs.data, self.switch.data, self.router.data, now, nodes, causes)
            a["incident_suspects"] = []
            self._track(a, now)
            # tanpa switch maupun router, ada-tidaknya loop tidak bisa dipastikan: jangan dilaporkan "normal"
            a["loop"]["known"] = self.replay or any(s.enabled and s.ok for s in (self.switch, self.router))
            a["loop"]["clearing"] = self._incident is not None and not a["loop"]["active"]
            a["loop"]["last_active"] = int(self._last_active) or None
            a["sources"] = [s.status() for s in (self.acs, self.switch, self.router)]
            a["replay"] = self.replay
            a["telegram"] = self.notifier.enabled
            a["incident_start"] = int(self._incident_start) or None
            self._flap_age(a)
            self.store.add_sample(a)
            if now - self._last_prune > 3600:
                self.store.prune(self.cfg.retention_days)
                self._last_prune = now
            with self._lock:
                self.state = a
            return a

    def _flap_age(self, a: dict) -> None:
        """Satu perangkat saja bukan loop, tetapi bila tidak mereda bisa jadi ada jalur ganda kecil: tandai."""
        since = self.store.flap_since([f["mac"] for f in a["flapping"]][:200], a["ts"])
        for f in a["flapping"]:
            f["since"] = since.get(f["mac"], a["ts"])
            f["lingering"] = a["ts"] - f["since"] >= FLAP_LONG_SEC

    def _track(self, a: dict, now: float) -> None:
        active = a["loop"]["active"]
        strong = {s["id"]: s for s in a["suspects"] if s["level"] == "kuat"}
        if active:
            self._last_active = now
            if self._incident is not None:
                self._judge_cuts(False)
            if self._incident is None:
                self._incident = self.store.open_incident(a)
                self._incident_start = now
                a["incident_suspects"] = self.store.update_incident(self._incident, a)
                self.notifier.send(N.msg_loop_start(a), key="loop_start")
                self._known_strong = set(strong)
            else:
                if not self._incident_start:
                    self._incident_start = now
                a["incident_suspects"] = self.store.update_incident(self._incident, a)
                for i, s in strong.items():
                    if i not in self._known_strong:
                        self.notifier.send(N.msg_new_suspect(s), key="suspect:" + i)
                self._known_strong |= set(strong)
        elif self._incident is not None:
            # sumber yang gagal dibaca bukan bukti bahwa loop sudah berhenti
            fresh = self.replay or all(s.ok for s in (self.switch, self.router) if s.enabled)
            if fresh and now - self._last_active >= CLEAR_SEC:
                self._judge_cuts(True)
                self.store.close_incident(self._incident, int(self._last_active))
                mins = (self._last_active - self._incident_start) / 60
                self.notifier.send(N.msg_loop_end(mins))
                self._incident, self._incident_start, self._known_strong = None, 0.0, set()

    def reconfigure(self) -> None:
        """Dipanggil setelah pengaturan diubah: aktifkan/nonaktifkan sumber lalu periksa ulang segera."""
        if self.replay:
            return
        for src, on in (
            (self.acs, bool(self.cfg.genieacs_url)),
            (self.switch, bool(self.cfg.cisco_host)),
            (self.router, bool(self.cfg.mikrotik_host)),
        ):
            src.enabled = on
            src.ok, src.error = None, ""
            if not on:
                src.data = None
        self.request_refresh()

    # ------------------------------------------------------------ thread
    def start(self) -> None:
        threading.Thread(target=self._loop, name="monitor", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    @property
    def incident_id(self) -> int | None:
        return self._incident

    def _judge_cuts(self, closing: bool) -> None:
        """Nilai port LAN yang dimatikan selama kejadian ini: loop berhenti sesudahnya, atau tetap ada."""
        todo = [c for c in self.store.cuts(self._incident) if c["done"] and not c["verdict"]]
        stopped = []
        for c in todo:
            # port yang sudah dinyalakan lagi sebelum loop berhenti tidak bisa disebut penyebabnya
            in_time = c["on_ts"] is None or c["on_ts"] >= self._last_active
            if closing and in_time and self._last_active <= c["ts"] + CUT_WAIT_SEC:
                stopped.append(c)
            elif self._last_active > c["ts"] + CUT_WAIT_SEC or (closing and not in_time):
                self.store.judge_cut(c["id"], "tetap")
        for c in stopped:
            self.store.judge_cut(c["id"], "berhenti" if len(stopped) == 1 else "bersamaan")
        if len(stopped) == 1 and not self.store.incident(self._incident)["cause"]:
            c, nodes = stopped[0], self.store.chains()
            by_id = {n["id"]: n for n in nodes}
            root = next((n["id"] for n in nodes if n["serial"] and n["serial"] == c["serial"].upper()), "")
            kids = [n["id"] for n in nodes if root and n["parent"] == root and chains.port_number(n["port"]) == c["port"]]
            nid = kids[0] if len(kids) == 1 else root
            self.store.set_cause(self._incident, nid, chains.label(nid, by_id) if nid else f"{c['name']} LAN {c['port']}",
                                 f"Loop berhenti setelah LAN {c['port']} di {c['name']} dimatikan lewat aplikasi.")

    def recheck(self) -> None:
        """Periksa ulang segera tanpa membaca ulang ACS (dipakai setelah rantai modem diubah)."""
        self._wake.set()

    def request_refresh(self) -> None:
        self._force_acs = True
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            force, self._force_acs = self._force_acs, False
            try:
                self.tick(force_acs=force)
            except Exception:
                log.exception("putaran pemantauan gagal")
            every = self.cfg.fast_interval_sec
            if self._incident is not None:
                every = min(every, self.cfg.fast_interval_loop_sec)
            self._wake.wait(every)
            self._wake.clear()

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self.state)
