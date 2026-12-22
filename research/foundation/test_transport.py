"""Native QR selector serialization for HTTPS v2."""
import json
import unittest
from custom_components.rak_ha.qr_form import invitation_schema, invitation_text
from homeassistant.helpers import config_validation as cv
import probatio

class QRTests(unittest.TestCase):
    def test_native_selector_serialization(self):
        payload = {"pairing_version": 2, "invitation": "synthetic-only"}
        fields = probatio.to_field_list(invitation_schema(payload),
                                       custom_serializer=cv.custom_serializer)
        qr = fields[0]["selector"]["qr_code"]
        self.assertEqual(json.loads(qr["data"]), payload)
        self.assertEqual(qr["data"], invitation_text(payload))
        self.assertEqual(qr["scale"], 6)
        self.assertEqual(qr["error_correction_level"], "medium")


if __name__ == "__main__":
    unittest.main(verbosity=2)
