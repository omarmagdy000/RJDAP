import argparse
import heapq
import random
import selectors
import socket
import time


def main():  # Runs a pretend bad network between the workers and the hub.
    p = argparse.ArgumentParser(description="UDP impairment proxy for RJDAP tests")
    p.add_argument("--listen-port", type=int, default=9001)
    p.add_argument("--server", default="127.0.0.1:9000")
    p.add_argument("--loss", type=float, default=0.0,
                   help="drop probability for every packet, both directions")
    p.add_argument("--delay-up", type=float, default=0.0,
                   help="ms added to worker -> server packets")
    p.add_argument("--delay-down", type=float, default=0.0,
                   help="ms added to server -> worker packets")
    p.add_argument("--jitter", type=float, default=0.0,
                   help="+/- ms of random jitter on every delayed packet")
    p.add_argument("--dup", type=float, default=0.0,
                   help="probability of sending a packet twice")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--idle-exit", type=float, default=20.0)
    args = p.parse_args()

    host, port = args.server.rsplit(":", 1)
    server = (host, int(port))
    rng = random.Random(args.seed)

    listen = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    listen.bind(("127.0.0.1", args.listen_port))
    listen.setblocking(False)

    selector = selectors.DefaultSelector()
    selector.register(listen, selectors.EVENT_READ)
    upstream = {}
    client_of = {}
    queue = []
    counter = [0]
    stats = {"up": 0, "down": 0, "dropped": 0, "duplicated": 0}

    def schedule(send, data, delay_ms):  # Puts a packet in the queue to be sent after its delay.
        jitter = rng.uniform(-args.jitter, args.jitter) if args.jitter else 0.0
        due = time.monotonic() + max(0.0, delay_ms + jitter) / 1000.0
        heapq.heappush(queue, (due, counter[0], send, data))
        counter[0] += 1

    def forward(send, data, delay_ms, direction):  # Drops, copies or passes on one packet by chance.
        stats[direction] += 1
        if rng.random() < args.loss:
            stats["dropped"] += 1
            return
        copies = 1
        if rng.random() < args.dup:
            copies = 2
            stats["duplicated"] += 1
        for _ in range(copies):
            schedule(send, data, delay_ms)

    print(f"[proxy] 127.0.0.1:{args.listen_port} -> {args.server} "
          f"loss={args.loss} delay_up={args.delay_up}ms "
          f"delay_down={args.delay_down}ms jitter={args.jitter}ms "
          f"dup={args.dup} seed={args.seed}", flush=True)

    last_packet = time.monotonic()
    try:
        while time.monotonic() - last_packet < args.idle_exit:
            timeout = 0.02
            if queue:
                timeout = max(0.0, min(timeout, queue[0][0] - time.monotonic()))
            for key, _ in selector.select(timeout):
                sock = key.fileobj
                try:
                    data, addr = sock.recvfrom(2048)
                except (BlockingIOError, ConnectionResetError, OSError):
                    continue
                last_packet = time.monotonic()
                if sock is listen:
                    if addr not in upstream:
                        up = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                        up.connect(server)
                        up.setblocking(False)
                        upstream[addr] = up
                        client_of[up] = addr
                        selector.register(up, selectors.EVENT_READ)
                    up = upstream[addr]
                    forward(lambda d, s=up: s.send(d), data, args.delay_up, "up")
                else:
                    client = client_of[sock]
                    forward(lambda d, a=client: listen.sendto(d, a), data,
                            args.delay_down, "down")
            now = time.monotonic()
            while queue and queue[0][0] <= now:
                _, _, send, data = heapq.heappop(queue)
                try:
                    send(data)
                except OSError:
                    pass
    except KeyboardInterrupt:
        pass
    print(f"[proxy] up={stats['up']} down={stats['down']} "
          f"dropped={stats['dropped']} duplicated={stats['duplicated']}",
          flush=True)


if __name__ == "__main__":
    main()