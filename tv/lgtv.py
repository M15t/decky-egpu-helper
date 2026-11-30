"""Wake an LG webOS TV over the network and switch it to the Ally's HDMI input.

The RX cards have no HDMI-CEC, so the TV is driven over SSAP (wss://<tv>:3001)
instead. Standard library only: the plugin runs on SteamOS's system Python.
"""
import base64
import json
import os
import socket
import ssl
import struct
import time

PORT = 3001
ARP = "/proc/net/arp"
PERMISSIONS = [
    "CONTROL_INPUT_TV", "CONTROL_POWER", "LAUNCH", "READ_APP_STATUS",
    "READ_INPUT_DEVICE_LIST", "READ_POWER_STATE", "READ_RUNNING_APPS",
]
PAIR_TIMEOUT_SEC = 60


class TvError(Exception):
    pass


class Socket:
    """Just enough of a WebSocket client for SSAP."""

    def __init__(self, host, timeout=5):
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # webOS serves a self-signed certificate.
        self.sock = context.wrap_socket(socket.create_connection((host, PORT), timeout=timeout), server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((
            f"GET / HTTP/1.1\r\nHost: {host}:{PORT}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            head += self._read(1)
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            raise TvError(status.decode(errors="replace"))
        self.count = 0

    def close(self):
        self.sock.close()

    def _read(self, size):
        data = b""
        while len(data) < size:
            chunk = self.sock.recv(size - len(data))
            if not chunk:
                raise TvError("TV closed the connection")
            data += chunk
        return data

    def send(self, message):
        data = json.dumps(message).encode()
        size = len(data)
        if size < 126:
            header = bytes([0x81, 0x80 | size])
        elif size < 65536:
            header = struct.pack("!BBH", 0x81, 0x80 | 126, size)
        else:
            header = struct.pack("!BBQ", 0x81, 0x80 | 127, size)
        mask = os.urandom(4)
        self.sock.sendall(header + mask + bytes(byte ^ mask[i % 4] for i, byte in enumerate(data)))

    def receive(self):
        message = b""
        while True:
            first, second = self._read(2)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack("!H", self._read(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", self._read(8))[0]
            payload = self._read(size)
            opcode = first & 0x0F
            if opcode == 8:
                raise TvError("TV closed the connection")
            if opcode in (0, 1, 2):
                message += payload
                if first & 0x80:
                    return json.loads(message)

    def call(self, uri, payload=None):
        self.count += 1
        request = f"r{self.count}"
        self.send({"id": request, "type": "request", "uri": uri, "payload": payload or {}})
        while True:
            reply = self.receive()
            if reply.get("id") == request:
                if reply.get("type") == "error":
                    raise TvError(reply.get("error") or "request failed")
                return reply.get("payload", {})


def connect(host, key=None, timeout=5):
    """Register with the TV. Without a key the TV shows a pairing prompt.

    Returns the socket and the key the TV accepted.
    """
    tv = Socket(host, timeout=PAIR_TIMEOUT_SEC if key is None else timeout)
    try:
        payload = {"pairingType": "PROMPT", "manifest": {"manifestVersion": 1, "permissions": PERMISSIONS}}
        if key:
            payload["client-key"] = key
        tv.send({"id": "register", "type": "register", "payload": payload})
        while True:
            reply = tv.receive()
            if reply.get("type") == "registered":
                return tv, reply["payload"]["client-key"]
            if reply.get("type") == "error":
                raise TvError(reply.get("error") or "pairing rejected")
    except (OSError, TvError):
        tv.close()
        raise


def neighbors():
    """(ip, mac) pairs from the kernel's ARP table."""
    try:
        lines = open(ARP).read().splitlines()[1:]
    except OSError:
        return []
    pairs = []
    for line in lines:
        fields = line.split()
        if len(fields) >= 4 and fields[3] != "00:00:00:00:00:00":
            pairs.append((fields[0], fields[3].lower()))
    return pairs


def answers(ip):
    try:
        socket.create_connection((ip, PORT), timeout=0.5).close()
        return True
    except OSError:
        return False


def local_prefix():
    # A UDP connect sends nothing; it only picks the outgoing interface address.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect(("192.0.2.1", 9))
        return sock.getsockname()[0].rsplit(".", 1)[0]


def find_tv():
    """The first host on the LAN that answers on the SSAP port, as (ip, mac)."""
    for ip, mac in neighbors():
        if answers(ip):
            return ip, mac
    # The TV may not be in the ARP table yet: sweep the /24 this device is on.
    from concurrent.futures import ThreadPoolExecutor
    prefix = local_prefix()
    candidates = [f"{prefix}.{host}" for host in range(1, 255)]
    with ThreadPoolExecutor(64) as pool:
        for ip, found in zip(candidates, pool.map(answers, candidates)):
            if found:
                return ip, mac_for(ip)
    return None


def foreground(tv):
    return tv.call("ssap://com.webos.applicationManager/getForegroundAppInfo").get("appId")


def inputs(tv):
    return tv.call("ssap://tv/getExternalInputList").get("devices", [])


def pair(host=None):
    """Pair with the TV and pick the input it shows now as the Ally's input."""
    found = (host, mac_for(host)) if host else find_tv()
    if not found:
        raise TvError("No LG TV found on the network")
    host, mac = found
    tv, key = connect(host)
    try:
        app = foreground(tv)
        current = next((item["id"] for item in inputs(tv) if item.get("appId") == app), None)
    finally:
        tv.close()
    return {"ip": host, "mac": mac, "key": key, "input": current}


def mac_for(host):
    return next((mac for ip, mac in neighbors() if ip == host), None)


def wake_packet(mac, host):
    packet = b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        # Some access points drop broadcasts from Wi-Fi clients; the unicast copy reaches
        # the TV while the ARP entry for it is still cached.
        for address in ("255.255.255.255", host.rsplit(".", 1)[0] + ".255", host):
            for port in (9, 7):
                try:
                    sock.sendto(packet, (address, port))
                except OSError:
                    continue


def wake(tv_config, timeout=120):
    """Power the TV on and show the Ally's input. Returns what was done."""
    host, mac, key = tv_config["ip"], tv_config.get("mac"), tv_config["key"]
    deadline = time.monotonic() + timeout
    tv = None
    error = None
    while time.monotonic() < deadline:
        if mac:
            try:
                wake_packet(mac, host)
            except OSError:
                pass
        try:
            tv, _ = connect(host, key, timeout=1)
            # Once the TV answers it is waking; poll the same connection until the screen is on.
            while time.monotonic() < deadline:
                state = tv.call("ssap://com.webos.service.tvpower/power/getPowerState")
                if state.get("state") == "Active":
                    break
                if mac and state.get("processing") != "Screen On":
                    wake_packet(mac, host)
                time.sleep(0.5)
            else:
                raise TvError("still in standby")
            break
        except (OSError, TvError, ValueError) as failure:
            if tv:
                tv.close()
            tv, error = None, failure
        time.sleep(1)
    if tv is None:
        raise TvError(f"TV did not turn on: {error or 'still in standby'}")
    try:
        while True:
            devices = inputs(tv)
            wanted = tv_config.get("input")
            target = next((item for item in devices if item["id"] == wanted), None) if wanted else \
                next((item for item in devices if item.get("connected")), None)
            if target:
                if foreground(tv) == target.get("appId"):
                    return f"TV already on {target['id']}"
                tv.call("ssap://tv/switchInput", {"inputId": target["id"]})
                return f"TV switched to {target['id']}"
            if time.monotonic() >= deadline:
                return "TV on; no connected HDMI input"
            time.sleep(2)
    finally:
        tv.close()
