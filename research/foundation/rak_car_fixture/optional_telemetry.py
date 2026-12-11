"""Synthetic public catalog, deliberately includes invalid and foreign entries."""
OPTIONAL_TELEMETRY = {
    "future_metric": ("Future metric", "future_metric", "number", "mdi:gauge", True),
    "heater_state": ("Heater State", "heater", "text", "mdi:radiator", True),
    "gps_satellites": ("GPS satellites", "geo_ext.gnss_sat_gps", "nonnegative", "mdi:satellite", True),
    "battery_percent_new": ("Battery percent", "battery_percent_new", "percent", "mdi:battery", True),
    "foreign_metric": ("Foreign metric", "foreign_metric", "number", "mdi:gauge", True),
    "not_discovered": ("Not discovered", "not_discovered", "number", "mdi:gauge", True),
    "private_token": ("Forbidden", "token", "text", "mdi:gauge", True),
    "speed": ("Collision", "speed", "number", "mdi:gauge", True),
}
