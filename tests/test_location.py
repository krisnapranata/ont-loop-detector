"""Penunjuk lokasi: nama tempat, sambungan antar-ONT, dan tersangka sepanjang kejadian."""
from pathlib import Path

from app import replay
from app.collectors.cisco import FlapEvent, SwitchData, parse_descriptions
from app.collectors.genieacs import Host, Ont, parse_devices
from app.collectors.mikrotik import RouterData, Vlan, parse_ppp_notes
from app.config import Config
from app.detector import analyze
from app.monitor import Monitor
from app.notifier import msg_loop_start
from app.store import Store

FX = Path(__file__).parent / "fixtures"
T0, T1, OLD = "2026-01-01T10:00:00.000Z", "2026-01-01T10:04:00.000Z", "2026-01-01T08:00:00.000Z"
A, B = "02:00:00:00:00:0a", "02:00:00:00:00:0b"
PON = {"x": "10:00:00:00:00:01", "y": "10:00:00:00:01:01", "z": "10:00:00:00:02:01"}


def net(xhosts, ywifi, blocked=True, flaps=()):
    """x di Gi1/0/48; y dan z di Gi1/0/47."""
    onts = [Ont(id="x", serial="SX", pon_mac=PON["x"], hosts=xhosts, wifi_names=["NET@RUMAH X"], pppoe="@x"),
            Ont(id="y", serial="SY", pon_mac=PON["y"], wifi_macs=ywifi, wifi_names=["NET@RUMAH Y"]),
            Ont(id="z", serial="SZ", pon_mac=PON["z"])]
    sw = SwitchData(flaps=list(flaps), port_names={"Gi1/0/47": "OLT DUA"},
                    mac_ports={100: {PON["x"]: "Gi1/0/48", PON["y"]: "Gi1/0/47", PON["z"]: "Gi1/0/47"}})
    rt = RouterData(vlans=[Vlan("v200", 200, lp_status="disabled" if blocked else "on")], ppp_notes={"@x": "GANG MAWAR"})
    return analyze(Config(), onts, sw, rt)


def eth(mac, seen=T0):
    return Host(mac=mac, ip="10.8.0.9", iface="Ethernet", seen=seen)


def test_place_comes_from_wifi_name_and_skips_factory_ssid():
    wl = {"1": {"SSID": {"_value": "fh_ssid2"}}, "2": {"SSID": {"_value": "CONTOH@KIOS 12"}},
          "5": {"SSID": {"_value": "CONTOH@KIOS 12 5G"}}}
    d = {"_id": "a-b-S1", "VirtualParameters": {"pppoeUsername": {"_value": "NULL"}},
         "InternetGatewayDevice": {"LANDevice": {"1": {"WLANConfiguration": wl}}}}
    o = parse_devices([d])[0]
    assert o.wifi_names == ["CONTOH@KIOS 12"] and o.place == "KIOS 12"
    assert o.pppoe == "" and o.label == "KIOS 12"


def test_foreign_wifi_clients_on_lan_are_a_lead_not_proof():
    r = net([eth(A), eth(B)], {A: T1, B: T1})
    s = r["suspects"][0]
    assert (s["id"], s["level"]) == ("x", "berisiko")  # modem turunan yang sah juga terlihat begini
    assert r["culprit"]["id"] == "x" and not r["culprit"]["sure"]
    assert s["name"] == "GANG MAWAR"  # komentar PPPoE lebih jelas daripada nama Wi-Fi
    k = s["links"][0]
    assert (k["id"], k["name"], k["trunk_name"], k["kind"], len(k["macs"])) == ("y", "RUMAH Y", "OLT DUA", "wifi", 2)


def test_one_client_may_be_roaming_so_it_is_not_proof():
    r = net([eth(A)], {A: T1})
    assert r["suspects"][0]["level"] != "kuat"
    assert not (r["culprit"] or {}).get("sure")


def test_old_wifi_record_is_ignored():
    s = net([eth(A), eth(B)], {A: OLD, B: OLD})["suspects"][0]
    assert s["links"] == [] and [r["code"] for r in s["reasons"]] == ["hotspot_lan"]


def test_no_strong_suspect_or_culprit_without_a_loop():
    r = net([eth(A), eth(B)], {A: T1, B: T1}, blocked=False)
    assert not r["loop"]["active"] and r["culprit"] is None and r["counts"]["strong"] == 0


def test_replay_names_the_place():
    r = analyze(Config(), *replay.load(FX))
    s = r["suspects"][0]
    assert r["culprit"]["id"] == s["id"] and r["culprit"]["sure"]
    assert s["name"] == "WARUNG MELATI" and s["trunk_name"] == "Ke OLT 2 Contoh"
    assert any(k["name"] == "POS RONDA" for k in s["links"])
    assert "WARUNG MELATI" in msg_loop_start(r)


def test_parsers():
    assert parse_descriptions((FX / "cisco_descriptions.txt").read_text()) == {
        "Gi1/0/47": "Ke OLT 2 Contoh", "Vl1": "Tidak dipakai"}
    txt = ' 0  ;;; POS RONDA\n    name="@ronda" service=pppoe\n    uptime=1m\n\n 1    name="polos" service=pppoe\n\n 2 R ;;; WARUNG\n    name="w1" service=pppoe\n'
    assert parse_ppp_notes(txt) == {"@ronda": "POS RONDA", "w1": "WARUNG"}


def test_strong_suspect_is_remembered_for_the_whole_incident():
    strong = net([eth(A)], {A: T1}, flaps=[FlapEvent(A, 200, "Gi1/0/47", "Gi1/0/48", s) for s in (1, 5, 9)])
    weak = net([eth(A)], {A: T1})
    st = Store(":memory:")
    i = st.open_incident(weak)
    st.update_incident(i, strong)
    kept = st.update_incident(i, weak)
    assert kept[0]["id"] == "x" and kept[0]["level"] == "kuat" and kept[0]["name"] == "GANG MAWAR"
    assert st.incidents()[0]["suspects"] == kept


def test_acs_is_read_more_often_during_a_loop(monkeypatch):
    import app.monitor as M

    now = [1000.0]
    monkeypatch.setattr(M.time, "time", lambda: now[0])
    cfg, calls = Config(genieacs_url="x", cisco_host="", mikrotik_host="x"), []
    vlan = Vlan("v200", 200, lp_status="on")
    m = Monitor(cfg, Store(":memory:"))
    m.acs._fetch = lambda: calls.append(now[0]) or []
    m.router._fetch = lambda: RouterData(vlans=[vlan])
    for t in (1000, 1090):
        now[0] = t
        m.tick()
    assert calls == [1000]
    vlan.lp_status = "disabled"
    for t in (1120, 1150, 1190):
        now[0] = t
        m.tick()
    assert calls == [1000, 1120, 1190]


def test_suspicious_ssids_are_listed_with_their_role():
    r = net([eth(A), eth(B)], {A: T1, B: T1})
    assert [(w["ssid"], w["role"]) for w in r["suspect_ssids"]] == [("NET@RUMAH X", "dugaan"), ("NET@RUMAH Y", "terkait")]
    assert "NET@RUMAH X" in msg_loop_start(r)
    assert net([eth(A), eth(B)], {A: T1, B: T1}, blocked=False)["suspect_ssids"] == []


def test_flapping_client_shows_the_ssid_it_uses():
    flaps = [FlapEvent(A, 200, "Gi1/0/47", "Gi1/0/48", s) for s in (1, 5, 9)]
    sw = SwitchData(flaps=flaps)
    y = Ont(id="y", serial="SY", wifi_macs={A: T1}, client_ssid={A: "NET LANTAI 2"}, wifi_names=["NET@RUMAH Y"])
    r = analyze(Config(), [y], sw, RouterData(vlans=[Vlan("v200", 200, lp_status="disabled")]))
    assert r["flapping"][0]["wifi"][0]["ssid"] == "NET LANTAI 2"
    assert [(w["ssid"], w["role"]) for w in r["suspect_ssids"]] == [("NET LANTAI 2", "petunjuk")]
