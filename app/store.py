"""Penyimpanan SQLite: deret waktu untuk chart, riwayat kejadian loop, riwayat skor ONT."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

MAX_MOVES = 200  # batas baris per pemeriksaan supaya badai loop tidak membengkakkan database
MAX_SUSPECTS = 8  # tersangka yang disimpan per kejadian

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
  ts INTEGER PRIMARY KEY, loop_active INTEGER, flap_macs INTEGER, flap_events INTEGER,
  hotspot_active INTEGER, strong INTEGER, risk INTEGER, blocked INTEGER);
CREATE TABLE IF NOT EXISTS incidents (
  id INTEGER PRIMARY KEY AUTOINCREMENT, start_ts INTEGER, end_ts INTEGER,
  blocked_vlans TEXT, suspects TEXT);
CREATE TABLE IF NOT EXISTS scores (ts INTEGER, device_id TEXT, score INTEGER, level TEXT);
CREATE INDEX IF NOT EXISTS scores_dev ON scores(device_id, ts);
CREATE TABLE IF NOT EXISTS moves (
  ts INTEGER, mac TEXT, events INTEGER, ports TEXT, kind TEXT, onts TEXT, flapping INTEGER);
CREATE INDEX IF NOT EXISTS moves_ts ON moves(ts);
CREATE TABLE IF NOT EXISTS chains (
  id TEXT PRIMARY KEY, parent TEXT, name TEXT, serial TEXT, mac TEXT, port TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS cuts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT, serial TEXT, name TEXT, port INTEGER,
  ts INTEGER, done INTEGER, on_ts INTEGER, incident_id INTEGER, verdict TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS causes (incident_id INTEGER PRIMARY KEY, node_id TEXT, label TEXT, note TEXT, ts INTEGER);
"""


class Store:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    # ------------------------------------------------------------ tulis
    def add_sample(self, a: dict, ts: int | None = None) -> None:
        c = a["counts"]
        ts = ts or a["ts"]
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?)",
                (ts, int(a["loop"]["active"]), c["flapping_macs"], c["flap_events"], c["hotspot_active"],
                 c["strong"], c["risk"], len(a["loop"]["blocked_vlans"])),
            )
            self._db.executemany(
                "INSERT INTO scores VALUES (?,?,?,?)",
                [(ts, s["id"], s["score"], s["level"]) for s in a["suspects"] if s["level"] != "normal"],
            )
            self._db.execute("DELETE FROM moves WHERE ts=?", (ts,))
            self._db.executemany(
                "INSERT INTO moves VALUES (?,?,?,?,?,?,?)",
                [(ts, m["mac"], m["events"], json.dumps(m["ports"]), m["kind"], json.dumps(m["onts"]), int(m["flapping"]))
                 for m in a.get("moved", [])[:MAX_MOVES]],
            )

    def open_incident(self, a: dict, ts: int | None = None) -> int:
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT INTO incidents (start_ts, blocked_vlans, suspects) VALUES (?,?,?)",
                (ts or a["ts"], json.dumps(a["loop"]["blocked_vlans"]), json.dumps(_top(a))),
            )
            return cur.lastrowid

    def update_incident(self, inc_id: int, a: dict) -> list[dict]:
        """Gabungkan tersangka sepanjang kejadian: tiap ONT disimpan pada skor tertingginya, karena buktinya
        sering hanya terlihat sebentar (router memblokir VLAN, tabel host ONT berubah)."""
        top = _top(a)
        with self._lock, self._db:
            row = self._db.execute("SELECT blocked_vlans, suspects FROM incidents WHERE id=?", (inc_id,)).fetchone()
            if not row:
                return []
            vl = sorted(set(json.loads(row["blocked_vlans"] or "[]")) | set(a["loop"]["blocked_vlans"]))
            old = json.loads(row["suspects"] or "[]")
            best = {s["id"]: s for s in old}
            for s in top:
                if s["id"] not in best or _rank(s) >= _rank(best[s["id"]]):
                    best[s["id"]] = s
            best = sorted(best.values(), key=_rank, reverse=True)[:MAX_SUSPECTS]
            self._db.execute(
                "UPDATE incidents SET blocked_vlans=?, suspects=? WHERE id=?", (json.dumps(vl), json.dumps(best), inc_id)
            )
        return best

    def close_incident(self, inc_id: int, ts: int) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE incidents SET end_ts=? WHERE id=?", (ts, inc_id))

    # ------------------------------------------------------------ rantai modem dan penyebab dari lapangan
    def chains(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute("SELECT * FROM chains ORDER BY name COLLATE NOCASE, id")]

    def save_chain(self, n: dict) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO chains VALUES (:id,:parent,:name,:serial,:mac,:port,:note)", n)

    def delete_chain(self, nid: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM chains WHERE id=?", (nid,))

    def set_cause(self, inc_id: int, node_id: str, label: str, note: str) -> None:
        """Label disimpan apa adanya supaya riwayat tetap terbaca walau modemnya dihapus dari rantai."""
        with self._lock, self._db:
            self._db.execute("DELETE FROM causes WHERE incident_id=?", (inc_id,))
            if label or note:
                self._db.execute("INSERT INTO causes VALUES (?,?,?,?,?)", (inc_id, node_id, label, note, int(time.time())))

    # ------------------------------------------------------------ port LAN yang dimatikan dari aplikasi
    def add_cut(self, device_id: str, serial: str, name: str, port: int, done: bool, incident_id: int | None) -> None:
        self.close_cut(device_id, port)
        with self._lock, self._db:
            self._db.execute("INSERT INTO cuts(device_id, serial, name, port, ts, done, incident_id) VALUES (?,?,?,?,?,?,?)",
                             (device_id, serial, name, port, int(time.time()), int(done), incident_id))

    def close_cut(self, device_id: str, port: int) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE cuts SET on_ts=? WHERE device_id=? AND port=? AND on_ts IS NULL",
                             (int(time.time()), device_id, port))

    def cuts(self, incident_id: int | None, still_off: bool = False) -> list[dict]:
        """Port yang dimatikan selama kejadian itu; still_off: juga semua yang belum dinyalakan lagi."""
        with self._lock:
            return [dict(r) for r in self._db.execute(
                "SELECT * FROM cuts WHERE incident_id=? OR (? AND on_ts IS NULL) ORDER BY id", (incident_id, int(still_off)))]

    def judge_cut(self, cut_id: int, verdict: str) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE cuts SET verdict=? WHERE id=?", (verdict, cut_id))

    def cause_counts(self) -> dict[str, int]:
        with self._lock:
            return dict(self._db.execute("SELECT node_id, COUNT(*) FROM causes WHERE node_id<>'' GROUP BY node_id").fetchall())

    def prune(self, days: int) -> None:
        cut = int(time.time()) - days * 86400
        with self._lock, self._db:
            self._db.execute("DELETE FROM samples WHERE ts<?", (cut,))
            self._db.execute("DELETE FROM scores WHERE ts<?", (cut,))
            self._db.execute("DELETE FROM moves WHERE ts<?", (cut,))

    # ------------------------------------------------------------ baca
    def open_incident_id(self) -> int | None:
        with self._lock:
            r = self._db.execute("SELECT id FROM incidents WHERE end_ts IS NULL ORDER BY id DESC LIMIT 1").fetchone()
        return r["id"] if r else None

    def last_active(self, inc_id: int) -> tuple[int, int]:
        """(mulai, terakhir terbukti loop) untuk kejadian yang masih terbuka saat aplikasi dinyalakan ulang."""
        with self._lock:
            start = self._db.execute("SELECT start_ts FROM incidents WHERE id=?", (inc_id,)).fetchone()[0]
            q = "SELECT MAX(ts) FROM samples WHERE ts>=? AND "
            last = (self._db.execute(q + "blocked>0", (start,)).fetchone()[0]
                    or self._db.execute(q + "loop_active>0", (start,)).fetchone()[0])
        return start, last or start

    def series(self, since: int, max_points: int = 720) -> dict:
        with self._lock:
            rows = self._db.execute("SELECT * FROM samples WHERE ts>=? ORDER BY ts", (since,)).fetchall()
        step = max(1, len(rows) // max_points)
        keys = ["ts", "loop_active", "flap_macs", "flap_events", "hotspot_active", "strong", "risk", "blocked"]
        out = {k: [] for k in keys}
        for i in range(0, len(rows), step):
            chunk = rows[i : i + step]
            out["ts"].append(chunk[-1]["ts"])
            for k in keys[1:]:
                vals = [r[k] for r in chunk if r[k] is not None]
                # ambil nilai terburuk dalam satu kelompok supaya lonjakan singkat tidak hilang
                out[k].append((min(vals) if k == "hotspot_active" else max(vals)) if vals else None)
        return out

    def flap_since(self, macs: list[str], now: int, gap: int = 300, back: int = 86400) -> dict[str, int]:
        """Sejak kapan tiap MAC terus berpindah-pindah. Jeda lebih dari `gap` detik memutus rangkaiannya,
        jadi satu pemeriksaan yang gagal atau aplikasi yang dimulai ulang tidak mengulang hitungan."""
        out = {m: now for m in macs}
        if not macs:
            return out
        with self._lock:
            rows = self._db.execute(
                f"SELECT ts, mac FROM moves WHERE ts>=? AND ts<=? AND flapping=1 AND mac IN ({','.join('?' * len(macs))})"
                " ORDER BY ts DESC", (now - back, now, *macs)).fetchall()
        for r in rows:
            if out[r["mac"]] - r["ts"] <= gap:
                out[r["mac"]] = r["ts"]
        return out

    def moves(self, start: int, end: int) -> dict:
        """MAC yang pindah port pada pemeriksaan di antara start..end (detik), digabung per MAC.

        Jendela flapping saling tumpang tindih antar-pemeriksaan, jadi per MAC yang dilaporkan adalah
        jumlah pindah tertinggi dalam satu pemeriksaan, bukan penjumlahan."""
        with self._lock:
            rows = self._db.execute(
                "SELECT mac, MAX(events) AS events, MAX(flapping) AS flapping, COUNT(*) AS seen, MIN(ts) AS first,"
                " MAX(ts) AS last, group_concat(DISTINCT ports) AS ports, group_concat(DISTINCT onts) AS onts,"
                " MAX(kind) AS kind"
                " FROM moves WHERE ts>=? AND ts<=? GROUP BY mac"
                " ORDER BY MAX(flapping) DESC, MAX(events) DESC, mac LIMIT ?",
                (start, end, MAX_MOVES),
            ).fetchall()
            n = self._db.execute("SELECT COUNT(*) FROM samples WHERE ts>=? AND ts<=?", (start, end)).fetchone()[0]

        def union(blob: str | None) -> list[str]:
            # group_concat menggabungkan beberapa larik JSON dengan koma: "[..],[..]"
            return sorted({x for part in json.loads(f"[{blob or ''}]") for x in part})

        macs = [
            {"mac": r["mac"], "events": r["events"], "ports": union(r["ports"]), "kind": r["kind"],
             "onts": union(r["onts"]), "flapping": bool(r["flapping"]), "first": r["first"], "last": r["last"],
             "seen": r["seen"]}
            for r in rows
        ]
        return {"start": start, "end": end, "samples": n, "macs": macs}

    def incident(self, inc_id: int) -> dict | None:
        """Satu kejadian lengkap: tersangka, penyebab dari lapangan, MAC yang berpindah, dan dampak ke hotspot."""
        found = self.incidents(1, inc_id)
        if not found:
            return None
        i = found[0]
        end = i["end_ts"] or int(time.time())
        with self._lock:
            r = self._db.execute("SELECT MIN(hotspot_active), MAX(hotspot_active), MAX(flap_macs) FROM samples"
                                 " WHERE ts>=? AND ts<=?", (i["start_ts"], end)).fetchone()
        mv = self.moves(i["start_ts"], end)
        return {**i, "hotspot_min": r[0], "hotspot_max": r[1], "flap_max": r[2], "macs": mv["macs"][:50],
                "mac_total": len(mv["macs"]), "has_samples": mv["samples"] > 0,
                "cuts": self.cuts(inc_id)}

    def incidents(self, limit: int = 20, inc_id: int | None = None) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT i.*, c.node_id, c.label, c.note, c.ts AS cause_ts FROM incidents i"
                " LEFT JOIN causes c ON c.incident_id=i.id WHERE ? IS NULL OR i.id=? ORDER BY i.id DESC LIMIT ?",
                (inc_id, inc_id, limit)).fetchall()
        return [
            {"id": r["id"], "start_ts": r["start_ts"], "end_ts": r["end_ts"],
             "cause": {"node_id": r["node_id"], "label": r["label"], "note": r["note"], "ts": r["cause_ts"]}
             if r["cause_ts"] else None,
             "blocked_vlans": json.loads(r["blocked_vlans"] or "[]"), "suspects": json.loads(r["suspects"] or "[]")}
            for r in rows
        ]

    def score_history(self, device_id: str, since: int) -> dict:
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, score FROM scores WHERE device_id=? AND ts>=? ORDER BY ts", (device_id, since)
            ).fetchall()
        return {"ts": [r["ts"] for r in rows], "score": [r["score"] for r in rows]}


def _rank(s: dict) -> tuple:
    return s["level"] == "kuat", s["score"]


def _top(a: dict) -> list[dict]:
    return [
        {"id": s["id"], "serial": s["serial"], "label": s["label"], "score": s["score"], "level": s["level"],
         "trunk": s["trunk"], "tr069_ip": s["tr069_ip"], "ts": a["ts"],
         "name": s.get("name", ""), "wifi": s.get("wifi", []), "pppoe": s.get("pppoe", ""),
         "trunk_name": s.get("trunk_name", ""), "reasons": [r["text"] for r in s["reasons"]]}
        for s in sorted(a["suspects"], key=_rank, reverse=True)[:MAX_SUSPECTS]
        if s["level"] != "normal"
    ]
