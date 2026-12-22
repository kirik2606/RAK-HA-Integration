# RAK HA Integration 2.0.4rc3

Expose an optional manual_command_actions capability for explicitly confirmed commands, independent of the vehicle session enum. Exact bound source, registry, permission, ledger, source policy and one-attempt checks remain mandatory. Older manual_session_actions and tecel_session_closed retain their semantics. Car RC8 enables the new behavior; prior Car releases remain limited by their own policy. Autonomous paths unchanged. No live command issued; synthetic tests and owner validation required.
