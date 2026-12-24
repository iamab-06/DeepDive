import ipaddress
from urllib.parse import urlparse

from app.permissions.models import PermissionPolicy

_ALLOWED_SCHEMES = {"http", "https"}


def _host_matches_domain(host: str, domain: str) -> bool:
    host = host.lower().rstrip(".")
    domain = domain.lower().lstrip(".").rstrip(".")
    return host == domain or host.endswith(f".{domain}")


def validate_url(url: str, policy: PermissionPolicy) -> tuple[bool, str, str]:
    """Deterministically validate a destination URL.

    Returns:
        (is_allowed, rule_id, reason)
    """
    raw = (url or "").strip()
    if not raw:
        return False, "url_empty", "Destination URL is empty."

    try:
        parsed = urlparse(raw)
    except Exception:
        return False, "url_parse_error", "Destination URL could not be parsed."

    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        return False, "url_blocked_scheme", f"Blocked URL scheme '{scheme or 'none'}'. Only http/https allowed."

    if parsed.username or parsed.password:
        return False, "url_embedded_credentials", "URLs containing embedded credentials are blocked."

    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False, "url_missing_host", "Destination URL is missing a hostname."

    # Explicitly block cloud metadata hostnames/IPs regardless of allow_localhost.
    for blocked in policy.blocked_domains:
        if _host_matches_domain(host, blocked):
            return False, "url_blocked_domain", f"Domain '{host}' is blocked by security policy."

    # Check IP literals (block loopback/private/link-local/metadata unless permitted).
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        if ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            return False, "url_unsafe_ip", f"IP address '{host}' is blocked by security policy."
        if ip.is_loopback:
            if not policy.allow_localhost:
                return False, "url_loopback_blocked", "Loopback addresses are blocked by policy."
        elif ip.is_private:
            return False, "url_private_ip_blocked", f"Private IP address '{host}' is blocked by policy."
    elif host == "localhost" and not policy.allow_localhost:
        return False, "url_localhost_blocked", "Localhost destinations are blocked by policy."

    if policy.allowed_domains:
        if not any(_host_matches_domain(host, d) for d in policy.allowed_domains):
            return (
                False,
                "url_not_in_allowlist",
                f"Domain '{host}' is outside the permitted domain allowlist.",
            )

    return True, "url_allowed", f"URL destination '{host}' is permitted."
