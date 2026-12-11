"""Native QR selector schema for the future administrator-only options flow.

The caller must enforce HA administrator authorization and avoid logging the
schema. No flow is registered here and no invitation is persisted.
"""
import json

import probatio
from homeassistant.helpers import selector


def invitation_text(invitation):
    """Serialize the exact QR payload for manual copying."""
    return json.dumps(invitation, ensure_ascii=True, separators=(",", ":"))


def invitation_schema(invitation):
    """The QR contains the same ephemeral invitation as the pairing module."""
    return probatio.Schema({
        probatio.Optional("qr"): selector.QrCodeSelector(
            selector.QrCodeSelectorConfig(
                data=invitation_text(invitation),
                scale=6,
                error_correction_level=selector.QrErrorCorrectionLevel.MEDIUM,
            )
        )
    })
