"""Finding a company mailbox's server (core/inbox.mx_host) when the first name server is dead.

13-Dec-2026: a laptop listed 10.0.0.1, which never answered, ahead of the router. dnspython asks the servers in turn, each for
`timeout`, until `lifetime`; with the two equal the second was never reached, and mx_host answered "" for every domain.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import inbox  # noqa: E402


class ADeadFirstNameServer(unittest.TestCase):
    def test_the_lookup_leaves_time_for_the_next_server(self):
        import dns.resolver
        asked = []

        class Record:
            preference, exchange = 0, "smtp.secureserver.net."

        class Resolver:
            def resolve(self, name, kind):
                asked.append((self.timeout, self.lifetime))
                return [Record()]

        with mock.patch.object(dns.resolver, "Resolver", Resolver):
            self.assertEqual(inbox.mx_host("acme.in"), "imap.secureserver.net")
        per_server, lifetime = asked[0]
        self.assertGreaterEqual(lifetime, 2 * per_server)


if __name__ == "__main__":
    unittest.main()
