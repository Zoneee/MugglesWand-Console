"""Loopback protocol 2 motion stream and synthetic frame fixtures."""
import json
import queue
import socket
import threading
import time

from console.capture.raw_preprocessing import PROFILE_HASH, PROFILE_ID


def frame(seq, strength=.04, **changes):
    return {"stream_id": "s", "seq": seq, "t_us": seq * 10000,
            "gx": strength, "gz": strength / 2, "dropped": 0, "flags": 0, **changes}


class LocalV2Wand:
    def __init__(self, *, hello_delay=0):
        self.hello_delay = hello_delay
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.listener.settimeout(4)
        self.port = self.listener.getsockname()[1]
        self.commands, self.errors = [], []
        self.outbound = queue.Queue()
        self.started = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self):
        try:
            connection, _ = self.listener.accept()
            with connection:
                connection.settimeout(.03)
                if self.hello_delay:
                    time.sleep(self.hello_delay)
                hello = {"type": "hello", "protocol": 2, "capture_preprocess": PROFILE_ID,
                         "capture_preprocess_hash": PROFILE_HASH, "model_preprocess": "legacy100-v1"}
                encoded = (json.dumps(hello) + "\n").encode()
                connection.sendall(encoded[:11])
                connection.sendall(encoded[11:])
                pending = b""
                while True:
                    try:
                        outbound = self.outbound.get_nowait()
                    except queue.Empty:
                        outbound = b""
                    if outbound is None:
                        return
                    if outbound:
                        connection.sendall(outbound)
                    try:
                        chunk = connection.recv(4096)
                    except socket.timeout:
                        continue
                    if not chunk:
                        return
                    pending += chunk
                    while b"\n" in pending:
                        line, pending = pending.split(b"\n", 1)
                        command = json.loads(line)
                        self.commands.append(command)
                        if command["type"] == "start":
                            connection.sendall(b'{"type":"started","stream_id":"s"}\n')
                            self.started.set()
                        elif command["type"] == "ping":
                            connection.sendall(b'{"type":"pong"}\n')
                        elif command["type"] == "stop":
                            return
        except Exception as error:
            self.errors.append(error)
        finally:
            self.listener.close()

    def send_frames(self, values):
        self.outbound.put(b"".join((json.dumps({"type": "sample", **value}) + "\n").encode() for value in values))

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.outbound.put(None)
        self.thread.join(4)
        if self.thread.is_alive():
            raise AssertionError("local V2 server failed to stop")
        if self.errors:
            raise self.errors[0]
