# RAK Car Integration source (development)

Draft additive adapter for the independent RAK Car Integration (`rak_car`). The existing vehicle source remains supported and existing entry identities, authorizations, execution scope and wire schema are unchanged. A new binding records the explicit source domain and still verifies the exact HA device, config entry, platform and unique ID. Both live sources claiming the same vehicle ID are rejected, rather than silently selecting one. The new source is not automatically substituted for an existing binding. 

Migration requires the owner to stop the previous source, review the new vehicle and explicitly set up a new RAK HA binding; existing phones, scenario permissions and automations do not transfer automatically. Test migration and rollback before release. This is a draft PR only; no stable release or live command test. The vehicle source remains an independent, unofficial integration.
