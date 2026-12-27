"""What the local files and the FFmpeg relay share: serving audio from this computer."""

import secrets
import socket
import threading
from http.server import ThreadingHTTPServer
from urllib.parse import quote, urlsplit

#: Every address served here starts with this, so that Shift+F knows one even
#: after NVDA restarted, and does not mistake another server on this computer.
ROUTE = "/sonosController/"
#: Connections answered at the same time; one speaker uses one or two.
MAX_CONNECTIONS = 32


def local_address(player):
    """This computer's address on the network that reaches ``player``."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect((player.ip_address, 1400))
        return route.getsockname()[0]


def new_route(name):
    """An address path nobody can guess, ending in ``name``."""
    return ROUTE + secrets.token_urlsafe(24) + "/" + quote(name, safe="")


def served_here(uri):
    """Whether ``uri`` is a file or a relayed stream the add-on serves, or once served."""
    try:
        return urlsplit(uri).path.startswith(ROUTE)
    except ValueError:
        return False


class Holder:
    """Which room plays what is served: the one it was started in, until another speaker fetches it.

    Music moved to another room is fetched by that room's speaker from then on.
    An Amp Multi has one address for all its rooms, so the room counts as well.
    """

    def __init__(self, player):
        self.room = player.uid
        self.address = player.ip_address
        self.client = None

    def held_by(self, player):
        moved = self.client not in (None, self.address)
        return (self.client or self.address) == player.ip_address and (moved or self.room == player.uid)


class Server(ThreadingHTTPServer):
    """An HTTP server on its own thread, bound to one address, with a limit on its connections."""

    daemon_threads = True
    block_on_close = False

    def __init__(self, address, handler, name):
        super().__init__((address, 0), handler)
        self.gate = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.thread = threading.Thread(target=self.serve_forever, name=name, daemon=True)
        self.thread.start()

    def process_request(self, request, client_address):
        if not self.gate.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.gate.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.gate.release()

    def close(self):
        self.shutdown()
        self.server_close()
        self.thread.join(timeout=1)
