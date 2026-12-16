import math
import os
import struct
import tempfile
import unittest

from ravenscope.capture.base import CaptureBackend, Sample
from ravenscope.capture.linux import parse_iw_scan_dump, parse_iw_station_dump
from ravenscope.capture.monitor import parse_radiotap_frame
from ravenscope.capture.nl80211 import _pack_nla, parse_nlas
from ravenscope.dsp import (
    Hampel,
    LinkProcessor,
    LinkStats,
    SpectralAnalyzer,
    TripwireCrossingDetector,
    _goertzel_power,
    _resample_uniform,
)
from ravenscope.engine import SensingEngine
from ravenscope.fusion import fuse_energy
from ravenscope.state import ACTIVE, EMPTY, MOTION, STILL, RoomState, StateConfig
from ravenscope.store import Store


class TestDSP(unittest.TestCase):
    def test_hampel_quantization_floor(self):
        h = Hampel(window=7, k=3.2, min_mad=0.75)
        for _ in range(6):
            h.push(-60.0)
        # 1 dBm quantization step should not be despiked when min_mad=0.75
        self.assertEqual(h.push(-61.0), -61.0)
        # 15 dBm glitch should be replaced by median (-60.0)
        self.assertEqual(h.push(-75.0), -60.0)

    def test_stale_frame_does_not_corrupt_kalman_or_samples(self):
        lp = LinkProcessor("aa:bb:cc:dd:ee:ff", "TestAP")
        for i in range(10):
            lp.push(-60.0 + (0.5 if i % 2 else -0.5), calibrating=False, ts=100.0 + i * 0.05)
        samples_before = lp.stats.samples
        p_before = lp.kalman.p
        for i in range(20):
            lp.push(-60.0, calibrating=False, ts=101.0 + i * 0.015, stale_frame=True)
        self.assertEqual(lp.stats.samples, samples_before)
        self.assertAlmostEqual(lp.kalman.p, p_before, places=9)

    def test_resample_uniform_and_goertzel_peak(self):
        # Uneven timestamps sampling a 2.0 Hz sine wave
        pts = []
        t = 0.0
        for i in range(120):
            dt = 0.03 if (i % 3 == 0) else 0.06
            t += dt
            pts.append((t, math.sin(2.0 * math.pi * 2.0 * t)))
        fs = (len(pts) - 1) / (pts[-1][0] - pts[0][0])
        uniform = _resample_uniform(pts, fs)
        p_target = _goertzel_power(uniform, fs, 2.0)
        p_off = _goertzel_power(uniform, fs, 4.0)
        self.assertGreater(p_target, p_off * 10.0)

    def test_tripwire_crossing_and_cooldown(self):
        det = TripwireCrossingDetector(min_dip_db=2.0, cooldown_s=1.8)
        # Enter dip at t=1.0, rebound at t=1.3 -> 1 crossing
        crossed, _ = det.push(1.0, residual_db=-3.5, energy=0.5, noise_floor=0.4, calibrating=False)
        self.assertFalse(crossed)
        crossed, depth = det.push(1.3, residual_db=-0.2, energy=0.3, noise_floor=0.4, calibrating=False)
        self.assertTrue(crossed)
        self.assertAlmostEqual(depth, 3.5, places=1)
        self.assertEqual(det.count, 1)
        # Immediate second dip within cooldown should be ignored
        det.push(1.6, residual_db=-4.0, energy=0.6, noise_floor=0.4, calibrating=False)
        crossed2, _ = det.push(1.9, residual_db=-0.1, energy=0.2, noise_floor=0.4, calibrating=False)
        self.assertFalse(crossed2)
        self.assertEqual(det.count, 1)


class TestFusionAndState(unittest.TestCase):
    def test_mimo_chains_do_not_double_count_multi_bonus(self):
        single_ap_two_chains = {
            "aa:bb:cc:dd:ee:01#ant0": LinkStats("aa:bb:cc:dd:ee:01#ant0", energy=0.5, samples=20, reliable=True),
            "aa:bb:cc:dd:ee:01#ant1": LinkStats("aa:bb:cc:dd:ee:01#ant1", energy=0.5, samples=20, reliable=True),
        }
        two_distinct_aps = {
            "aa:bb:cc:dd:ee:01": LinkStats("aa:bb:cc:dd:ee:01", energy=0.5, samples=20, reliable=True),
            "aa:bb:cc:dd:ee:02": LinkStats("aa:bb:cc:dd:ee:02", energy=0.5, samples=20, reliable=True),
        }
        e_mimo, _, _, _ = fuse_energy(single_ap_two_chains)
        e_multi, _, _, _ = fuse_energy(two_distinct_aps)
        self.assertAlmostEqual(e_mimo, 0.5, places=6)
        self.assertGreater(e_multi, e_mimo)

    def test_room_state_hysteresis_and_empty_hold(self):
        rs = RoomState(StateConfig(debounce=2, empty_hold=2.0))
        rs.update(0.70, now=1.0)
        st, tr = rs.update(0.70, now=1.1)
        self.assertEqual(st, ACTIVE)
        self.assertEqual(tr, "EMPTY->ACTIVE")
        # Energy slightly below active_enter (0.62) but above hysteresis (0.56) stays ACTIVE
        rs.update(0.58, now=1.2)
        st, _ = rs.update(0.58, now=1.3)
        self.assertEqual(st, ACTIVE)
        # Drop to 0 -> steps to STILL during empty_hold, then EMPTY after empty_hold
        rs.update(0.0, now=2.0)
        st, _ = rs.update(0.0, now=2.1)
        self.assertEqual(st, STILL)
        rs.update(0.0, now=4.5)
        st, _ = rs.update(0.0, now=4.6)
        self.assertEqual(st, EMPTY)


class TestParsers(unittest.TestCase):
    def test_nl80211_nla_roundtrip(self):
        raw = _pack_nla(3, struct.pack("<I", 42)) + _pack_nla(7, b"abc")
        parsed = dict(parse_nlas(raw))
        self.assertEqual(struct.unpack("<I", parsed[3])[0], 42)
        self.assertEqual(parsed[7], b"abc")

    def test_parse_iw_station_and_scan_dump(self):
        sta_txt = (
            "Station aa:bb:cc:dd:ee:ff (on wlp2s0)\n"
            "\trx packets:\t1234\n"
            "\ttx retries:\t5\n"
            "\tsignal:  \t-52 [-54, -55] dBm\n"
            "\trx bitrate:\t144.4 MBit/s\n"
        )
        st = parse_iw_station_dump(sta_txt)
        self.assertIsNotNone(st)
        self.assertEqual(st.bssid, "aa:bb:cc:dd:ee:ff")
        self.assertEqual(st.signal, -52.0)
        self.assertEqual(st.chains, [-54.0, -55.0])
        self.assertEqual(st.rx_packets, 1234)

        scan_txt = (
            "BSS 11:22:33:44:55:66(on wlp2s0)\n"
            "\tfreq: 2462\n"
            "\tsignal: -61.50 dBm\n"
            "\tlast seen: 420 ms ago\n"
            "\tSSID: HomeNet\n"
        )
        bss = parse_iw_scan_dump(scan_txt)
        self.assertEqual(len(bss), 1)
        self.assertEqual(bss[0].ssid, "HomeNet")
        self.assertAlmostEqual(bss[0].rssi_dbm, -61.5)

    def test_radiotap_extended_bits_and_client_mac_filter(self):
        # Build a synthetic Radiotap frame with bit 5 (dBm signal), bit 19 (MCS, 3 bytes),
        # and bit 31 (extended present word with bit 5 for second chain RSSI).
        p0 = (1 << 5) | (1 << 19) | (1 << 31)
        p1 = 1 << 5
        rt_payload = struct.pack("<b3sb", -50, b"\x00\x00\x00", -53)
        rt_len = 4 + 8 + len(rt_payload)
        rt_hdr = struct.pack("<BBHII", 0, 0, rt_len, p0, p1) + rt_payload

        # 802.11 Beacon frame (type=0, subtype=8 => fc=0x0080)
        bssid = bytes.fromhex("aabbccddeeff")
        ssid = b"TripwireAP"
        mac_beacon = (
            struct.pack("<HH", 0x0080, 0)
            + b"\xff" * 6
            + bssid
            + bssid
            + struct.pack("<H", 0)
            + b"\x00" * 12
            + bytes([0, len(ssid)])
            + ssid
        )
        frame = parse_radiotap_frame(rt_hdr + mac_beacon)
        self.assertIsNotNone(frame)
        self.assertEqual(frame.bssid, "aa:bb:cc:dd:ee:ff")
        self.assertEqual(frame.ssid, "TripwireAP")
        self.assertEqual(frame.rssi_dbm, -50.0)
        self.assertEqual(frame.chains, [-50.0, -53.0])

        # Client-originated Data frame (type=2, ToDS=1, FromDS=0 => fc=0x0108) must be filtered out
        mac_client_data = (
            struct.pack("<HH", 0x0108, 0)
            + bssid
            + bytes.fromhex("123456789abc")
            + bssid
            + struct.pack("<H", 0)
        )
        self.assertIsNone(parse_radiotap_frame(rt_hdr + mac_client_data))


class _DummyBackend(CaptureBackend):
    name = "dummy"
    description = "dummy"

    def available(self) -> bool:
        return True

    def read(self):
        return None


class TestEngineAndStore(unittest.TestCase):
    def test_stale_link_eviction_preserves_pinned(self):
        eng = SensingEngine(_DummyBackend(), calibrate_seconds=0.0)
        eng.set_selected_links(["aa:bb:cc:dd:ee:01"])
        s1 = Sample(
            ts=100.0,
            links={"aa:bb:cc:dd:ee:01": -55.0, "aa:bb:cc:dd:ee:02": -70.0},
            ssids={"aa:bb:cc:dd:ee:01": "Pinned", "aa:bb:cc:dd:ee:02": "Transient"},
            primary="aa:bb:cc:dd:ee:01",
        )
        eng._process(s1, calibrating=False)
        self.assertIn("aa:bb:cc:dd:ee:02", eng.procs)

        # Advance 70 seconds with only AP03 seen -> AP02 evicted, pinned AP01 kept
        s2 = Sample(
            ts=170.0,
            links={"aa:bb:cc:dd:ee:03": -60.0},
            ssids={"aa:bb:cc:dd:ee:03": "NewAP"},
            primary="aa:bb:cc:dd:ee:03",
        )
        eng._process(s2, calibrating=False)
        self.assertIn("aa:bb:cc:dd:ee:01", eng.procs)
        self.assertNotIn("aa:bb:cc:dd:ee:02", eng.procs)
        self.assertIn("aa:bb:cc:dd:ee:03", eng.procs)

    def test_store_uses_wal_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "test.db")
            st = Store(db_path)
            try:
                mode = st._conn.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(mode.lower(), "wal")
            finally:
                st.close()


if __name__ == "__main__":
    unittest.main()
