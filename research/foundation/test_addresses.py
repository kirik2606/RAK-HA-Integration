"""Origin grammar consistency checks; no network calls."""
import unittest
from custom_components.rak_ha.addresses import valid_address


class AddressTests(unittest.TestCase):
    def test_allowed(self):
        for origin in ("http://homeassistant.local:8123", "http://192.168.1.2",
                       "https://[fd00::1]:8123/", "https://example.invalid",
                       "https://xn--bcher-kva.example"):
            self.assertTrue(valid_address(origin), origin)
        self.assertTrue(valid_address("https://example.invalid", external=True))

    def test_reject_ambiguous_origins(self):
        for origin in ("http://127.1", "http://2130706433", "http://0177.0.0.1",
                       "http://0x7f000001", "http://%31%32%37.0.0.1",
                       "http://example.invalid:", "http://a..b", "http://-a.example",
                       "http://[::1]junk", "http://[fe80::1%25eth0]",
                       "http://user:pass@example.invalid", "http://example.invalid/path",
                       "http://example.invalid?", "http://example.invalid#",
                       "http://example.invalid\\other", "http://bücher.example",
                       "http://example.invalid:65536", "ftp://example.invalid"):
            self.assertFalse(valid_address(origin), origin)
        self.assertFalse(valid_address("http://example.invalid", external=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
