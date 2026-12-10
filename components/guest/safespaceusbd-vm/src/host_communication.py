import os
import time

VIRTIO_PORT_PATH = "/dev/virtio-ports/com.securepass.comm"


def send_to_host(message: str, non_blocking: bool = False):
    """
    Sends a message via virtio to the host system.
    Uses reliable retry/blocking mode by default so critical control messages
    (VM_READY, HID_INSPECTOR_READY) are never lost.
    """
    if non_blocking:
        if not os.path.exists(VIRTIO_PORT_PATH):
            return
        try:
            fd = os.open(VIRTIO_PORT_PATH, os.O_WRONLY | os.O_NONBLOCK)
            with os.fdopen(fd, "w") as f:
                f.write(message + "\n")
                f.flush()
        except Exception:
            pass
        return

    # Reliable send with short retries for control messages
    for _ in range(50):
        if os.path.exists(VIRTIO_PORT_PATH):
            try:
                with open(VIRTIO_PORT_PATH, "w") as f:
                    f.write(message + "\n")
                    f.flush()
                return
            except OSError:
                pass
        time.sleep(0.1)
