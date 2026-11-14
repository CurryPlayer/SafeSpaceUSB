import os

VIRTIO_PORT_PATH = "/dev/virtio-ports/com.securepass.comm"


def send_to_host(message: str):
    """
    Sends a message via virtio to host system in non-blocking mode.
    Will never hang or crash if host is not actively reading.
    """
    if not os.path.exists(VIRTIO_PORT_PATH):
        return
    try:
        fd = os.open(VIRTIO_PORT_PATH, os.O_WRONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "w") as f:
            f.write(message + "\n")
            f.flush()
    except Exception:
        pass
