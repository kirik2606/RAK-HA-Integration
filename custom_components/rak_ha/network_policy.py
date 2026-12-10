"""Network admission policy after HA's own forwarded middleware.

Plain HTTP is allowed only for a direct, local socket peer. HTTPS may
arrive directly or through an explicitly trusted HA proxy that supplies
both forwarded address and scheme. Header values alone never grant trust.
Home Assistant Cloud remains unverified and is denied here.
"""
from ipaddress import ip_address, ip_network

LOCAL_NETWORKS = tuple(ip_network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
    "::1/128", "fc00::/7",
))


def address(value):
    try:
        addr = ip_address(value)
        if getattr(addr, "ipv4_mapped", None):
            addr = addr.ipv4_mapped
        return addr
    except (ValueError, TypeError):
        return None


def local_peer(value):
    addr = address(value)
    return str(addr) if addr is not None and any(addr in net for net in LOCAL_NETWORKS) else None


def network_peer(request, trusted_proxies, *, cloud=False, mobile=False):
    """Return canonical peer identity or None; no raw forward-header parsing."""
    if cloud or request.transport is None:
        return None
    socket = request.transport.get_extra_info("peername")
    if not isinstance(socket, tuple) or not socket:
        return None
    connected = address(socket[0])
    client = address(request.remote)
    if connected is None or client is None:
        return None
    headers = request.headers
    if "Forwarded" in headers:
        return None
    trusted = any(connected in net for net in trusted_proxies)
    forwarded = any(name in headers for name in (
        "X-Forwarded-For", "X-Forwarded-Proto", "X-Forwarded-Host",
    ))
    if forwarded:
        # HA has already checked trusted_proxies and normalized request.remote
        # and request.scheme. Missing XFF must not bypass that middleware.
        if (not trusted or not headers.getall("X-Forwarded-For", [])
                or not headers.getall("X-Forwarded-Proto", [])
                or request.scheme != "https"):
            return None
        return str(client)
    # For the independently encrypted mobile endpoint, a broad trusted
    # subnet alone must not classify every directly connected LAN phone as
    # a proxy. Keep exact proxy addresses and forwarded requests strict.
    # This exception never applies to administrative/browser authorization.
    if connected != client:
        return None
    if trusted:
        explicit_proxy = any(connected in net and net.prefixlen == net.max_prefixlen
                             for net in trusted_proxies)
        if not mobile or explicit_proxy or local_peer(str(client)) is None:
            return None
    if request.scheme == "https" and request.transport.get_extra_info("ssl_object") is not None:
        return str(client)
    if request.scheme == "http" and request.transport.get_extra_info("ssl_object") is None:
        return local_peer(str(client))
    return None


def trusted_admin_context(request, trusted_proxies, *, cloud=False):
    """Owner-approved local admin HTTP or validated HTTPS.

    The browser's HTTP session and initial QR are not encrypted; use only
    a trusted LAN. The phone's independent inner TLS remains mandatory.
    """
    if request is None:
        return False
    peer = network_peer(request, trusted_proxies, cloud=cloud)
    if peer is None:
        return False
    # network_peer already rejects non-local or proxied plaintext HTTP.
    return request.scheme == "https" or (
        request.scheme == "http" and local_peer(peer) is not None)
