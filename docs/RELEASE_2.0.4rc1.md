# RAK HA Integration 2.0.4rc1

Review candidate based on v2.0.3. Adds optional manual_session_actions capability and a registry-bound, permission-checked explicit manual adapter for RAK Car 2.0.1-rc.2. One command attempt through the existing prepare/execute ledger; no automatic replay or scenario changes. An unavailable or unconfirmed vehicle is not represented as online. Existing profiles, pairing and HTTPS operations are unchanged. Provider semantics remain provisional; no live commands tested. Full CI is required before publication.
