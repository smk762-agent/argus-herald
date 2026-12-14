"""Property tests for OAuth 1.0a signing and for pasted post URLs (#89).

Signing is a differential test: ``oauthlib`` (a dev dependency, used only here) is a second implementation of
RFC 5849, and the two must build the same signature base string and the same HMAC-SHA1 signature for any
method, URL and parameters. Percent-encoding must round-trip and use only the characters section 3.6 allows.
A post URL that is accepted comes back in a form that is accepted again, unchanged."""

from __future__ import annotations

import ipaddress
import re
from types import SimpleNamespace
from urllib.parse import quote, quote_plus, unquote, urlsplit

import pytest
from hypothesis import assume, example, given
from hypothesis import strategies as st
from oauthlib.oauth1.rfc5849 import signature as rfc5849
from oauthlib.oauth1.rfc5849 import utils as rfc5849_utils

from argus_herald.oauth1 import percent, sign, signature_base
from argus_herald.workflow import ReviewError, post_url

any_text = st.text(st.characters(codec="utf-8", exclude_categories=["Cs"]), max_size=40)

# ── percent-encoding ────────────────────────────────────────────────────────


@given(any_text)
@example("Hello Ladies + Gentlemen, a signed OAuth request!")
@example("~-._ /%+&=")
def test_percent_round_trips_and_uses_only_unreserved_characters(value: str) -> None:
    encoded = percent(value)
    assert unquote(encoded) == value
    assert re.fullmatch(r"(?:[A-Za-z0-9\-._~]|%[0-9A-F]{2})*", encoded)
    assert encoded == rfc5849_utils.escape(value)


# ── the signature ───────────────────────────────────────────────────────────

methods = st.sampled_from(["GET", "POST", "post", "Put", "DELETE", "patch"])
schemes = st.sampled_from(["https", "http", "HTTPS", "Http"])
names = st.from_regex(r"[A-Za-z0-9]{1,8}(-[A-Za-z0-9]{1,4})?(\.[A-Za-z]{2,6}){0,2}", fullmatch=True)
ipv4 = st.ip_addresses(v=4).map(str)
ipv6 = st.ip_addresses(v=6).map(lambda ip: f"[{ipaddress.IPv6Address(int(ip))}]")  # as a browser writes it
hosts = st.one_of(names, names, ipv4, ipv6)
ports = st.one_of(st.just(""), st.sampled_from([":80", ":443", ":8080"]), st.integers(1, 65535).map(":{}".format))
userinfo = st.sampled_from(["", "", "", "user@", "user:secret@"])
# A path segment: unreserved characters, percent-escapes, and the sub-delimiters a path may hold as they are.
segments = st.lists(st.sampled_from([*"abzAZ019-._~;=:@!$'()*+,", "%20", "%2F", "%C3%A9"]), max_size=10).map("".join)
paths = st.one_of(st.just(""), st.lists(segments, min_size=1, max_size=4).map(lambda parts: "/" + "/".join(parts)))
query_pairs = st.one_of(
    st.tuples(any_text, any_text).map(lambda kv: f"{quote_plus(kv[0])}={quote_plus(kv[1])}"),
    st.tuples(any_text, any_text).map(lambda kv: f"{quote(kv[0], safe='')}={quote(kv[1], safe='')}"),
    st.from_regex(r"[a-z]{1,5}", fullmatch=True),  # a name with no "="
    st.sampled_from(["a=1", "a=2", "a=", "b=%20+", "z=%7E~"]),
)
queries = st.lists(query_pairs, max_size=5).map("&".join)
fragments = st.sampled_from(["", "", "#top", "#a=b&c=d"])


@st.composite
def urls(draw: st.DrawFn) -> str:
    query = draw(queries)
    return (
        f"{draw(schemes)}://{draw(userinfo)}{draw(hosts)}{draw(ports)}{draw(paths)}"
        f"{'?' + query if query else ''}{draw(fragments)}"
    )


not_absolute = st.sampled_from(
    ["", "/1.1/statuses/update.json", "api.x.com/2/tweets", "https:///2/tweets", "//x.com/a"]
)
keys = any_text.filter(lambda key: key != "oauth_signature")  # the signature never signs itself
# The reference percent-decodes the value of any oauth_* parameter (it expects them from a header); herald
# signs every value as given, which is what the test compares, so those values carry no "%" here.
params = st.dictionaries(keys, any_text, max_size=6).filter(
    lambda pairs: not any(key.startswith("oauth_") and "%" in value for key, value in pairs.items())
)
secrets = st.text(st.characters(codec="utf-8", exclude_categories=["Cs"]), max_size=30)


def _reference_base(method: str, url: str, params: dict[str, str]) -> str:
    collected = rfc5849.collect_parameters(uri_query=urlsplit(url).query, body=list(params.items()), headers=None)
    return rfc5849.signature_base_string(method, rfc5849.base_string_uri(url), rfc5849.normalize_parameters(collected))


@given(method=methods, url=urls(), params=params, consumer_secret=secrets, token_secret=secrets)
@example(
    method="POST",
    url="https://api.twitter.com/1.1/statuses/update.json?include_entities=true",
    params={"status": "Hello Ladies + Gentlemen, a signed OAuth request!", "oauth_nonce": "kYjzVBB8Y0ZFabxSWbWovY3uYSQ2pTgmZeNu2VS4cg"},
    consumer_secret="kAcSOqF21Fu85e7zjz7ZN2U4ZRhfV3WpwPAoE3Z7kBw",
    token_secret="LswwdoUaIvS8ltyTt5jkRh4J50vUPVVHtR2YPi5kE",
)  # fmt: skip
@example(method="get", url="HTTP://Example.COM:80", params={}, consumer_secret="", token_secret="")
@example(
    method="GET", url="https://example.com:443/r%20v/X?id=123", params={"a": "b"}, consumer_secret="s", token_secret=""
)
# Pinned (#89): a ";" in the last path segment is part of the path that is signed.
@example(method="GET", url="https://example.com/a/b;v=1", params={}, consumer_secret="s", token_secret="t")
def test_signature_agrees_with_a_second_rfc5849_implementation(
    method: str, url: str, params: dict[str, str], consumer_secret: str, token_secret: str
) -> None:
    # The reference drops a ";" that ends the path with nothing after it; the path that is requested keeps it.
    assume(not re.search(r"/[^/;]*;$", urlsplit(url).path))
    base = _reference_base(method, url, params)
    assert signature_base(method, url, params) == base
    client = SimpleNamespace(client_secret=consumer_secret, resource_owner_secret=token_secret)
    assert sign(method, url, params, consumer_secret, token_secret) == rfc5849.sign_hmac_sha1_with_client(base, client)


@given(method=methods, url=not_absolute, params=params)
def test_a_url_that_is_not_absolute_is_never_signed(method: str, url: str, params: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        rfc5849.base_string_uri(url)
    with pytest.raises(ValueError):
        signature_base(method, url, params)


@given(method=methods, url=urls(), params=params, extra=st.tuples(keys, any_text))
def test_the_signature_does_not_depend_on_parameter_order(
    method: str, url: str, params: dict[str, str], extra: tuple[str, str]
) -> None:
    params = {**params, extra[0]: extra[1]}
    backwards = dict(reversed(list(params.items())))
    assert signature_base(method, url, params) == signature_base(method, url, backwards)


# ── pasted post URLs ────────────────────────────────────────────────────────

platforms = st.sampled_from(["twitter", "discord", "telegram", "patreon", "reddit", "hn"])
URL_PIECES = [
    "https://", "http://", "HTTPS://", "x.com", "twitter.com", "www.x.com", "mobile.twitter.com", "X.COM", "example.org",
    "/", "user", "Some_User9", "/status/", "status", "123", "1848001234567890123", "[", "]", "[::1]", "@", ":", "?s=20",
    "#frag", " ", "\n", "%", "℀", "；", "a", "0", ".", "//", "\\", "\t",
]  # fmt: skip
pasted = st.one_of(any_text, st.lists(st.sampled_from(URL_PIECES), max_size=10).map("".join))
x_hosts = st.sampled_from(
    ["x.com", "twitter.com", "www.x.com", "www.twitter.com", "mobile.x.com", "mobile.twitter.com"]
)
x_posts = st.tuples(
    x_hosts.flatmap(lambda host: st.sampled_from([host, host.upper(), host.title()])),
    st.from_regex(r"[A-Za-z0-9_]{1,15}", fullmatch=True),
    st.from_regex(r"[0-9]{1,25}", fullmatch=True),
    st.sampled_from(["", "/", "?s=20&t=abc", "/?ref=home", "#m"]),
    st.sampled_from(["", " ", "\n", "  \t"]),
)


@given(platforms, pasted)
# Pinned (#89): a link Python's URL parser refuses outright is refused like any other bad link.
@example("discord", "https://[")
@example("twitter", "https://[x.com]/user/status/1")
# Pinned (review of #90): space or a control character inside the link, and a post id in another script's digits.
@example("discord", "https://\nexample.org/p/1")
@example("discord", "\x00https://example.org/p")
@example("twitter", "https://x.com/us\ner/status/1")
@example("twitter", "https://x.com/user/status/١٢٣")
def test_an_accepted_post_url_is_accepted_again_unchanged(platform: str, raw: str) -> None:
    try:
        url = post_url(platform, raw)
    except ReviewError:
        return  # a refusal is fine, and it is the only way to refuse
    assert url.lower().startswith("https://")
    assert not re.search(r"[\s\x00-\x1f\x7f-\x9f]", url)  # stored and linked as it is
    assert post_url(platform, url) == url
    if platform == "twitter":
        assert re.fullmatch(r"https://x\.com/[A-Za-z0-9_]{1,15}/status/[0-9]{1,25}", url)
    else:
        assert url == raw.strip()


@given(x_posts)
def test_every_spelling_of_an_x_post_becomes_one_url(parts: tuple[str, str, str, str, str]) -> None:
    host, user, post, tail, space = parts
    assert post_url("twitter", f"{space}https://{host}/{user}/status/{post}{tail}{space}") == (
        f"https://x.com/{user}/status/{post}"
    )
