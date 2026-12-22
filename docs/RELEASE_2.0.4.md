# RAK HA Integration 2.0.4

- Additional manual actions from the bound vehicle source, including siren on/off and combined engine/heater start when supported.
- Existing phones can explicitly grant all additional manual commands in HA phone permissions without re-pairing; previous restrictions remain unchanged unless the administrator changes them. No automatic privilege expansion.
- Existing command confirmation, source readiness, registry ownership, automatic scenario allowlist, and retry policy are preserved.
- Stable publication requires exact-revision server and pinned Android compatibility CI, HACS validation, ZIP and SHA-256. Real vehicles were not tested.
