"""Store URLs: which backend, and how to show one without its password."""

from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

# Oncer's own Postgres URL option, removed before the URL reaches libpq.
PREPARED_STATEMENTS_OPTION = "prepared_statements"
_POSTGRES_SCHEMES = ("postgresql", "postgres")


def is_postgres_url(url: str) -> bool:
    """True for `postgresql://...` and `postgres://...` URLs."""
    return urlsplit(url).scheme in _POSTGRES_SCHEMES


def split_postgres_url(url: str) -> tuple[str, bool]:
    """Return the URL for libpq and whether prepared statements are on.

    Oncer's own `prepared_statements` option is removed: libpq rejects options it
    doesn't know.
    """
    parts = urlsplit(url)
    if parts.scheme not in _POSTGRES_SCHEMES:
        raise ValueError(f"not a Postgres URL: {mask_url(url)}")
    query = parse_qsl(parts.query, keep_blank_values=True)
    choices = [value for name, value in query if name == PREPARED_STATEMENTS_OPTION]
    rest = [
        (name, value) for name, value in query if name != PREPARED_STATEMENTS_OPTION
    ]
    # quote, not quote_plus: libpq doesn't decode "+" as a space.
    conninfo = urlunsplit(parts._replace(query=urlencode(rest, quote_via=quote)))
    if not choices:
        return conninfo, True
    choice = choices[-1].lower()
    if choice not in ("true", "false"):
        raise ValueError(f"{PREPARED_STATEMENTS_OPTION} must be true or false")
    return conninfo, choice == "true"


def mask_url(url: str) -> str:
    """The URL with any password replaced by ***, safe to log or show."""
    parts = urlsplit(url)
    netloc = parts.netloc
    if parts.password is not None:
        userinfo, _, host = netloc.rpartition("@")
        user = userinfo.split(":", 1)[0]
        netloc = f"{user}:***@{host}"
    query = [
        (name, "***" if name == "password" else value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
    ]
    return urlunsplit(
        parts._replace(netloc=netloc, query=urlencode(query, safe="*", quote_via=quote))
    )


def mask_text(text: str, url: str) -> str:
    """`text` with every password from `url` replaced by ***."""
    parts = urlsplit(url)
    secrets = [parts.password] if parts.password else []
    secrets += [
        value
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
        if name == "password" and value
    ]
    for secret in secrets:
        text = text.replace(secret, "***")
    return text
