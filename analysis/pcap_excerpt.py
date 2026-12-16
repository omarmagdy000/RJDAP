"""Decode RJDAP packets from a capture.pcap and write a readable excerpt. Owner: R5.

Works on .pcap (tcpdump) and .pcapng (dumpcap / Wireshark) files, standard
library only, no tshark needed. Each UDP datagram on port 9000/9001 is
decoded with src/protocol.py.

When the run used tests/lossy_proxy.py, every packet shows up twice in the
capture (worker -> proxy :9001, then proxy -> server :9000, and the same on
the way back). A packet that appears on the first leg but never on the
second was dropped by the proxy, which is how the excerpt marks drops.

Run from the repo root:
    python analysis/pcap_excerpt.py results/loss10_*_run1/capture.pcap
    python analysis/pcap_excerpt.py <pcap> --task 41      (follow one task)
    python analysis/pcap_excerpt.py <pcap> --out docs/pcap_excerpts/loss10.txt

Without --task it picks the first task that has a retransmitted TASK_RESULT
(RETX flag) and prints every packet of that task, plus the first 25 packets.
"""

import argparse
import os
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "src"))
import config  # noqa: E402
import protocol as P  # noqa: E402

SERVER_PORT = config.SERVER_PORT
PROXY_PORT = SERVER_PORT + 1


def read_frames(path):
    """Yield (ts_seconds, linktype, frame_bytes) for pcap and pcapng files."""
    with open(path, "rb") as f:
        data = f.read()
    magic = data[:4]
    if magic in (b"\xd4\xc3\xb2\xa1", b"\xa1\xb2\xc3\xd4",
                 b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d"):
        end = "<" if magic[0] in (0xd4, 0x4d) else ">"
        nano = magic in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d")
        linktype = struct.unpack_from(end + "I", data, 20)[0]
        pos = 24
        while pos + 16 <= len(data):
            sec, frac, incl, _ = struct.unpack_from(end + "IIII", data, pos)
            pos += 16
            yield sec + frac / (1e9 if nano else 1e6), linktype, data[pos:pos + incl]
            pos += incl
    elif magic == b"\x0a\x0d\x0d\x0a":
        end = "<" if data[8:12] == b"\x4d\x3c\x2b\x1a" else ">"
        links, pos = [], 0
        while pos + 12 <= len(data):
            btype, blen = struct.unpack_from(end + "II", data, pos)
            if blen < 12:
                break
            if btype == 1:                                  # interface description
                link = struct.unpack_from(end + "H", data, pos + 8)[0]
                units = 1e6                                 # default: microseconds
                opt = pos + 16
                while opt + 4 <= pos + blen - 4:            # look for if_tsresol (9)
                    code, olen = struct.unpack_from(end + "HH", data, opt)
                    if code == 0:
                        break
                    if code == 9:
                        v = data[opt + 4]
                        units = 2 ** (v & 0x7F) if v & 0x80 else 10 ** v
                    opt += 4 + (olen + 3) // 4 * 4
                links.append((link, units))
            elif btype == 6:                                # enhanced packet
                iface, hi, lo, incl, _ = struct.unpack_from(end + "IIIII", data, pos + 8)
                link, units = links[iface] if iface < len(links) else (1, 1e6)
                yield ((hi << 32) | lo) / units, link, data[pos + 28:pos + 28 + incl]
            pos += blen
    else:
        raise SystemExit(f"{path}: not a pcap or pcapng file")


def udp_payload(linktype, frame):
    """Return (src_port, dst_port, payload) for an IPv4/UDP frame, else None."""
    if linktype == 0:            # BSD loopback (Npcap loopback adapter)
        ip = frame[4:]
    elif linktype == 1:          # Ethernet (Linux lo)
        if frame[12:14] != b"\x08\x00":
            return None
        ip = frame[14:]
    elif linktype == 113:        # Linux cooked capture
        ip = frame[16:]
    elif linktype in (101, 228):  # raw IPv4
        ip = frame
    else:
        return None
    if len(ip) < 20 or ip[0] >> 4 != 4 or ip[9] != 17:
        return None
    ihl = (ip[0] & 0x0F) * 4
    sport, dport, ulen = struct.unpack_from("!HHH", ip, ihl)
    return sport, dport, ip[ihl + 8:ihl + ulen]


def leg(sport, dport):
    if dport == PROXY_PORT:
        return "worker->proxy"
    if sport == PROXY_PORT:
        return "proxy->worker"
    if dport == SERVER_PORT:
        return "->server"
    if sport == SERVER_PORT:
        return "server->"
    return f"{sport}->{dport}"


def flags_text(flags):
    names = [n for bit, n in ((P.FLAG_FRAG, "FRAG"), (P.FLAG_RETX, "RETX"),
                              (P.FLAG_LAST, "LAST")) if flags & bit]
    return "|".join(names) or "-"


def detail(h, payload):
    try:
        if h.msg_type == P.TASK_RESULT:
            r = P.decode_result(payload)
            return f"found={int(r.found)} nonce={r.nonce} compute_us={r.compute_us}"
        if h.msg_type == P.ACK_RESULT:
            return f"bitmap=0x{struct.unpack('!I', payload)[0]:08x}"
        if h.msg_type == P.TASK_DISPATCH and h.frag_count == 1:
            d = P.decode_dispatch(payload)
            return f"start={d.start_nonce} count={d.count} bits={d.difficulty_bits}"
        if h.msg_type == P.TASK_DISPATCH:
            return (f"frag={h.frag_idx} of {h.frag_count}"
                    f"  udp={P.HEADER_SIZE + h.payload_len} B")
        if h.msg_type == P.HEARTBEAT:
            return f"state={'BUSY' if P.decode_heartbeat(payload).state else 'IDLE'}"
    except (P.ProtocolError, struct.error):
        pass
    return ""


def decode_all(path):
    rows, t0 = [], None
    for n, (ts, link, frame) in enumerate(read_frames(path), start=1):
        u = udp_payload(link, frame)
        if u is None:
            continue
        sport, dport, data = u
        try:
            h, payload = P.unpack(data)
        except P.ProtocolError as e:
            rows.append((n, ts, leg(sport, dport), None, f"BAD: {e}", data))
            continue
        t0 = ts if t0 is None else t0
        rows.append((n, ts, leg(sport, dport), h, detail(h, payload), data))
    return rows, t0 or 0.0


def fmt(row, t0):
    n, ts, where, h, extra, data = row
    if h is None:
        return f"{n:>6} {(ts - t0) * 1000:>10.3f}  {where:14s} {extra}"
    return (f"{n:>6} {(ts - t0) * 1000:>10.3f}  {where:14s} {P.MSG_NAMES[h.msg_type]:13s}"
            f" w={h.worker_id:<2} task={h.task_id:<5} att={h.attempt:<2}"
            f" flags={flags_text(h.flags):9s} len={h.payload_len:<3} {extra}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pcap")
    ap.add_argument("--task", type=int, help="task id to follow")
    ap.add_argument("--head", type=int, default=25, help="first N packets to show")
    ap.add_argument("--out", help="write the excerpt to this file too")
    a = ap.parse_args()

    rows, t0 = decode_all(a.pcap)
    decoded = [r for r in rows if r[3] is not None]
    if not decoded:
        sys.exit("no RJDAP packets found")

    task = a.task
    if task is None:
        for r in decoded:
            if r[3].msg_type == P.TASK_RESULT and r[3].flags & P.FLAG_RETX:
                task = r[3].task_id
                break
    if task is None:
        for r in decoded:
            if r[3].msg_type == P.TASK_DISPATCH and r[3].attempt > 1:
                task = r[3].task_id
                break

    counts = {}
    for r in decoded:
        k = P.MSG_NAMES[r[3].msg_type]
        counts[k] = counts.get(k, 0) + 1
    retx = sum(1 for r in decoded if r[3].flags & P.FLAG_RETX)
    proxied = any(r[2].startswith(("worker->proxy", "proxy->")) for r in decoded)

    out = [f"RJDAP pcap excerpt: {a.pcap}",
           f"packets decoded: {len(decoded)}  (RETX flag set on {retx})",
           "per type: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())),
           "time is ms since the first RJDAP packet in the capture",
           ""]
    if proxied:
        out += ["This run used tests/lossy_proxy.py, so each packet appears once per leg.",
                "A packet seen on worker->proxy (or server->) with no matching copy on the",
                "next leg was dropped by the proxy.", ""]
    hdr = f"{'frame':>6} {'t (ms)':>10}  {'leg':14s} {'type':13s} fields"
    out += [f"--- first {a.head} packets ---", hdr]
    out += [fmt(r, t0) for r in rows[:a.head]]
    if task is not None:
        mine = [r for r in decoded if r[3].task_id == task
                and r[3].msg_type in (P.TASK_DISPATCH, P.TASK_RESULT, P.ACK_RESULT)]
        out += ["", f"--- every packet of task {task} ---", hdr]
        out += [fmt(r, t0) for r in mine]
        first = next((r for r in mine if r[3].flags & P.FLAG_RETX), None)
        if first is not None:
            out += ["", f"hex of frame {first[0]} (first retransmission of task {task}):",
                    " ".join(f"{b:02x}" for b in first[5][:P.HEADER_SIZE]) + "   <- 14-byte header",
                    " ".join(f"{b:02x}" for b in first[5][P.HEADER_SIZE:]) + "   <- payload"]
    text = "\n".join(out) + "\n"
    print(text)
    if a.out:
        os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"written to {a.out}")


if __name__ == "__main__":
    main()
