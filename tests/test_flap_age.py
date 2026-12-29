"""Lama sebuah MAC terus berpindah-pindah, dihitung dari riwayat yang tersimpan."""
from app.config import Config
from app.monitor import FLAP_LONG_SEC, Monitor
from app.store import Store

MAC, LAIN = "9a:00:00:00:00:01", "9a:00:00:00:00:02"


def sampel(st, ts, mac=MAC, flapping=True):
    st.add_sample({"ts": ts, "loop": {"active": False, "blocked_vlans": []}, "suspects": [],
                   "counts": {"flapping_macs": 1, "flap_events": 9, "hotspot_active": 1, "strong": 0, "risk": 0},
                   "moved": [{"mac": mac, "events": 9, "ports": [], "kind": "", "onts": [], "flapping": flapping}]})


def test_rangkaian_dihitung_dan_putus_oleh_jeda():
    st = Store(":memory:")
    for ts in (1000, 5000, 5200, 5450):
        sampel(st, ts)
    # 1000 terpisah lebih dari 5 menit, jadi rangkaiannya mulai 5000
    assert st.flap_since([MAC, LAIN], 5500) == {MAC: 5000, LAIN: 5500}
    # sudah lama berhenti lalu muncul lagi: hitungan mulai dari awal
    assert st.flap_since([MAC], 9000) == {MAC: 9000}
    assert st.flap_since([], 9000) == {}


def test_sekali_pindah_tidak_ikut_dihitung():
    st = Store(":memory:")
    sampel(st, 5000, flapping=False)
    assert st.flap_since([MAC], 5100) == {MAC: 5100}


def test_ditandai_setelah_batas_waktu():
    st = Store(":memory:")
    m = Monitor(Config(), st, replay=True)
    for ts in range(10000, 10000 + FLAP_LONG_SEC, 60):
        sampel(st, ts)
    for ts, lama in ((10000 + FLAP_LONG_SEC - 1, False), (10000 + FLAP_LONG_SEC, True)):
        a = {"ts": ts, "flapping": [{"mac": MAC}, {"mac": LAIN}]}
        m._flap_age(a)
        assert [f["lingering"] for f in a["flapping"]] == [lama, False]
        assert a["flapping"][0]["since"] == 10000
