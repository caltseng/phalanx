import functools
import http.client
import socket
import threading
import unittest

import browser_fixtures


class FixtureServerTest(unittest.TestCase):
    def test_connections_survive_an_accept_stall(self):
        """A page's parallel requests wait in the backlog instead of being refused."""
        handler = functools.partial(browser_fixtures.QuietHandler, directory=str(browser_fixtures.ROOT))
        server = browser_fixtures.QuietServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        connections = []
        self.addCleanup(lambda: [connection.close() for connection in connections])
        # Nothing accepts until serve_forever starts, which is the longest possible stall.
        for index in range(32):
            connection = http.client.HTTPConnection(*server.server_address, timeout=10)
            connections.append(connection)
            try:
                connection.connect()
            except (ConnectionError, socket.timeout) as error:
                self.fail(f"Connection {index + 1} was dropped while accept was stalled: {error!r}")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        for connection in connections:
            connection.request("GET", "/server/assets/operator-detail.js")
        for connection in connections:
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn(b"PhalanxOperatorDetail", response.read())


if __name__ == "__main__":
    unittest.main()
