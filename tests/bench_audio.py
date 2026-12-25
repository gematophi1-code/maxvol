"""Run from repo root with test_track.mp3 and ffmpeg on PATH. Local UDP only."""
import concurrent.futures
import json
import socket
import statistics
import struct
import threading
import time
from contextlib import ExitStack
from pathlib import Path

import discord
import psutil

N = 15
SECONDS = 60
HZ = 50
clock = time.perf_counter


def transmit(channel, source, address, barrier):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        barrier.wait(15)
        start = clock()
        late = total = 0
        for seq in range(SECONDS * HZ):
            data = source.read()
            if not data:
                raise RuntimeError("Unexpected EOF")
            deadline = start + seq / HZ
            time.sleep(max(0, deadline - clock()))
            late += clock() - deadline > .020
            header = struct.pack("!BBHII", 128, 120, seq, seq * 960, channel)
            total += sender.sendto(header + data, address)
        return total, late


def receive(sock):
    packets = set()
    total = 0
    sock.settimeout(4)
    while len(packets) < SECONDS * HZ:
        try:
            data = sock.recv(4096)
        except socket.timeout:
            break
        packets.add(struct.unpack_from("!H", data, 2)[0])
        total += len(data)
    return len(packets), total


def cpu_seconds(processes):
    return sum(sum(p.cpu_times()[:2]) for p in processes)


def run():
    parent = psutil.Process()
    print("Baseline CPU %", psutil.cpu_percent(interval=3), flush=True)
    with ExitStack() as stack:
        sources, sockets = [], []
        for i in range(N):
            sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            sock.bind(("127.0.0.1", 0))
            sockets.append(sock)
            source = discord.FFmpegOpusAudio("test_track.mp3", options="-vn")
            stack.callback(source.cleanup)
            sources.append(source)
        processes = [parent] + parent.children()
        assert len(processes) == N + 1
        barrier = threading.Barrier(N + 1)
        pool = stack.enter_context(concurrent.futures.ThreadPoolExecutor(2*N))
        receivers = [pool.submit(receive, sock) for sock in sockets]
        senders = [pool.submit(transmit, i, src, sockets[i].getsockname(), barrier)
                   for i, src in enumerate(sources)]
        previous = cpu_seconds(processes)
        psutil.cpu_percent()
        last = start = clock()
        barrier.wait(15)
        samples = []
        for tick in range(1, SECONDS + 1):
            time.sleep(max(0, start + tick - clock()))
            now = clock()
            current = cpu_seconds(processes)
            samples.append(dict(second=tick, host_cpu=psutil.cpu_percent(),
                test_cpu=100*(current-previous)/(now-last)/psutil.cpu_count(),
                rss_mib=sum(p.memory_info().rss for p in processes)/2**20,
                private_mib=sum(p.memory_info().private for p in processes)/2**20,
                available_mib=psutil.virtual_memory().available/2**20))
            previous, last = current, now
        sent, late = zip(*(f.result() for f in senders))
        received = [f.result() for f in receivers]
        report = dict(channels=N, seconds=SECONDS, sent_bytes=sum(sent),
                      received=received, late_over_20ms=sum(late), samples=samples)
        Path("audio-load.json").write_text(json.dumps(report, indent=2), encoding="utf8")
        for key in list(samples[0])[1:]:
            values = [s[key] for s in samples]
            print(key, "min/mean/max", *(round(f(values), 3) for f in
                                         (min, statistics.mean, max)))
        print("sent bytes", sum(sent), "late", sum(late), "received", received)
        assert all(n == HZ*SECONDS for n, _ in received)
        assert sum(b for _, b in received) == sum(sent)


if __name__ == "__main__":
    run()
