#!/usr/bin/env python3
"""
qmp_client.py
-------------
Lightweight QEMU Machine Protocol (QMP) client used by SafeSpaceUSB
to dynamically hotplug USB devices into the isolated analysis VM.
"""

import json
import socket


class QMPClient:
    """Simple QMP (QEMU Machine Protocol) client over a UNIX domain socket."""

    def __init__(self, socket_path: str):
        self.socket_path = socket_path
        self.sock = None

    def connect(self) -> bool:
        """Connect to the QMP socket and negotiate capabilities."""
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(self.socket_path)

        # Read QMP greeting
        greeting = self._recv()
        print(f"[+] QMP greeting: {greeting.get('QMP', {}).get('version', {})}")

        # Negotiate capabilities
        self._send({"execute": "qmp_capabilities"})
        response = self._recv()

        if "error" in response:
            raise Exception(f"QMP capabilities negotiation failed: {response['error']}")

        print("[+] QMP connection established")
        return True

    def disconnect(self):
        """Close the QMP socket connection."""
        if self.sock:
            self.sock.close()
            self.sock = None

    def _send(self, command: dict):
        """Send a JSON QMP command."""
        data = json.dumps(command) + "\n"
        self.sock.sendall(data.encode())

    def _recv(self) -> dict:
        """Receive a JSON QMP response."""
        data = b""
        while True:
            chunk = self.sock.recv(4096)
            data += chunk
            if b"\n" in chunk:
                break

        lines = data.decode().strip().split("\n")
        for line in lines:
            if line:
                obj = json.loads(line)
                if "return" in obj or "error" in obj or "QMP" in obj:
                    return obj

        return json.loads(lines[-1]) if lines else {}

    def execute(self, command: str, **arguments):
        """Execute a QMP command with optional keyword arguments."""
        cmd = {"execute": command}
        if arguments:
            cmd["arguments"] = arguments

        self._send(cmd)
        response = self._recv()

        if "error" in response:
            raise Exception(f"QMP command failed: {response['error']}")

        return response.get("return")
