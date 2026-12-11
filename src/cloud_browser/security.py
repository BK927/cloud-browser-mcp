import http.client
import ipaddress
import re
import socket
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from .models import BrowserError

DNS_CHECK_METHOD = "CB-DNS-CHECK"
DNS_POLICY_HEADER = "X-Cloud-Browser-DNS-Policy"
DNS_POLICY_VERSION = "public-v1"


def public_document_csp(callback: str | None = None) -> str:
    """Only pass an already validated, exact OAuth callback from the server.

    CSP cannot enforce query equality (or redirect-path equality); OAuth still
    checks the full registered URI. Encode delimiters to prevent header/directive
    injection, and never add a wildcard or a scheme-wide source.
    """
    targets = "'self'"
    if callback is not None:
        parsed = urlsplit(callback)
        source = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        targets += " " + quote(source, safe=":/%[]")
    return f"default-src 'none'; form-action {targets}; frame-ancestors 'none'; base-uri 'none'"


SENSITIVE = re.compile(
    r"password|passwd|one.?time|otp|auth.?code|auth.?token|verification.?code|credit.?card|card.?number|cc-number|cc-csc|secret|api.?key|access.?token|refresh.?token|security.?answer|비밀번호|인증\s*(번호|코드)|일회용\s*(번호|코드)|카드\s*번호|보안\s*답변",
    re.I,
)
# Whitespace as JavaScript's \s defines it (Python's \s omits U+FEFF), and the same
# without line breaks. TOKEN, SECRET_ASSIGNMENT and AUTHORIZATION are kept identical to
# home-mcp web-read (Python and JS) so every reader masks the same text.
SPACE = r"\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
INLINE_SPACE = SPACE.replace(r"\n", "").replace(r"\r", "").replace(r"\u2028\u2029", "")
TOKEN = re.compile(
    (
        r"(?<![A-Za-z0-9_-])(?:"
        r"Bearer\s+(?=[A-Za-z0-9._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{20,}"
        r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
        r"|(?:sk-|ghp_|github_pat_)(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{20,})"
    ).replace(r"\s", "[" + SPACE + "]")
)
# ASCII \b, so a key glued to Hangul or other letters ("한password=") still matches.
SECRET_ASSIGNMENT = re.compile(
    r"""["']?(?a:\b(password|passwd|otp|cookie|api[_ -]?key|access[_ -]?token|refresh[_ -]?token|secret))["']?\s*[:=]\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;<>{}\[\]]+)""".replace(
        r"\s*", "[" + SPACE + "]*"
    ).replace(r"\s", SPACE),
    re.I,
)
# Consume at most a scheme plus one credential, without crossing a line or the next
# assignment. A scheme alone ("Basic", "Digest", ...) must not end the match, or the
# credential after it would leak.
AUTHORIZATION = re.compile(
    r"""["']?(?a:\b((?:proxy-)?authorization))["']?\h*[:=]\h*(?:(?:Basic|Bearer|Digest|Token|Negotiate)\h+|[A-Za-z][A-Za-z0-9_-]*\h+(?![A-Za-z_][A-Za-z0-9_-]*\h*[:=][^=\s,;<>{}\[\]]))?(?:"(?:\\.|[^"\\\r\n\u2028\u2029])*"|'(?:\\.|[^'\\\r\n\u2028\u2029])*'|[^\s,;<>{}\[\]"'])+""".replace(
        r"\h", "[" + INLINE_SPACE + "]"
    ).replace(r"\s", SPACE),
    re.I | re.A,
)


def redact(text: str) -> str:
    text = AUTHORIZATION.sub(lambda m: m.group(1) + "=[REDACTED]", text)
    return SECRET_ASSIGNMENT.sub(
        lambda m: m.group(1) + "=[REDACTED]", TOKEN.sub("[REDACTED]", text)
    )


def redact_tree(value):
    """Scrub nested observation metadata as well as top-level strings."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_tree(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_tree(item) for key, item in value.items()}
    return value


def reader_safe_url(url: str) -> str:
    """Preserve public navigation parameters while withholding authentication values."""
    # Names that also carry public navigation values (a stock `code=005930`, a news
    # section `sid=105`, a talk `session=3`): only these keep a short numeric value.
    ambiguous_keys = {
        "code",
        "state",
        "key",
        "sid",
        "session",
        "sess",
    }
    # Credential names: withheld whatever the value looks like, because one-time
    # codes and PINs are exactly the short numbers the exception above keeps.
    whole_secret_keys = {
        "sig",
        "auth",
        "nonce",
        "ticket",
        "assertion",
        "credential",
        "credentials",
    }
    part_secret_keys = {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "authorization",
        "sessionid",
        "password",
        "passwd",
        "pwd",
        "secret",
        "signature",
        "apikey",
        "api_key",
        "otp",
        "pin",
        "passcode",
        "jwt",
        "saml",
        "samlresponse",
        "x_amz_signature",
        "x_amz_credential",
        "x_amz_security_token",
    }
    compound_secret_keys = {key for key in part_secret_keys if "_" in key} | {
        "session_id",
        "saml_response",
        "auth_code",
        "otp_code",
        "verification_code",
        "verify_code",
        "confirm_code",
        "access_code",
        "security_code",
    }
    try:
        p = urlsplit(url)
        host = p.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        if p.port:
            host += f":{p.port}"

        def public_value(key, value):
            separated = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
            parts = re.split(r"[^a-z0-9]+", separated.casefold())
            normalized = "_".join(parts)
            credential_key = (
                normalized in whole_secret_keys
                or any(part in part_secret_keys for part in parts)
                or any(f"_{key}_" in f"_{normalized}_" for key in compound_secret_keys)
            )
            ambiguous_key = normalized in ambiguous_keys
            if (
                credential_key
                or (ambiguous_key and not re.fullmatch(r"[0-9]{1,6}", value))
                or TOKEN.search(value)
                or SECRET_ASSIGNMENT.search(value)
                or re.search(r"[A-Za-z0-9_-]{40,}", value)
                or len(value) > 1000
            ):
                return "[REDACTED]"
            return value

        query = urlencode(
            [(redact(k), public_value(k, v)) for k, v in parse_qsl(p.query, keep_blank_values=True)]
        )
        # Keep exactly the existing fragment policy, including hash-route queries.
        fragment = urlsplit(safe_url(url)).fragment
        return urlunsplit((p.scheme, host, redact(p.path), query, fragment))
    except ValueError:
        return "[invalid URL]"


def safe_url(url: str) -> str:
    try:
        p = urlsplit(url)
        host = p.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        if p.port:
            host += f":{p.port}"
        # Preserve ordinary navigation/search parameters, not arbitrary opaque
        # server parameters or authentication material. Never preserve userinfo.
        public_keys = {
            "q",
            "query",
            "search",
            "search_query",
            "p",
            "page",
            "sort",
            "order",
            "filter",
            "id",
            "v",
            "t",
            "lang",
            "tab",
            "view",
            "category",
            "tag",
        }

        def public_value(key, value):
            # DCInside's public article number is navigation data, not a token.
            # Keep this exception origin/path/type-bound; unknown keys stay redacted.
            public_article_number = (
                key == "no"
                and p.scheme == "https"
                and p.hostname == "gall.dcinside.com"
                and p.port in (None, 443)
                and p.path in {"/board/view/", "/mgallery/board/view/", "/mini/board/view/"}
                and re.fullmatch(r"[0-9]{1,12}", value) is not None
            )
            if (
                (key.casefold() not in public_keys and not public_article_number)
                or len(value) > 1000
                or TOKEN.search(value)
                or SECRET_ASSIGNMENT.search(value)
                or re.search(r"[A-Za-z0-9_-]{40,}", value)
            ):
                return "[REDACTED]"
            return value

        query = urlencode(
            [(redact(k), public_value(k, v)) for k, v in parse_qsl(p.query, keep_blank_values=True)]
        )
        fragment = p.fragment
        if (
            len(fragment) > 1000
            or re.search(
                r"token|auth|session|password|secret|(?:^|[?&])code=|[A-Za-z0-9_-]{40,}",
                fragment,
                re.I,
            )
            or TOKEN.search(fragment)
        ):
            fragment = ""
        elif "?" in fragment:
            anchor, values = fragment.split("?", 1)
            fragment = (
                anchor
                + "?"
                + urlencode(
                    [(k, public_value(k, v)) for k, v in parse_qsl(values, keep_blank_values=True)]
                )
            )
        elif "=" in fragment:
            fragment = ""
        return urlunsplit((p.scheme, host, redact(p.path), query, fragment))
    except ValueError:
        return "[REDACTED URL]"


def _public_ip(value: str) -> bool:
    ip = ipaddress.ip_address(value)
    if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        # Reject translation/tunneling ranges (NAT64, IPv4-mapped, 6to4,
        # Teredo) that can conceal an otherwise denied IPv4 destination.
        return ip in ipaddress.ip_network("2000::/3") and not ip.sixtofour and not ip.teredo
    return True


class _AddressValidationError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__("Destination is not globally routable")


def public_addresses(host: str, port: int) -> list[str]:
    addresses = sorted({r[4][0] for r in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)})

    if not addresses:
        raise _AddressValidationError("unresolved")
    if any(not _public_ip(ip) for ip in addresses):
        raise _AddressValidationError("private_address")
    return addresses


def _proxy_dns_check(host: str, port: int, proxy: str):
    """DNS-only preflight at the operator-owned egress; never contact the site.

    This is not a reusable authorization: actual proxy requests resolve, validate
    every result, and pin a numeric destination independently on every connection.
    """
    connection = None
    try:
        endpoint = urlsplit(proxy)
        if (
            endpoint.scheme != "http"
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.password is not None
            or endpoint.path not in ("", "/")
            or endpoint.query
            or endpoint.fragment
        ):
            raise ValueError("Unsupported egress validation endpoint")
        hostname = host.encode("idna").decode("ascii")
        authority = f"[{hostname}]:{port}" if ":" in hostname else f"{hostname}:{port}"
        connection = http.client.HTTPConnection(endpoint.hostname, endpoint.port or 80, timeout=5)
        connection.request(
            DNS_CHECK_METHOD,
            authority,
            headers={"Host": authority, "Connection": "close", "Content-Length": "0"},
        )
        result = connection.getresponse()
        if result.getheader(DNS_POLICY_HEADER) != DNS_POLICY_VERSION:
            raise ValueError("Egress does not provide the required DNS policy")
        status = result.status
        if status not in (204, 403):
            raise ValueError("Egress validation unavailable")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise BrowserError(
            "EGRESS_UNAVAILABLE",
            "Required egress DNS validation is unavailable; no navigation performed",
        ) from exc
    finally:
        if connection is not None:
            connection.close()
    if status == 403:
        raise BrowserError(
            "INVALID_URL", "Egress rejected the destination", reason="egress_rejected"
        )


def validate_url(url: str, *, dns_proxy: str | None = None):
    reason = "missing" if not url else "scheme"
    try:
        p = urlsplit(url)
        if p.scheme not in ("http", "https"):
            raise ValueError("Only HTTP(S) URLs without credentials are supported")
        reason = "missing"
        if not p.hostname:
            raise ValueError("URL requires a host")
        reason = "credentials"
        if p.username is not None or p.password is not None:
            raise ValueError("Only HTTP(S) URLs without credentials are supported")
        reason = "port"
        if p.port not in (None, 80, 443):
            raise ValueError("Only ports 80 and 443 are supported")
        try:
            literal = ipaddress.ip_address(p.hostname)
        except ValueError:
            literal = None
        reason = "private_address"
        if literal is not None and not _public_ip(str(literal)):
            raise ValueError("Private or unsupported IP literal")
        port = p.port or (443 if p.scheme == "https" else 80)
        if dns_proxy:
            _proxy_dns_check(p.hostname, port, dns_proxy)
        else:
            public_addresses(p.hostname, port)
    except (ValueError, OSError) as exc:
        raise BrowserError(
            "INVALID_URL",
            "URL is unsupported, unresolved or targets a private network",
            reason="unresolved"
            if isinstance(exc, OSError)
            else exc.reason
            if isinstance(exc, _AddressValidationError)
            else reason,
        ) from exc


def origin(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"
