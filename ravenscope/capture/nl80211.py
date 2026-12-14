"""Direct Linux Generic Netlink (nl80211) client — pure Python stdlib, zero root.

Talks directly to the kernel's nl80211 subsystem over AF_NETLINK / NETLINK_GENERIC
(protocol 16) to read:
  - NL80211_CMD_GET_STATION (17): live RSSI, signal avg, beacon avg, per-antenna
    MIMO chain RSSI, RX/TX packet counters, TX retries/failures, RX/TX bitrates.
  - NL80211_CMD_GET_SCAN    (32): cached kernel BSS table (neighbor APs at
    0.01 dBm resolution + seen_ms_ago + SSID, non-blocking, unprivileged).
  - NL80211_CMD_GET_SURVEY  (50): active channel noise floor in dBm (for SNR).

Takes ~0.1–0.2 ms per station query (vs ~5–8 ms forking `iw`), enabling clean
20–50 Hz sampling on commodity Linux WiFi hardware.
"""

from __future__ import annotations

import os
import socket
import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# Linux Netlink / Generic Netlink constants (kernel UAPI)
NETLINK_GENERIC = 16
NLMSG_NOOP = 1
NLMSG_ERROR = 2
NLMSG_DONE = 3

NLM_F_REQUEST = 0x01
NLM_F_MULTI = 0x02
NLM_F_ACK = 0x04
NLM_F_ROOT = 0x100
NLM_F_MATCH = 0x200
NLM_F_DUMP = NLM_F_ROOT | NLM_F_MATCH

GENL_ID_CTRL = 0x10
CTRL_CMD_GETFAMILY = 3
CTRL_ATTR_FAMILY_ID = 1
CTRL_ATTR_FAMILY_NAME = 2

NLA_TYPE_MASK = 0x3FFF

# Verified against /usr/include/linux/nl80211.h
NL80211_CMD_GET_STATION = 17
NL80211_CMD_GET_SCAN = 32
NL80211_CMD_GET_SURVEY = 50

NL80211_ATTR_IFINDEX = 3
NL80211_ATTR_MAC = 6
NL80211_ATTR_STA_INFO = 21
NL80211_ATTR_BSS = 47
NL80211_ATTR_SURVEY_INFO = 84

NL80211_STA_INFO_SIGNAL = 7
NL80211_STA_INFO_TX_BITRATE = 8
NL80211_STA_INFO_RX_PACKETS = 9
NL80211_STA_INFO_TX_PACKETS = 10
NL80211_STA_INFO_TX_RETRIES = 11
NL80211_STA_INFO_TX_FAILED = 12
NL80211_STA_INFO_SIGNAL_AVG = 13
NL80211_STA_INFO_RX_BITRATE = 14
NL80211_STA_INFO_CHAIN_SIGNAL = 25
NL80211_STA_INFO_CHAIN_SIGNAL_AVG = 26
NL80211_STA_INFO_BEACON_SIGNAL_AVG = 30

NL80211_RATE_INFO_BITRATE = 1     # u16, 100 kbps units
NL80211_RATE_INFO_BITRATE32 = 5   # u32, 100 kbps units

NL80211_BSS_BSSID = 1
NL80211_BSS_FREQUENCY = 2
NL80211_BSS_INFORMATION_ELEMENTS = 6
NL80211_BSS_SIGNAL_MBM = 7        # s32, mBm (divide by 100 -> dBm)
NL80211_BSS_SEEN_MS_AGO = 10

NL80211_SURVEY_INFO_FREQUENCY = 1
NL80211_SURVEY_INFO_NOISE = 2     # s8, dBm
NL80211_SURVEY_INFO_IN_USE = 3    # flag


def _align4(n: int) -> int:
    return (n + 3) & ~3


def _pack_nla(attr_type: int, payload: bytes) -> bytes:
    nla_len = 4 + len(payload)
    pad = _align4(nla_len) - nla_len
    return struct.pack("<HH", nla_len, attr_type) + payload + (b"\x00" * pad)


def parse_nlas(buf: bytes) -> List[Tuple[int, bytes]]:
    """Parse a sequence of netlink attributes into [(type_id, payload), ...]."""
    out: List[Tuple[int, bytes]] = []
    off = 0
    n = len(buf)
    while off + 4 <= n:
        nla_len, nla_type = struct.unpack_from("<HH", buf, off)
        if nla_len < 4 or off + nla_len > n:
            break
        out.append((nla_type & NLA_TYPE_MASK, buf[off + 4:off + nla_len]))
        off += _align4(nla_len)
    return out


def _parse_rate_mbps(payload: bytes) -> Optional[float]:
    attrs = dict(parse_nlas(payload))
    if NL80211_RATE_INFO_BITRATE32 in attrs and len(attrs[NL80211_RATE_INFO_BITRATE32]) >= 4:
        val = struct.unpack_from("<I", attrs[NL80211_RATE_INFO_BITRATE32])[0]
        return val / 10.0
    if NL80211_RATE_INFO_BITRATE in attrs and len(attrs[NL80211_RATE_INFO_BITRATE]) >= 2:
        val = struct.unpack_from("<H", attrs[NL80211_RATE_INFO_BITRATE])[0]
        return val / 10.0
    return None


def _parse_chain_signals(payload: bytes) -> List[float]:
    chains: List[float] = []
    for _, p in parse_nlas(payload):
        if len(p) >= 1:
            chains.append(float(struct.unpack_from("<b", p)[0]))
    return chains


def _parse_ssid_from_ies(ies: bytes) -> str:
    off = 0
    n = len(ies)
    while off + 2 <= n:
        eid = ies[off]
        elen = ies[off + 1]
        if off + 2 + elen > n:
            break
        if eid == 0:
            raw = ies[off + 2:off + 2 + elen]
            if not raw or all(b == 0 for b in raw):
                return ""
            return raw.decode("utf-8", errors="replace").strip()
        off += 2 + elen
    return ""


def _mac_str(raw: bytes) -> str:
    return ":".join(f"{b:02x}" for b in raw[:6])


@dataclass
class StationReading:
    bssid: str
    signal: Optional[float] = None
    signal_avg: Optional[float] = None
    beacon_signal_avg: Optional[float] = None
    chains: List[float] = field(default_factory=list)
    chains_avg: List[float] = field(default_factory=list)
    rx_packets: Optional[int] = None
    tx_packets: Optional[int] = None
    tx_retries: Optional[int] = None
    tx_failed: Optional[int] = None
    rx_bitrate: Optional[float] = None
    tx_bitrate: Optional[float] = None


@dataclass
class BssReading:
    bssid: str
    ssid: str
    rssi_dbm: float
    freq_mhz: int = 0
    seen_ms_ago: int = 0


def parse_station_msg(genl_payload: bytes) -> Optional[StationReading]:
    """Parse one NL80211_CMD_NEW_STATION genl attribute payload."""
    top = dict(parse_nlas(genl_payload))
    mac_raw = top.get(NL80211_ATTR_MAC)
    sta_raw = top.get(NL80211_ATTR_STA_INFO)
    if not sta_raw:
        return None
    bssid = _mac_str(mac_raw) if mac_raw and len(mac_raw) >= 6 else "connected"
    st = dict(parse_nlas(sta_raw))

    r = StationReading(bssid=bssid)
    if NL80211_STA_INFO_SIGNAL in st and len(st[NL80211_STA_INFO_SIGNAL]) >= 1:
        r.signal = float(struct.unpack_from("<b", st[NL80211_STA_INFO_SIGNAL])[0])
    if NL80211_STA_INFO_SIGNAL_AVG in st and len(st[NL80211_STA_INFO_SIGNAL_AVG]) >= 1:
        r.signal_avg = float(struct.unpack_from("<b", st[NL80211_STA_INFO_SIGNAL_AVG])[0])
    if NL80211_STA_INFO_BEACON_SIGNAL_AVG in st and len(st[NL80211_STA_INFO_BEACON_SIGNAL_AVG]) >= 1:
        r.beacon_signal_avg = float(struct.unpack_from("<b", st[NL80211_STA_INFO_BEACON_SIGNAL_AVG])[0])
    if NL80211_STA_INFO_CHAIN_SIGNAL in st:
        r.chains = _parse_chain_signals(st[NL80211_STA_INFO_CHAIN_SIGNAL])
    if NL80211_STA_INFO_CHAIN_SIGNAL_AVG in st:
        r.chains_avg = _parse_chain_signals(st[NL80211_STA_INFO_CHAIN_SIGNAL_AVG])
    if NL80211_STA_INFO_RX_PACKETS in st and len(st[NL80211_STA_INFO_RX_PACKETS]) >= 4:
        r.rx_packets = struct.unpack_from("<I", st[NL80211_STA_INFO_RX_PACKETS])[0]
    if NL80211_STA_INFO_TX_PACKETS in st and len(st[NL80211_STA_INFO_TX_PACKETS]) >= 4:
        r.tx_packets = struct.unpack_from("<I", st[NL80211_STA_INFO_TX_PACKETS])[0]
    if NL80211_STA_INFO_TX_RETRIES in st and len(st[NL80211_STA_INFO_TX_RETRIES]) >= 4:
        r.tx_retries = struct.unpack_from("<I", st[NL80211_STA_INFO_TX_RETRIES])[0]
    if NL80211_STA_INFO_TX_FAILED in st and len(st[NL80211_STA_INFO_TX_FAILED]) >= 4:
        r.tx_failed = struct.unpack_from("<I", st[NL80211_STA_INFO_TX_FAILED])[0]
    if NL80211_STA_INFO_RX_BITRATE in st:
        r.rx_bitrate = _parse_rate_mbps(st[NL80211_STA_INFO_RX_BITRATE])
    if NL80211_STA_INFO_TX_BITRATE in st:
        r.tx_bitrate = _parse_rate_mbps(st[NL80211_STA_INFO_TX_BITRATE])

    if r.signal is None and r.signal_avg is None and not r.chains:
        return None
    return r


def parse_bss_msg(genl_payload: bytes) -> Optional[BssReading]:
    """Parse one NL80211_CMD_NEW_SCAN_RESULTS genl attribute payload."""
    top = dict(parse_nlas(genl_payload))
    bss_raw = top.get(NL80211_ATTR_BSS)
    if not bss_raw:
        return None
    bss = dict(parse_nlas(bss_raw))
    mac_raw = bss.get(NL80211_BSS_BSSID)
    sig_raw = bss.get(NL80211_BSS_SIGNAL_MBM)
    if not mac_raw or len(mac_raw) < 6 or not sig_raw or len(sig_raw) < 4:
        return None
    rssi_dbm = struct.unpack_from("<i", sig_raw)[0] / 100.0
    freq = 0
    if NL80211_BSS_FREQUENCY in bss and len(bss[NL80211_BSS_FREQUENCY]) >= 4:
        freq = struct.unpack_from("<I", bss[NL80211_BSS_FREQUENCY])[0]
    seen_ms = 0
    if NL80211_BSS_SEEN_MS_AGO in bss and len(bss[NL80211_BSS_SEEN_MS_AGO]) >= 4:
        seen_ms = struct.unpack_from("<I", bss[NL80211_BSS_SEEN_MS_AGO])[0]
    ssid = ""
    if NL80211_BSS_INFORMATION_ELEMENTS in bss:
        ssid = _parse_ssid_from_ies(bss[NL80211_BSS_INFORMATION_ELEMENTS])
    return BssReading(
        bssid=_mac_str(mac_raw),
        ssid=ssid,
        rssi_dbm=rssi_dbm,
        freq_mhz=freq,
        seen_ms_ago=seen_ms,
    )


def parse_survey_noise(genl_payload: bytes) -> Optional[float]:
    """Return in-use channel noise floor in dBm if present in survey payload."""
    top = dict(parse_nlas(genl_payload))
    surv_raw = top.get(NL80211_ATTR_SURVEY_INFO)
    if not surv_raw:
        return None
    surv = dict(parse_nlas(surv_raw))
    if NL80211_SURVEY_INFO_IN_USE not in surv:
        return None
    noise_raw = surv.get(NL80211_SURVEY_INFO_NOISE)
    if not noise_raw or len(noise_raw) < 1:
        return None
    return float(struct.unpack_from("<b", noise_raw)[0])


class NL80211Client:
    """Lightweight persistent Generic Netlink client for nl80211 queries."""

    def __init__(self, timeout: float = 0.5):
        self._sock: Optional[socket.socket] = None
        self._family_id: Optional[int] = None
        self._seq: int = 1
        self._pid: int = os.getpid()
        self._timeout = timeout

    def open(self) -> bool:
        if self._sock is not None and self._family_id is not None:
            return True
        if not hasattr(socket, "AF_NETLINK"):
            return False
        try:
            sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_GENERIC)
            sock.settimeout(self._timeout)
            sock.bind((0, 0))
            self._sock = sock
            self._pid = sock.getsockname()[0]
            self._family_id = self._resolve_family("nl80211")
            if self._family_id is None:
                self.close()
                return False
            return True
        except OSError:
            self.close()
            return False

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._family_id = None

    def _next_seq(self) -> int:
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        return self._seq

    def _send_and_recv(
        self,
        msg_type: int,
        flags: int,
        cmd: int,
        attrs: bytes,
    ) -> List[bytes]:
        if self._sock is None:
            return []
        seq = self._next_seq()
        genl_hdr = struct.pack("<BBH", cmd, 1, 0)
        body = genl_hdr + attrs
        nl_len = 16 + len(body)
        nl_hdr = struct.pack("<IHHII", nl_len, msg_type, flags, seq, self._pid)
        self._sock.send(nl_hdr + body)

        payloads: List[bytes] = []
        is_dump = bool(flags & NLM_F_DUMP)
        while True:
            data = self._sock.recv(65536)
            off = 0
            n = len(data)
            done = False
            while off + 16 <= n:
                mlen, mtype, mflags, mseq, _ = struct.unpack_from("<IHHII", data, off)
                if mlen < 16 or off + mlen > n:
                    break
                if mseq == seq:
                    if mtype == NLMSG_ERROR:
                        return payloads
                    if mtype == NLMSG_DONE:
                        done = True
                        break
                    if mtype != NLMSG_NOOP and mlen >= 20:
                        # strip 16-byte nlmsghdr + 4-byte genlmsghdr
                        payloads.append(data[off + 20:off + mlen])
                        if not is_dump and not (mflags & NLM_F_MULTI):
                            done = True
                            break
                off += _align4(mlen)
            if done or not is_dump:
                break
        return payloads

    def _resolve_family(self, name: str) -> Optional[int]:
        attrs = _pack_nla(CTRL_ATTR_FAMILY_NAME, name.encode("ascii") + b"\x00")
        msgs = self._send_and_recv(
            GENL_ID_CTRL, NLM_F_REQUEST, CTRL_CMD_GETFAMILY, attrs
        )
        for payload in msgs:
            for atype, adata in parse_nlas(payload):
                if atype == CTRL_ATTR_FAMILY_ID and len(adata) >= 2:
                    return struct.unpack_from("<H", adata)[0]
        return None

    def get_stations(self, ifindex: int) -> List[StationReading]:
        if self._family_id is None:
            return []
        attrs = _pack_nla(NL80211_ATTR_IFINDEX, struct.pack("<I", ifindex))
        try:
            msgs = self._send_and_recv(
                self._family_id,
                NLM_F_REQUEST | NLM_F_DUMP,
                NL80211_CMD_GET_STATION,
                attrs,
            )
        except OSError:
            return []
        out: List[StationReading] = []
        for payload in msgs:
            st = parse_station_msg(payload)
            if st is not None:
                out.append(st)
        return out

    def get_scan_dump(self, ifindex: int) -> List[BssReading]:
        if self._family_id is None:
            return []
        attrs = _pack_nla(NL80211_ATTR_IFINDEX, struct.pack("<I", ifindex))
        try:
            msgs = self._send_and_recv(
                self._family_id,
                NLM_F_REQUEST | NLM_F_DUMP,
                NL80211_CMD_GET_SCAN,
                attrs,
            )
        except OSError:
            return []
        out: List[BssReading] = []
        for payload in msgs:
            bss = parse_bss_msg(payload)
            if bss is not None:
                out.append(bss)
        return out

    def get_survey_noise(self, ifindex: int) -> Optional[float]:
        if self._family_id is None:
            return None
        attrs = _pack_nla(NL80211_ATTR_IFINDEX, struct.pack("<I", ifindex))
        try:
            msgs = self._send_and_recv(
                self._family_id,
                NLM_F_REQUEST | NLM_F_DUMP,
                NL80211_CMD_GET_SURVEY,
                attrs,
            )
        except OSError:
            return None
        for payload in msgs:
            noise = parse_survey_noise(payload)
            if noise is not None:
                return noise
        return None
