"""Rantai modem, status loop yang mengikuti keadaan sekarang, dan catatan penyebab dari lapangan."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.monitor as M
from app import chains
from app.collectors.cisco import FlapEvent, SwitchData, parse_bcast, set_bcast_rate
from app.collectors.genieacs import Host, Ont
from app.collectors.mikrotik import RouterData, Vlan
from app.config import Config
from app.manage import ManageError, lan
from app.detector import analyze
from app.notifier import msg_loop_start
from app.store import Store
from app.web import create_app

T47, T48 = "Gi1/0/47", "Gi1/0/48"
PON, KID = "10:00:00:00:00:01", "0c:00:00:00:00:10"


def node(id, parent="", **k):
    return {"id": id, "parent": parent, "name": id.upper(), "serial": "", "mac": "", "port": "", "note": "", **k}


CHAIN = [node("induk", serial="SX"), node("t1", "induk", port="LAN 2"), node("t2", "t1", mac=KID)]


def flaps(macs, n=3, age=1):
    return [FlapEvent(m, 200, T47, T48, age + i) for m in macs for i in range(n)]


def macs(n):
    return [f"0e:00:00:00:01:{i:02x}" for i in range(n)]


def run(flap=(), table=None, blocked=False, nodes=CHAIN, causes=None, pps=None, hosts=()):
    ont = Ont(id="x", serial="SX", pon_mac=PON, hosts=list(hosts))
    sw = SwitchData(flaps=list(flap), mac_ports={100: {PON: T47}, 200: table or {}}, bcast_pps=pps or {})
    rt = RouterData(vlans=[Vlan("v200", 200, mac="14:00:00:00:00:01", lp_status="disabled" if blocked else "on")])
    return analyze(Config(), [ont], sw, rt, None, nodes, causes)


# ---------------------------------------------------------------- status sekarang


def test_leftover_flapping_is_not_called_a_loop():
    r = run(flaps(macs(4), n=6))
    assert not r["loop"]["active"] and r["loop"]["residual"] == 4
    assert r["loop"]["reasons"] == [] and r["counts"]["strong"] == 0 and r["culprit"] is None


@pytest.mark.parametrize("kw", [{"blocked": True}, {"flap": flaps(macs(10), n=1)}, {"pps": {T47: 5000.0}},
                                {"flap": flaps(["14:00:00:00:00:01"], n=1)}])
def test_each_sign_of_a_real_loop(kw):
    r = run(**kw)
    assert r["loop"]["active"] and r["loop"]["reasons"] and r["loop"]["residual"] == 0


def test_old_mass_movement_does_not_keep_the_loop_alive():
    assert not run(flaps(macs(12), n=1, age=90))["loop"]["active"]


def test_broadcast_rate():
    txt = ("Port  InOctets InUcastPkts InMcastPkts InBcastPkts\nGi1/0/47  5 6 7 %d\n\n"
           "Port  OutOctets OutUcastPkts OutMcastPkts OutBcastPkts\nGi1/0/47 1 2 3 99\n")
    a, b = (SwitchData(bcast_in=parse_bcast(txt % n), read_at=t) for n, t in ((100, 10.0), (2100, 20.0)))
    assert b.bcast_in == {T47: 2100}
    set_bcast_rate(b, a)
    assert b.bcast_pps == {T47: 200.0}
    set_bcast_rate(a, b)  # penghitung mundur: switch dinyalakan ulang
    assert a.bcast_pps == {}


class Clock:
    def __init__(self, monkeypatch):
        self.t = 1_000_000.0
        monkeypatch.setattr(M.time, "time", lambda: self.t)


def monitor(store, vlan):
    m = M.Monitor(Config(genieacs_url="", cisco_host="", mikrotik_host="x"), store)
    m.router._fetch = lambda: RouterData(vlans=[vlan])
    return m


def test_incident_closes_at_the_moment_the_loop_really_stopped(monkeypatch):
    c, st, vlan = Clock(monkeypatch), Store(":memory:"), Vlan("v200", 200, lp_status="disabled")
    m = monitor(st, vlan)
    assert m.tick()["loop"]["active"]
    c.t += 60
    m.tick()
    vlan.lp_status = "on"
    c.t += 30
    a = m.tick()
    assert not a["loop"]["active"] and a["loop"]["clearing"]
    c.t += 120
    m.tick()
    assert not m.tick()["loop"]["clearing"]
    assert st.incidents()[0]["end_ts"] == 1_000_060


def test_unreadable_router_does_not_end_the_incident(monkeypatch):
    c, st = Clock(monkeypatch), Store(":memory:")
    m = monitor(st, Vlan("v200", 200, lp_status="disabled"))
    m.tick()

    def broken():
        raise OSError("putus")

    m.router._fetch, m.router.data = broken, None
    c.t += 600
    m.tick()
    assert st.incidents()[0]["end_ts"] is None


def test_open_incident_after_restart_ends_when_blocking_stopped(monkeypatch):
    c, st = Clock(monkeypatch), Store(":memory:")
    monitor(st, Vlan("v200", 200, lp_status="disabled")).tick()
    c.t += 3000
    m = monitor(st, Vlan("v200", 200, lp_status="on"))
    m.tick()
    assert st.incidents()[0]["end_ts"] == 1_000_000


# ---------------------------------------------------------------- rantai


def test_registered_parent_may_serve_hotspot_through_its_lan():
    h = [Host(mac="0e:00:00:00:00:01", ip="10.8.0.5", iface="Ethernet")]
    assert run(hosts=h)["suspects"] == []
    assert run(hosts=h, nodes=[])["suspects"][0]["level"] == "berisiko"


def test_child_seen_on_both_trunks_names_the_cable():
    r = run(flaps([chains.mac_add(KID, 2)]), blocked=True)  # MAC di stiker dan di switch beda sedikit
    x = r["chains"][0]
    assert (x["id"], x["issue"], x["cable"]) == ("t2", "two_paths", "T1 → T2")
    assert x["path"] == ["INDUK", "T1", "T2"]
    assert "Cabut kabel T1 → T2" in msg_loop_start(r)


def test_child_on_the_wrong_trunk_is_reported_without_a_loop():
    assert run(table={KID: T48})["chains"][0]["issue"] == "other_trunk"
    assert run(table={KID: T47})["chains"] == []


def test_past_cause_is_shown_first_only_during_a_loop():
    assert [x["id"] for x in run(blocked=True, causes={"t2": 1})["chains"]] == ["t2"]
    assert run(causes={"t2": 1})["chains"] == []


@pytest.mark.parametrize("bad", [
    {"name": "", "parent": "t1"}, {"name": "A"}, {"name": "A", "parent": "hilang"}, {"name": "A", "parent": "t1", "mac": "xyz"},
    {"name": "A", "parent": "t1", "mac": KID}, {"name": "A\nB", "parent": "t1"}, {"id": "t1", "name": "A", "parent": "t2"},
    {"name": "A", "serial": "sx"}, {"id": "tidakada", "name": "A", "serial": "Q"}])
def test_invalid_nodes_are_refused(bad):
    with pytest.raises(chains.ChainError):
        chains.build(bad, CHAIN)


def test_routes():
    st = Store(":memory:")
    m = M.Monitor(Config(), st, replay=True)
    m.tick()
    c = TestClient(create_app(Config(), m, "x"))
    assert c.get("/api/chains").status_code == 401
    c.auth = ("admin", "x")
    assert c.get("/rantai").status_code == 200
    a = c.post("/api/chains", json={"name": "Induk", "serial": "s1"}).json()["id"]
    b = c.post("/api/chains", json={"name": "Anak", "parent": a, "port": "LAN 1"}).json()["id"]
    assert c.post("/api/chains", content="{}", headers={"content-type": "text/plain"}).status_code == 415
    assert c.post("/api/chains", json={"name": ""}).status_code == 422
    assert c.post(f"/api/chains/{a}/delete", json={}).status_code == 422  # masih punya turunan
    assert [n["label"] for n in c.get("/api/chains").json()["nodes"]] == ["Induk › Anak", "Induk"]

    i = st.open_incident(m.snapshot(), 1000)
    st.close_incident(i, 1600)
    assert c.put(f"/api/incidents/{i}/cause", json={"node_id": "hilang"}).status_code == 422
    assert c.put(f"/api/incidents/{i}/cause", json={"node_id": b, "note": "kabel ganda"}).json()["ok"]
    assert c.post(f"/api/chains/{b}/delete", json={}).json()["ok"]
    d = c.get(f"/api/incidents/{i}").json()
    assert d["cause"]["label"] == "Induk › Anak" and d["cause"]["note"] == "kabel ganda" and d["macs"] == []
    assert c.get("/api/incidents/999").status_code == 404


# ---------------------------------------------------------------- port LAN: mematikan dan membuktikan


class FakeAcs:
    """ONT tiruan: LAN 2 patuh, LAN 3 menerima perintah tetapi tidak berubah."""

    def __init__(self, status="done"):
        self.status, self.on, self.sent = status, {1: True, 2: True, 3: True}, []

    def post_tasks(self, dev, tasks):
        self.sent += tasks
        for t in tasks:
            for path, v, _ in t.get("parameterValues", []):
                n = int(path.split(".")[-2])
                if self.status == "done" and n != 3:
                    self.on[n] = v
        return {"tasks": [{"status": self.status} for _ in tasks]}

    def device(self, dev):
        return {f"{lan.BASE}.{n}.Enable": {"value": [v, "xsd:boolean"], "writable": n != 1} for n, v in self.on.items()}


def test_lan_port_is_switched_and_verified():
    acs = FakeAcs()
    assert [p["enable"] for p in lan.read(acs, "x")] == [True] * 3
    assert lan.switch(acs, "x", 2, False) is True and acs.on[2] is False
    assert lan.switch(acs, "x", 2, True) is True and acs.on[2] is True
    assert FakeAcs("pending") and lan.switch(FakeAcs("pending"), "x", 2, False) is False
    for port, on in ((1, False), (3, False), (9, False), ("2", False), (True, False), (2, "tidak")):
        with pytest.raises(ManageError):  # tak bisa ditulis, tak berubah, tak ada, dan masukan tidak sah
            lan.switch(acs, "x", port, on)
    for st in ("fault", "pending"):
        with pytest.raises(ManageError):
            lan.read(FakeAcs(st), "x")
    with pytest.raises(ManageError):
        lan.switch(FakeAcs("fault"), "x", 2, False)


def test_cut_point_is_the_nearest_modem_in_acs():
    x = run(blocked=True, causes={"t2": 1})["chains"][0]
    assert x["cut"] == {"id": "x", "name": "INDUK", "port": 2}
    assert chains.cut_point([node("a", serial="A"), node("b", "a", serial="B", port="LAN 1"), node("c", "b", port="3")],
                            {"A": "ia", "B": "ib"}) == {"id": "ib", "name": "B", "port": 3}
    assert chains.cut_point([node("a", serial="A")], {}) == {}


def cut_during_loop(monkeypatch, ports, stop_after):
    c, st, vlan = Clock(monkeypatch), Store(":memory:"), Vlan("v200", 200, lp_status="disabled")
    for n in CHAIN:
        st.save_chain(n)
    m = monitor(st, vlan)
    m.tick()
    for p in ports:
        st.add_cut("x", "SX", "Induk", p, True, m.incident_id)
    t0 = c.t
    while c.t < t0 + 900:
        c.t += 30
        vlan.lp_status = "disabled" if c.t - t0 <= stop_after else "on"
        m.tick()
    return st.incident(1), st


def test_loop_stopping_after_the_cut_proves_the_cause(monkeypatch):
    i, st = cut_during_loop(monkeypatch, [2], stop_after=300)  # router menahan VLAN 5 menit walau kabel sudah mati
    assert [c["verdict"] for c in i["cuts"]] == ["berhenti"]
    assert i["cause"]["label"] == "INDUK › T1" and st.cause_counts() == {"t1": 1}
    assert len(st.cuts(None, still_off=True)) == 1
    st.close_cut("x", 2)
    assert st.cuts(None, still_off=True) == []


def test_loop_that_continues_clears_the_port(monkeypatch):
    i, _ = cut_during_loop(monkeypatch, [2], stop_after=600)
    assert [c["verdict"] for c in i["cuts"]] == ["tetap"] and i["cause"] is None


def test_two_ports_cut_together_prove_nothing_alone(monkeypatch):
    i, _ = cut_during_loop(monkeypatch, [1, 2], stop_after=120)
    assert [c["verdict"] for c in i["cuts"]] == ["bersamaan"] * 2 and i["cause"] is None


def test_lan_routes_refuse_writes_in_replay():
    m = M.Monitor(Config(), Store(":memory:"), replay=True)
    m.tick()
    c = TestClient(create_app(Config(), m, "x"))
    c.auth = ("admin", "x")
    assert len(c.post("/api/lan/read", json={"id": "x"}).json()["ports"]) == 4
    assert c.post("/api/lan/set", json={"id": "x", "port": 2, "on": False}).status_code == 400
    assert c.post("/api/lan/set", content="{}", headers={"content-type": "text/plain"}).status_code == 415
    assert m.store.cuts(None, still_off=True) == []
