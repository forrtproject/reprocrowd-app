"""Automatic data & code acquisition from repository links in the manuscript (metacheck-style).

Scans a manuscript's text for links to research data/code repositories (Zenodo, OSF, GitHub, GitLab,
Figshare), classifies each link as data or code, and downloads the files into the package as inputs
(under ``inputs/``), so users don't have to upload anything by hand.

Each repository is an adapter with ``detect(text)`` (returns candidate links) and ``fetch(job)`` (lists the
record's files and hands each to ``job.add``). ``acquire()`` runs every adapter over a manuscript's text and
fetches every link it finds, subject to the configured download budget. Failures are contained: a file that
can't be downloaded is reported and skipped, a repository that can't be read is reported, and neither stops
the rest. Messages are written for the user (host, what went wrong, what to do).
"""
from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import quote
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

import httpx
from lxml import etree

from . import inputs
from .config import settings
from .errors import ApiError
from .package import Package
from .schemas.manifest import FetchedOrigin, Resource

USER_AGENT = "reprocrowd-cli/0.1 (+https://github.com/)"


@dataclass
class Link:
    """One detected repository link in a manuscript."""

    repo: str  # "zenodo", "github", ...
    url: str  # the link as it appeared in the text
    id: str  # repository-specific identifier (DOI, owner/repo, record id, ...)
    kind: str  # "data" | "code" | "other" — best guess from the surrounding text
    label: str  # human-readable description
    title: str = ""
    # git repositories: what the link named after /tree/ or /blob/, as written: a branch, tag or commit, possibly followed
    # by a folder or file. A ref may itself contain slashes, so the split is only known once the repository is asked (#114).
    tree: str = ""
    # git repositories: what the tree can name: "" any branch, tag or commit (/tree/, /blob/), "tag" only a tag
    # (/releases/tag/), "commit" only a commit (/commit/)
    rev: str = ""
    # set when the link names a revision or file the app can't fetch (a release asset, an archive, a comparison): why. Such a
    # link is reported, never fetched, so the default branch is not taken in its place; ``tree`` holds what it named
    unsupported: str = ""

    @property
    def source(self) -> str:
        """What the link points to within its repository: ``id``, or ``id/tree/<tree>`` for a branch, tag, commit or
        subtree (``id/tag/<tag>`` and ``id/commit/<sha>`` for release and commit links, ``id/<path>`` for a link the app
        can't fetch). Two links to different branches or folders of one repository are different sources."""
        if self.unsupported:
            return f"{self.id}/{self.tree}"
        return f"{self.id}/{self.rev or 'tree'}/{self.tree}" if self.tree else self.id


@dataclass
class File:
    """One file an acquire run would download, with its size, before anything is fetched."""

    repo: str  # "zenodo", "github", ...
    id: str  # the link's repository-specific identifier
    source: str  # the link's source (see Link.source)
    path: str  # repository-relative path (or the file name for single-file repositories)
    name: str  # local file name (basename of path)
    size: int | None  # bytes, from the repository's metadata; None when it doesn't say (GitLab never does)
    download_url: str
    present: bool = False  # already in the package (fetched before), so acquire would skip it
    commit: str | None = None  # git repositories: the commit the file would be taken from
    saved_as: str = ""  # where the file would be stored in the package (another name if the plain one is taken)
    conflict: str = ""  # a file already in the package that holds the plain name, so this one would be renamed
    duplicate_of: str = ""  # the key of the same download listed under an earlier link, which fetches it once

    @property
    def key(self) -> str:
        """A stable selection key: ``repo:source:path``."""
        return f"{self.repo}:{self.source}:{self.path}"


def _addresses(host: str, port: int) -> list[str]:
    """The IP addresses ``host`` resolves to (none if it doesn't resolve: the request then fails on its own)."""
    try:
        return [a[4][0] for a in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    except (socket.gaierror, UnicodeError):
        return []


def _public_only(request: httpx.Request) -> None:
    """Refuse a request, or a redirect, to anything but a public http(s) address (#91). Download URLs come from the
    repositories' metadata, so a record could otherwise point the app at the user's router or another local service.
    The check is on the name's addresses before connecting; a name that changes its answer in between is not covered."""
    url = request.url
    if url.scheme not in ("http", "https"):
        raise ApiError(502, "acquire_failed", f"refused to fetch {url.scheme}: URLs")
    for a in _addresses(url.host, url.port or (443 if url.scheme == "https" else 80)):
        ip = ipaddress.ip_address(a.split("%")[0])
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise ApiError(502, "acquire_failed", f"refused to fetch from {url.host}: it is a local or private address ({ip}), "
                                                  "not a public repository")


def _client() -> httpx.Client:
    return httpx.Client(timeout=60, follow_redirects=True, headers={"User-Agent": USER_AGENT}, event_hooks={"request": [_public_only]})


def _host(url: str) -> str:
    return httpx.URL(url).host or url


def _network_error(url: str, e: Exception) -> ApiError:
    """A transport failure (DNS, refused connection, timeout, dropped stream) as a message for the user."""
    host = _host(url)
    if isinstance(e, httpx.TimeoutException):
        msg = f"{host} did not answer in time; try again later"
    elif isinstance(e, httpx.ConnectError):
        msg = f"could not connect to {host}; check the internet connection or try again later"
    elif isinstance(e, (httpx.RemoteProtocolError, httpx.ReadError)):
        msg = f"the connection to {host} broke off; try again later"
    elif isinstance(e, (httpx.InvalidURL, httpx.UnsupportedProtocol)):
        msg = f"the repository returned an unusable address ({url})"
    else:
        msg = f"network error talking to {host} ({type(e).__name__}: {e})"
    return ApiError(502, "acquire_failed", msg)


def _status_error(r: httpx.Response, what: str) -> ApiError:
    """A non-200 answer as a message for the user. ``what`` is "record" or "file"."""
    host, s = _host(str(r.request.url)), r.status_code
    # GitHub answers 422 ("No commit found for SHA") for a commit id that isn't in the repository
    if s == 404 or s == 410 or (s == 422 and host == "api.github.com" and "/commits/" in r.request.url.path):
        return ApiError(404, "acquire_not_found", f"{host} has no such {what} (it may have been removed or be private)")
    if s in (401, 403) and r.headers.get("x-ratelimit-remaining") == "0":
        return ApiError(502, "acquire_failed", f"{host}'s rate limit for anonymous requests is used up; try again in an hour")
    if s in (401, 403):
        return ApiError(502, "acquire_failed", f"{host} refused access to the {what} (it may be restricted or under embargo)")
    if s == 429:
        return ApiError(502, "acquire_failed", f"{host} received too many requests; try again in a few minutes")
    if s >= 500:
        return ApiError(502, "acquire_failed", f"{host} had a server error (HTTP {s}); try again later")
    return ApiError(502, "acquire_failed", f"{host} answered HTTP {s}")


def _get_json(url: str | None, expect: type = dict) -> dict | list:
    """GET a JSON document of type ``expect``; every failure is an ApiError with a readable message."""
    return _get_json_page(url, expect)[0]


def _get_json_page(url: str | None, expect: type = dict) -> tuple[dict | list, str | None]:
    """Like :func:`_get_json`, plus the next page's URL from the ``Link`` header (None on the last page)."""
    if not url:
        raise ApiError(502, "acquire_failed", "the repository returned an empty URL")
    try:
        with _client() as c:
            r = c.get(url)
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise _network_error(url, e) from e
    if r.status_code != 200:
        raise _status_error(r, "record")
    try:
        data = r.json()
    except ValueError:
        data = None
    if not isinstance(data, expect):
        raise ApiError(502, "acquire_failed", f"{_host(url)} gave an unexpected answer (not the JSON its API documents)")
    return data, (r.links.get("next") or {}).get("url")


def _download(url: str | None, dest: Path, max_bytes: int) -> None:
    """Stream ``url`` to ``dest``, aborting once ``max_bytes`` have arrived."""
    if not url:
        raise ApiError(502, "acquire_failed", "the repository returned an empty download URL")
    try:
        with _client() as c, c.stream("GET", url) as r:
            if r.status_code != 200:
                raise _status_error(r, "file")
            written = 0
            with dest.open("wb") as f:
                for chunk in r.iter_bytes(1 << 20):
                    written += len(chunk)
                    if written > max_bytes:
                        raise ApiError(413, "acquire_too_large", "larger than what is left of the download limit")
                    f.write(chunk)
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise _network_error(url, e) from e


def _bytes(v: object) -> int | None:
    """A size from a repository's metadata: None when it is missing or unusable (unknown, which is not 0 bytes)."""
    if isinstance(v, bool):
        return None
    try:
        n = int(v)  # type: ignore[call-overload]
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n >= 0 else None


def _guess_kind(name: str) -> str:
    """Which input role a file most likely has, from its name/extension."""
    return inputs.guess_role(name)


def _size(n: int) -> str:
    """Bytes for a message: "850 KB", "180 MB", "1.2 GB"."""
    for unit, f in (("GB", 2**30), ("MB", 2**20)):
        if n >= f:
            return f"{n / f:.1f} {unit}".replace(".0 ", " ")
    return f"{max(round(n / 2**10), 1)} KB" if n else "0 KB"


class _Budget:
    """The download limit for one link's files, so many files can't together exceed it.

    Only bytes actually downloaded count: an unpacked zip is charged once, for the archive.
    """

    def __init__(self, max_bytes: int):
        self.max = max_bytes
        self.used = 0

    def remaining(self) -> int:
        return max(self.max - self.used, 0)

    def allow(self, size: int = 0) -> bool:
        return self.used + size <= self.max

    def spend(self, n: int) -> None:
        self.used += n

    def skip_reason(self, size: int = 0) -> str:
        """Why a file of ``size`` bytes (0: unknown) is skipped, or "" if it may be downloaded."""
        limit = f"the {_size(self.max)} download limit"
        if self.remaining() == 0:
            return f"skipped: {limit} is used up"
        if size and not self.allow(size):
            left = "" if self.used == 0 else f"the {_size(self.remaining())} left of "
            return f"skipped: {_size(size)}, more than {left}{limit}"
        return ""


def _origin(url: str, job: "_Job", path: str | None = None) -> FetchedOrigin:
    return FetchedOrigin(url=url, repo=job.link.repo, id=job.link.id, label=f"fetched from {job.link.label}", path=path,
                         commit=job.commit, ref=job.ref or None, subtree=job.subtree or None)


def _planned_path(pkg: Package, rel: str, planned: set[str]) -> str:
    """Where :meth:`Package.free_path` would put ``rel`` once the paths in ``planned`` are taken too."""
    taken = lambda r: r in planned or pkg.path(r).exists()  # noqa: E731
    if not taken(rel):
        return rel
    head, _, name = rel.rpartition("/")
    stem, dot, ext = name.partition(".")
    i = 2
    while taken(f"{head}/{stem}-{i}{dot}{ext}".lstrip("/")):
        i += 1
    return f"{head}/{stem}-{i}{dot}{ext}".lstrip("/")


@dataclass
class _Job:
    """One link being fetched: where files go, how they are registered, and what happened to each.

    Adapters list a repository's files and call :meth:`add` for each; a file that fails is recorded in
    ``failures`` and the adapter carries on with the next one, so one bad file doesn't lose the others.
    """

    pkg: Package
    link: Link
    role: str | None = None
    note: str = ""
    unpack: bool = True
    budget: _Budget | None = None
    resources: list[Resource] = field(default_factory=list)
    existing: list[Resource] = field(default_factory=list)
    failures: list[dict[str, str]] = field(default_factory=list)
    error: str = ""  # set when the repository itself couldn't be read (listing, API record, ...)
    error_code: str = ""
    preview: bool = False  # list the files (with sizes) instead of downloading them
    selected: set[str] | None = None  # file keys (repo:id:path) to fetch; None fetches all
    files: list[File] = field(default_factory=list)
    commit: str | None = None  # git repositories: the commit every file of this fetch is taken from
    pin: str | None = None  # git repositories: the commit to fetch instead of the ref's current one (the one a preview showed)
    ref: str = ""  # git repositories: the branch, tag or commit the link named ("" for the default branch)
    subtree: str = ""  # git repositories: the folder or file the link named ("" for the whole repository)
    # preview: download URLs listed by earlier links (to their keys) and the package paths earlier files would take
    seen_urls: dict[str, str] = field(default_factory=dict)
    planned: set[str] = field(default_factory=set)

    known_inputs: list[Resource] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.known_inputs = list(self.pkg.load().by_kind("input"))

    def fail(self, filename: str, url: str, code: str, error: str) -> None:
        self.failures.append({"file": filename, "url": url, "code": code, "error": error})

    def already_fetched(self, download_url: str, path: str | None = None) -> list[Resource]:
        """The inputs already fetched from ``download_url`` for this link (several for an unpacked archive).

        Acquiring the same manuscript link again must be idempotent. Match on provenance rather than filename:
        a user may legitimately upload a same-named file, while repositories can contain equal filenames in
        different records. Archive members share the archive's fetched origin, so returning every match also
        gives the caller an accurate count of the resources that are already present.
        """
        def same_source(o: FetchedOrigin) -> bool:
            # The same file at a newer commit is only "the same" when it comes from the same branch, tag or subtree: a
            # file of another branch is another version, so it is fetched (and stored under a free name) instead.
            return (o.ref or "") == self.ref and (o.subtree or "") == self.subtree

        return [r for r in self.known_inputs
                if r.reprocrowd.origin.type == "fetched"
                and r.reprocrowd.origin.repo == self.link.repo
                and r.reprocrowd.origin.id == self.link.id
                and (r.reprocrowd.origin.url == download_url
                     # git repositories: the URL names the commit, so the same file at a newer commit is matched by path;
                     # elsewhere a new URL for the same name is a new file (e.g. a new Figshare version)
                     or (path is not None and self.commit is not None and same_source(r.reprocrowd.origin)
                         and r.reprocrowd.origin.path == path)
                     # fetched before paths were recorded: the URL ended in the branch and the path
                     or (path is not None and self.commit is not None and same_source(r.reprocrowd.origin)
                         and r.reprocrowd.origin.path is None and r.reprocrowd.origin.url.endswith("/" + quote(path))))]

    def add(self, filename: str, download_url: str, size: int | None = None, path: str | None = None) -> None:
        """Download one file and register it; on any failure record it in ``failures`` and return.

        ``path`` is the repository-relative path used to build the selection key (defaults to ``filename``).
        In preview mode the file is only listed (marked ``present`` if it was fetched before), never downloaded.
        ``selected`` restricts the download; files that were fetched before are skipped and listed in ``existing``.
        """
        path = path or filename
        key = f"{self.link.repo}:{self.link.source}:{path}"
        if self.selected is not None and key not in self.selected:
            return
        if self.preview:
            present = bool(self.already_fetched(download_url, path))
            # A duplicate is the same download in the same state: a file one link has (fetched before from that link) is
            # still new for another link that doesn't, so it stays choosable there.
            seen = ("present " if present else "") + download_url
            f = File(repo=self.link.repo, id=self.link.id, source=self.link.source, path=path, name=filename, size=size,
                     download_url=download_url, present=present, commit=self.commit, duplicate_of=self.seen_urls.get(seen, ""))
            self.seen_urls.setdefault(seen, key)
            if not f.present and not f.duplicate_of:
                plain = f"inputs/{filename}"
                try:
                    f.saved_as = _planned_path(self.pkg, plain, self.planned)
                    f.conflict = plain if self.pkg.path(plain).exists() else ""
                except ApiError:  # an unusable name: still listed (acquire reports the file as failed), never aborts the listing
                    f.saved_as = ""
                if f.saved_as:
                    self.planned.add(f.saved_as)
            self.files.append(f)
            return
        if matches := self.already_fetched(download_url, path):
            known = {r.name for r in self.existing}
            self.existing += [r for r in matches if r.name not in known]
            return
        budget = self.budget = self.budget or _Budget(settings().max_download_mb * 2**20)
        if reason := budget.skip_reason(size or 0):
            self.fail(filename, download_url, "acquire_too_large", reason)
            return
        left = budget.remaining()
        downloaded = 0

        def write(dest: Path) -> None:
            nonlocal downloaded
            _download(download_url, dest, left)
            downloaded = dest.stat().st_size

        try:
            r = inputs._add_file(self.pkg, filename, write, _origin(download_url, self, path), self.role, self.note, self.unpack)
        except ApiError as e:
            if e.code == "acquire_too_large":  # size unknown up front; found out while downloading
                left_text = "" if budget.used == 0 else f"the {_size(left)} left of "
                e.message = f"skipped: larger than {left_text}the {_size(budget.max)} download limit"
            self.fail(filename, download_url, e.code, e.message)
            return
        except Exception as e:  # noqa: BLE001 - one file's bug must not lose the rest of the repository
            self.fail(filename, download_url, "unexpected", f"unexpected error: {e}")
            return
        budget.spend(downloaded)
        self.resources += r
        self.known_inputs += r


# --------------------------------------------------------------------------- adapters

def _zenodo_id(text: str) -> list[str]:
    """Zenodo record ids and DOIs: 10.5281/zenodo.<id>, zenodo.org/record(s)/<id>."""
    found: list[str] = []
    for m in re.finditer(r"10\.5281/zenodo\.(\d+)", text):
        found.append(m.group(1))
    for m in re.finditer(r"zenodo\.org/(?:record|records)/(\d+)", text):
        found.append(m.group(1))
    return found


def zenodo_detect(text: str) -> list[Link]:
    ids: list[str] = []
    for i in _zenodo_id(text):
        if i not in ids:
            ids.append(i)
    return [Link(repo="zenodo", url=f"https://zenodo.org/records/{i}", id=i, kind="data",
                 label=f"Zenodo record {i}", title=f"Zenodo record {i}") for i in ids]


def zenodo_fetch(job: _Job) -> None:
    data = _get_json(f"https://zenodo.org/api/records/{job.link.id}")
    for f in data.get("files") or []:
        name = f.get("key") or f.get("filename") or "file"
        url = (f.get("links") or {}).get("self")
        if not url:
            continue
        size = _bytes(f.get("size"))
        job.add(name, url, size)


_SHA = re.compile(r"[0-9a-f]{40}")
# What follows <host>/<owner>/<repo>: e.g. /tree/<ref>[/<path>], /-/blob/..., /commit/<sha>, /releases/tag/<tag>. Git refs
# can't end in "." or "/", so those are sentence punctuation (".../tree/v1.0." at the end of a sentence).
_REST = r"(?:(/(?:-/)?)([A-Za-z0-9_.+@%/-]+))?"
_HEX = re.compile(r"[0-9a-fA-F]{7,40}")
# Characters a ref or path can hold that the link pattern doesn't read; a link going on with one is reported, not cut short
_CUT = "~^([{$&="
# The views after <owner>/<repo>/ that name a revision or file (others, such as issues and the wiki, are the repository)
_REV_VIEWS = ("tree", "blob", "raw", "commits", "src", "commit", "releases", "tags")


def _git_rev(host: str, segs: list[str]) -> tuple[str, str, str]:
    """(rev, tree, unsupported) for the path segments after a repository URL; ("", "", "") for the repository itself (its
    issues, wiki and other pages that name no revision)."""
    view, rest = (segs[0] if segs else ""), segs[1:]
    if view in ("tree", "blob", "raw", "commits", "src"):
        return ("", "/".join(rest), "") if rest else ("", "", "")
    if view == "commit" and rest:
        if _HEX.fullmatch(rest[0]):
            return "commit", rest[0].lower(), ""
        return "", "/".join(segs), f"{'/'.join(segs)!r} doesn't name a commit id"
    if view == "releases" and rest[:1] == ["tag"] and rest[1:]:
        return "tag", "/".join(rest[1:]), ""
    if host == "gitlab.com" and view in ("tags", "releases") and rest and rest[0] not in ("permalink", "new") \
            and not (view == "releases" and {"downloads", "evidences"} & set(rest[1:])):
        return "tag", "/".join(rest), ""
    if view == "releases" and rest:  # /releases/latest, /releases/download/<tag>/<asset>
        return "", "/".join(segs), ("release assets and the latest release aren't files of the repository; download them "
                                    "by hand, or link the release's tag (/releases/tag/<tag>)")
    if view in ("archive", "compare", "zipball", "tarball"):
        return "", "/".join(segs), f"a link to {'an archive' if view != 'compare' else 'a comparison'} can't be fetched as files; " \
                                   "download it by hand, or link the branch or tag (/tree/<ref>)"
    return "", "", ""


def _git_links(host: str, text: str) -> list[tuple[str, str, str, str, str, str]]:
    """(owner, repo, rev, tree|'', unsupported, url) for <host>/<owner>/<repo>[/<view>/...] URLs: /tree/ and /blob/ name a
    branch, tag or commit and maybe a folder or file (GitLab also writes /-/tree/), /commit/ a commit, /releases/tag/
    (GitLab /-/tags/, /-/releases/) a tag. The tree is percent-decoded (``Study%201`` is the folder ``Study 1``); the URL
    is as linked."""
    from urllib.parse import unquote
    found = []
    for m in re.finditer(re.escape(host) + r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)" + _REST, text):
        owner, repo, raw = m.group(1), m.group(2).rstrip(".-"), (m.group(4) or "").rstrip("./")
        if repo.lower().endswith(".git"):
            repo = repo[:-4].rstrip(".-")
        if not repo:
            continue
        segs = [unquote(s) for s in raw.split("/") if s]
        rev, tree, unsupported = _git_rev(host, segs)
        url = f"https://{host}/{owner}/{repo}" + (f"{m.group(3)}{raw}" if tree else "")
        # The link goes on with a character that can be part of a ref or path but that the pattern doesn't read (main~1, a
        # folder "(appendix)", /tree/(v1)): what was read would name another revision or a larger folder (or the default
        # branch), so the link is reported instead of fetched. Anything else (spaces, punctuation, quotes, tags) ends it.
        if segs[:1] and segs[0] in _REV_VIEWS and (nxt := text[m.end():m.end() + 1]) and nxt in _CUT:
            tail = re.match(r"\S*", text[m.end():]).group(0)
            while tail and (tail[-1] in ".,;:!?\"'>*_`|" or any(tail[-1] == c and tail.count(c) > tail.count(o) for o, c in ("()", "[]", "{}"))):
                tail = tail[:-1]  # sentence punctuation and the closing bracket of [text](url)
            rev, tree = "", unquote(m.group(4) + tail)  # its own source, not the link it would be cut short to
            unsupported = unsupported or f"the link goes on with {tail[0]!r}, which the app can't read"
            url = f"https://{host}/{owner}/{repo}{m.group(3)}{m.group(4)}{tail}"
        found.append((owner, repo, rev, tree, unsupported, url))
    return found


def _git_detect(repo_type: str, host: str, name: str, text: str) -> list[Link]:
    """One link per repository and revision: links to different branches, tags, commits or folders of a repository are
    different sources (a link to the repository itself is one too), each listed once."""
    seen: set[str] = set()
    out: list[Link] = []
    for owner, repo, rev, tree, unsupported, url in _git_links(host, text):
        key = f"{owner}/{repo}"
        title = f"{key} ({'tag ' if rev == 'tag' else 'commit ' if rev == 'commit' else ''}{tree})" if tree else key
        link = Link(repo=repo_type, url=url, id=key, kind="code", label=f"{name} repository {title}", title=title, tree=tree,
                    rev=rev, unsupported=unsupported)
        if link.source not in seen:
            seen.add(link.source)
            out.append(link)
    return out


def github_detect(text: str) -> list[Link]:
    return _git_detect("github", "github.com", "GitHub", text)


def _resolve_tree(where: str, tree: str, refs: Callable[[str, set[str]], dict[str, list[tuple[str, str]]]],
                  commit: Callable[[str], str | None], rev: str = "") -> tuple[str, str, str]:
    """Split a link's tree (``feature/x/data``) into (ref, subtree, commit) using the repository's own refs.

    ``refs(first_segment, names)`` returns those of ``names`` that are branches or tags, as ("branch"|"tag", commit)
    pairs (the repository is asked for the refs starting with the first segment); ``commit(rev)`` resolves a commit id (or returns None). Every way of splitting the tree at a slash is
    tried; exactly one must name an existing branch, tag or commit. None or several is an error: the default branch is
    never fetched instead, which would record the wrong revision under legitimate-looking provenance (#114).

    ``rev`` narrows what the tree may name: "tag" (a release link) is a whole tag name, "commit" (a commit link) a commit
    id; neither has a folder."""
    if rev == "commit":
        if not (sha := commit(tree)):
            raise ApiError(404, "acquire_not_found", f"{where} has no commit {tree}; nothing was fetched")
        return tree, "", sha
    if rev == "tag":
        shas = [sha for kind, sha in refs(tree.split("/")[0], {tree}).get(tree, []) if kind == "tag"]
        if not shas:
            raise ApiError(404, "acquire_not_found", f"{where} has no tag {tree!r} (the link may be out of date); nothing was "
                                                     "fetched, and the default branch was not fetched instead")
        return tree, "", shas[0]
    segs = tree.split("/")
    if _SHA.fullmatch(segs[0].lower()):  # commit ids are read in either case
        segs[0] = segs[0].lower()
        sha = commit(segs[0])
        if not sha:
            raise ApiError(404, "acquire_not_found", f"{where} has no commit {segs[0]}; nothing was fetched")
        return segs[0], "/".join(segs[1:]), sha
    splits = [("/".join(segs[:i]), "/".join(segs[i:])) for i in range(1, len(segs) + 1)]
    named = refs(segs[0], {ref for ref, _ in splits})
    found = [(kind, ref, sub, sha) for ref, sub in splits for kind, sha in named.get(ref, [])]
    candidates = [(ref, sub, sha) for _, ref, sub, sha in found]
    if not candidates and re.fullmatch(r"[0-9a-fA-F]{7,39}", segs[0]):  # an abbreviated commit id
        if sha := commit(segs[0].lower()):
            candidates = [(segs[0].lower(), "/".join(segs[1:]), sha)]
    if not candidates:
        raise ApiError(404, "acquire_not_found", f"{where} has no branch, tag or commit named by {tree!r} (the link may be out of "
                                                 "date); nothing was fetched, and the default branch was not fetched instead")
    if len(candidates) > 1:
        which = "; ".join(f"{kind} {ref!r}" + (f" with folder {sub!r}" if sub else "") for kind, ref, sub, _ in found)
        raise ApiError(409, "acquire_ambiguous", f"{where}: {tree!r} could mean {which} (a branch and a tag of the same name, or "
                                                 "refs that differ by a slash); nothing was fetched. Fetch the files you need by hand")
    return candidates[0]


def _list_pages(url: str) -> list:
    """Every entry of a paginated JSON list (next pages from the Link header, each read once)."""
    out: list = []
    seen: set[str] = set()
    next_url: str | None = url
    while next_url and next_url not in seen:
        seen.add(next_url)
        page, next_url = _get_json_page(next_url, expect=list)
        out += page
    return out


def _github_peel(base: str, obj: dict) -> str | None:
    """The commit a ref's object points to; annotated tags point to a tag object, which points to the commit."""
    for _ in range(5):
        if not isinstance(obj, dict):
            return None
        if obj.get("type") == "commit":
            sha = obj.get("sha")
            return sha if isinstance(sha, str) and _SHA.fullmatch(sha) else None
        if obj.get("type") != "tag" or not isinstance(obj.get("sha"), str):
            return None
        obj = (_get_json(f"{base}/git/tags/{obj['sha']}") or {}).get("object")
    return None


def _github_resolve(owner: str, repo: str, tree: str, rev: str = "") -> tuple[str, str, str]:
    base = f"https://api.github.com/repos/{owner}/{repo}"

    def refs(first: str, wanted: set[str]) -> dict[str, list[tuple[str, str]]]:
        named: dict[str, list[tuple[str, str]]] = {}
        for kind in ("heads", "tags"):  # matching-refs is a prefix match: refs/heads/<first>...
            try:
                items = _list_pages(f"{base}/git/matching-refs/{kind}/{quote(first, safe='')}")
            except ApiError as e:  # the docs don't promise an empty list when nothing matches
                if e.code != "acquire_not_found":
                    raise
                items = []
            for item in items:
                ref = item.get("ref") if isinstance(item, dict) else None
                name = ref.removeprefix(f"refs/{kind}/") if isinstance(ref, str) and ref.startswith(f"refs/{kind}/") else None
                # Only names the link could mean are peeled: each annotated tag costs a request of the anonymous rate limit.
                if name in wanted and (sha := _github_peel(base, item.get("object"))):
                    named.setdefault(name, []).append(("branch" if kind == "heads" else "tag", sha))
        return named

    def commit(rev: str) -> str | None:
        try:
            sha = _get_json(f"{base}/commits/{rev}").get("sha")
        except ApiError as e:
            if e.code == "acquire_not_found":
                return None
            raise
        return sha if isinstance(sha, str) and _SHA.fullmatch(sha) else None

    return _resolve_tree(f"GitHub repository {owner}/{repo}", tree, refs, commit, rev)


def _github_default_branch(owner: str, repo: str) -> str:
    data = _get_json(f"https://api.github.com/repos/{owner}/{repo}")
    return data.get("default_branch", "main")


def _in_subtree(path: str, subtree: str) -> bool:
    return not subtree or path == subtree or path.startswith(subtree + "/")


def _no_subtree(job: _Job, where: str) -> ApiError:
    return ApiError(404, "acquire_not_found", f"{where} has no folder or file {job.subtree!r} at {job.ref}; nothing was fetched, "
                                              "and the whole repository was not fetched instead")


def _refuse_unsupported(job: _Job, where: str) -> None:
    if job.link.unsupported:
        raise ApiError(422, "acquire_unsupported", f"{where}: {job.link.unsupported}. Nothing was fetched, and the default "
                                                   "branch was not fetched instead")


def github_fetch(job: _Job) -> None:
    owner, _, repo = job.link.id.partition("/")
    _refuse_unsupported(job, f"GitHub link {job.link.url}")
    if job.link.tree:
        job.ref, job.subtree, sha = _github_resolve(owner, repo, job.link.tree, job.link.rev)
    else:
        branch = _github_default_branch(owner, repo)
        # One commit for the whole fetch (#91), recorded with every file: what is pushed while it runs is not mixed in.
        head = _get_json(f"https://api.github.com/repos/{owner}/{repo}/branches/{quote(branch, safe='')}")
        sha = (head.get("commit") or {}).get("sha")
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise ApiError(502, "acquire_failed", f"GitHub gave no commit for the {branch} branch of {owner}/{repo}")
    job.commit = job.pin or sha
    data = _get_json(f"https://api.github.com/repos/{owner}/{repo}/git/trees/{job.commit}?recursive=1")
    matched = False
    for entry in data.get("tree") or []:
        if entry.get("type") != "blob":
            continue
        path = entry.get("path")
        if not path or not _in_subtree(path, job.subtree):
            continue
        matched = True
        name = Path(path).name
        raw = f"https://raw.githubusercontent.com/{owner}/{repo}/{job.commit}/{quote(path)}"
        size = _bytes(entry.get("size"))
        job.add(name, raw, size, path)
    if data.get("truncated"):
        raise ApiError(502, "acquire_failed", f"GitHub listed only part of {owner}/{repo} (too many files); the files it listed "
                                              "were handled, the rest must be added by hand")
    if job.subtree and not matched:
        raise _no_subtree(job, f"GitHub repository {owner}/{repo}")


def gitlab_detect(text: str) -> list[Link]:
    return _git_detect("gitlab", "gitlab.com", "GitLab", text)


def _gitlab_resolve(base: str, project: str, tree: str, rev: str = "") -> tuple[str, str, str]:
    import urllib.parse

    def refs(first: str, wanted: set[str]) -> dict[str, list[tuple[str, str]]]:
        named: dict[str, list[tuple[str, str]]] = {}
        for kind in ("branches", "tags"):  # "^term" is a prefix search; a tag's commit is the one it points to (peeled)
            for item in _list_pages(f"{base}/repository/{kind}?search=%5E{urllib.parse.quote(first, safe='')}&per_page=100"):
                if not isinstance(item, dict) or not isinstance(item.get("name"), str) or item["name"] not in wanted:
                    continue
                sha = item["commit"].get("id") if isinstance(item.get("commit"), dict) else None
                if isinstance(sha, str) and _SHA.fullmatch(sha):
                    named.setdefault(item["name"], []).append((kind.removesuffix("es").removesuffix("s"), sha))
        return named

    def commit(rev: str) -> str | None:
        try:
            sha = _get_json(f"{base}/repository/commits/{rev}").get("id")
        except ApiError as e:
            if e.code == "acquire_not_found":
                return None
            raise
        return sha if isinstance(sha, str) and _SHA.fullmatch(sha) else None

    return _resolve_tree(f"GitLab repository {project}", tree, refs, commit, rev)


def gitlab_fetch(job: _Job) -> None:
    import urllib.parse
    project = urllib.parse.quote(job.link.id, safe="")
    base = f"https://gitlab.com/api/v4/projects/{project}"
    _refuse_unsupported(job, f"GitLab link {job.link.url}")
    if job.link.tree:
        job.ref, job.subtree, sha = _gitlab_resolve(base, job.link.id, job.link.tree, job.link.rev)
    else:
        # Default branch, then the tree.
        try:
            proj = _get_json(base)
            branch = proj.get("default_branch", "main")
        except ApiError:
            branch = "main"
        head = _get_json(f"{base}/repository/branches/{urllib.parse.quote(branch, safe='')}")
        sha = (head.get("commit") or {}).get("id")
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise ApiError(502, "acquire_failed", f"GitLab gave no commit for the {branch} branch of {job.link.id}")
    job.commit = job.pin or sha
    # The tree comes in pages (20 entries by default); keyset pagination hands out the next page's URL in
    # the Link header. Each page is read once, so a server pointing "next" back at a page can't loop.
    matched = False
    for entry in _list_pages(f"{base}/repository/tree?recursive=true&ref={job.commit}&per_page=100&pagination=keyset"):
        if not isinstance(entry, dict) or entry.get("type") != "blob" or not entry.get("path"):
            continue
        path = entry["path"]
        if not _in_subtree(path, job.subtree):
            continue
        matched = True
        raw = f"https://gitlab.com/{job.link.id}/-/raw/{job.commit}/{urllib.parse.quote(path)}"
        job.add(Path(path).name, raw, None, path)  # GitLab's tree listing has no sizes
    if job.subtree and not matched:
        raise _no_subtree(job, f"GitLab repository {job.link.id}")


_OSF_NON_PROJECT = frozenset({
    "about", "analytics", "assets", "collections", "components", "dashboard", "download",
    "files", "forks", "institutions", "login", "meetings", "myprojects", "preprints",
    "privacy", "profile", "quickfiles", "register", "registrations", "registries",
    "search", "settings", "static", "support", "terms", "wiki",
})


def _osf_id(text: str) -> list[str]:
    found: list[str] = []
    for m in re.finditer(r"osf\.io/([A-Za-z0-9]{5,})", text):
        if m.group(1).lower() not in _OSF_NON_PROJECT:
            found.append(m.group(1))
    return found


def osf_detect(text: str) -> list[Link]:
    ids: list[str] = []
    for i in _osf_id(text):
        if i not in ids:
            ids.append(i)
    return [Link(repo="osf", url=f"https://osf.io/{i}", id=i, kind="data",
                 label=f"OSF project {i}", title=f"OSF project {i}") for i in ids]


def _osf_folder_url(item: dict) -> str | None:
    """The URL listing a folder's contents.

    OSF's file folders don't put a listing URL in ``links``; they expose it as the ``files``
    relationship (``relationships.files.links.related.href``). The root ``osfstorage`` folder in
    particular has no ``links.self``, so without this the whole walk is skipped and 0 files come back.
    """
    rel = (item.get("relationships") or {}).get("files", {})
    related = (rel.get("links") or {}).get("related") or {}
    return related.get("href") or (item.get("links") or {}).get("self")


def osf_fetch(job: _Job) -> None:
    # Iterative, and each listing page once: a page whose "next" points back to itself (or a folder
    # cycle) must not loop forever.
    todo = [f"https://api.osf.io/v2/nodes/{job.link.id}/files/"]
    seen: set[str] = set()
    while todo:
        url = todo.pop(0)
        if url in seen:
            continue
        seen.add(url)
        data = _get_json(url)
        for item in data.get("data") or []:
            attrs = item.get("attributes") or {}
            if attrs.get("kind") == "folder":
                sub = _osf_folder_url(item)
                if sub:
                    todo.append(sub)
            else:
                name = attrs.get("name") or "file"
                dl = (item.get("links") or {}).get("download") or (item.get("links") or {}).get("self")
                if not dl:
                    continue
                size = _bytes(attrs.get("size"))
                # The path inside the project keeps same-named files in different folders apart.
                job.add(name, dl, size, (attrs.get("materialized_path") or "").strip("/") or None)
        next_url = (data.get("links") or {}).get("next")
        if next_url:
            todo.append(next_url)


def _figshare_id(text: str) -> list[str]:
    found: list[str] = []
    for m in re.finditer(r"10\.6084/m9\.figshare\.(\d+)", text):
        found.append(m.group(1))
    for m in re.finditer(r"figshare\.com/articles/[^/]+/(\d+)", text):
        found.append(m.group(1))
    return found


def figshare_detect(text: str) -> list[Link]:
    ids: list[str] = []
    for i in _figshare_id(text):
        if i not in ids:
            ids.append(i)
    return [Link(repo="figshare", url=f"https://figshare.com/articles/{i}", id=i, kind="data",
                 label=f"Figshare article {i}", title=f"Figshare article {i}") for i in ids]


def figshare_fetch(job: _Job) -> None:
    data = _get_json(f"https://api.figshare.com/v2/articles/{job.link.id}")
    for f in data.get("files") or []:
        name = f.get("name") or "file"
        dl = f.get("download_url")
        if not dl:
            continue
        size = _bytes(f.get("size"))
        job.add(name, dl, size)


ADAPTERS: dict[str, tuple[Callable[[str], list[Link]], Callable]] = {
    "zenodo": (zenodo_detect, zenodo_fetch),
    "github": (github_detect, github_fetch),
    "gitlab": (gitlab_detect, gitlab_fetch),
    "osf": (osf_detect, osf_fetch),
    "figshare": (figshare_detect, figshare_fetch),
}


def detect(text: str, repos: Iterable[str] | None = None) -> list[Link]:
    """Detect repository links in ``text``. ``repos`` limits which adapters run (default: all)."""
    names = list(repos) if repos else list(ADAPTERS)
    out: list[Link] = []
    for name in names:
        detect_fn, _ = ADAPTERS[name]
        out.extend(detect_fn(text))
    return out


def _run(pkg: Package, link: Link, role: str | None, note: str, unpack: bool,
         selected: Iterable[str] | None = None, preview: bool = False, pin: str | None = None,
         shared: _Job | None = None) -> _Job:
    """Fetch one link. Never raises: a failure to read the repository itself goes to ``job.error``,
    single files that fail go to ``job.failures``, and files added before either are kept.
    ``preview`` lists the files without downloading; ``selected`` restricts the download to those keys. ``pin`` (git
    repositories) fetches that commit instead of the ref's current one. ``shared`` is an earlier link's preview job, whose
    record of listed downloads and planned package paths this one continues."""
    job = _Job(pkg, link, role, note, unpack,
               _Budget(settings().max_download_mb * 2**20) if not preview else None,
               preview=preview, selected=set(selected) if selected is not None else None,
               pin=pin if pin and _SHA.fullmatch(pin) else None)
    if shared is not None:
        job.seen_urls, job.planned = shared.seen_urls, shared.planned
    if link.repo not in ADAPTERS:
        job.error, job.error_code = f"no adapter for repository {link.repo!r}", "unknown_repository"
        return job
    _, fetch_fn = ADAPTERS[link.repo]
    try:
        fetch_fn(job)
    except ApiError as e:
        job.error, job.error_code = e.message, e.code
    except Exception as e:  # noqa: BLE001 - an adapter bug must not 500 the whole request
        job.error, job.error_code = f"unexpected error: {e}", "unexpected"
    return job


def _link_out(link: Link, job: _Job | None = None) -> dict:
    """A detected link for a response: what the text said, plus (git) the branch or tag, subtree and commit it resolved to."""
    out = {k: v for k, v in link.__dict__.items()} | {"source": link.source}
    if job is not None and job.commit:
        out |= {"ref": job.ref or None, "subtree": job.subtree or None, "commit": job.commit}
    return out


def _where(link: Link) -> dict[str, str]:
    return {"repo": link.repo, "id": link.id, "source": link.source, "url": link.url}


def fetch(pkg: Package, link: Link, role: str | None = None, note: str = "",
          unpack: bool = True, selected: Iterable[str] | None = None, pin: str | None = None) -> list[Resource]:
    """Download the files of one detected link into the package as inputs; raises if nothing could be added.
    ``selected`` restricts the download to those file keys (``repo:source:path``); ``None`` fetches all."""
    job = _run(pkg, link, role, note, unpack, selected=selected, pin=pin)
    if job.error and not job.resources and not job.existing:
        raise ApiError(502, job.error_code if job.error_code.startswith("acquire_") else "acquire_failed", job.error)
    return job.resources


def preview(pkg: Package, fulltext: str | None = None, repos: Iterable[str] | None = None) -> dict:
    """What an acquire would download: the detected links, their files with sizes, and the total.

    Reads the repositories' metadata only (no files are fetched), so the user can be warned about the
    download size before ``acquire`` runs. ``limit_bytes`` is the download limit, which applies to each link
    separately; ``warn_bytes`` the size above which the user is warned (0: never). A file of size None has an unknown
    size; ``unknown_size`` counts those among the files that would be downloaded. Files fetched before are listed with ``present`` set; acquire
    skips them, so they count towards ``present_bytes`` instead of ``total_bytes``. A download an earlier link already
    lists (the same file at the same commit) is listed with ``duplicate_of`` and counted once. ``saved_as`` is where a
    file would be stored, and ``conflict`` names a file in the package that holds its plain name: nothing is overwritten,
    the new file gets a free name (``saved_as`` assumes every listed file is chosen; ``taken`` lists the names already
    used in ``inputs/``, to work out the names of a smaller choice). Git links carry the ``commit`` they resolved to; pass ``commits`` (by ``repo:source``) to ``acquire``
    to download exactly what was shown, whatever is pushed in between.
    """
    text = manuscript_text(pkg, fulltext)
    links = detect(text, repos)
    files: list[File] = []
    failures: list[dict[str, str]] = []
    out_links: list[dict] = []
    shared: _Job | None = None
    for link in links:
        job = shared = _run(pkg, link, None, "", True, preview=True, shared=shared)
        files += job.files
        out_links.append(_link_out(link, job))
        if job.error:
            failures.append({**_where(link), "code": job.error_code, "error": job.error})
    counted = [f for f in files if not f.duplicate_of]
    inputs = pkg.path("inputs")
    return {
        "links": out_links,
        "files": [f.__dict__ | {"key": f.key} for f in files],
        "total_bytes": sum(f.size or 0 for f in counted if not f.present),
        "present_bytes": sum(f.size or 0 for f in counted if f.present),
        "unknown_size": sum(1 for f in counted if not f.present and f.size is None),
        "limit_bytes": settings().max_download_mb * 2**20,
        "warn_bytes": settings().warn_download_mb * 2**20,
        "failures": failures,
        # the names already taken in inputs/, so a dialog can show where each chosen file lands when others are left out
        "taken": sorted(f"inputs/{p.relative_to(inputs).as_posix()}" for p in inputs.rglob("*")) if inputs.is_dir() else [],
    }


def manuscript_text(pkg: Package, fulltext: str | None = None) -> str:
    """All the text of a full-text resource (default: the one behind a parse extraction, else the JATS XML, else the
    first), for scanning for repository links. Any format the app can read is scanned."""
    from . import formats, fulltexts
    m = pkg.load()
    if fulltext:
        r = fulltexts.get(pkg, fulltext)
    else:
        parsed = {ft for ex in m.by_kind("extraction") for ft in (ex.reprocrowd.fulltexts or [])}
        r = (
            next((x for x in m.by_kind("fulltext") if x.name in parsed), None)
            or next((x for x in m.by_kind("fulltext") if x.reprocrowd.flavor == "jats"), None)
            or next((x for x in m.by_kind("fulltext") if x.reprocrowd.flavor in formats.BY_NAME), None)
        )
        if r is None:
            raise ApiError(409, "no_fulltext", "add a full text first")
    return _fulltext_text(pkg, r)


def _fulltext_text(pkg: Package, r: Resource) -> str:
    """The plain text of one full-text resource, as the app reads it (XML, Docling JSON, Markdown, DOCX or PDF)."""
    from . import formats
    flavor = r.reprocrowd.flavor
    p = pkg.path(r.path)
    if flavor in ("jats", "tei"):
        from .formats.xmlmap import PARSER
        root = etree.parse(str(p), PARSER.copy()).getroot()  # (a shared parser serializes threads)
        return " ".join([t for t in root.itertext() if t and t.strip()] + _xml_link_targets(root))
    if flavor == "docling":
        import json
        doc = json.loads(p.read_text(encoding="utf-8"))
        return " ".join(t.get("text", "") for t in doc.get("texts") or [] if t.get("text"))
    if flavor == "md":
        return p.read_text(encoding="utf-8")
    if flavor == "docx":
        return " ".join(_docx_texts(p))
    if flavor == "pdf":
        from .formats import pdf
        return " ".join(pdf.page_texts(p))
    raise ApiError(409, "no_fulltext", f"{r.name} ({formats.BY_NAME[flavor].description}) can't be scanned for links")


_URL = re.compile(r"https?://\S+", re.I)


def _xml_link_targets(root) -> list[str]:
    """The HTTP(S) URLs in link attributes (xlink:href, href, target), in document order. A link whose URL is only in
    an attribute (JATS <ext-link xlink:href>, TEI <ref target>) has no URL in the text."""
    out: list[str] = []
    for el in root.iter(tag=etree.Element):
        for key, value in el.attrib.items():
            if etree.QName(key).localname in ("href", "target"):
                out += _URL.findall(value)  # a TEI target can list several URIs
    return out


def _docx_texts(path: Path) -> list[str]:
    """The paragraphs of a DOCX body in document order, table cells included, then its external hyperlink targets
    (a hyperlink's URL is in the relationships, not in the text)."""
    import docx
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph
    d = docx.Document(str(path))
    body = d.element.body
    texts = [t for t in (Paragraph(p, d).text for p in body.iter(qn("w:p"))) if t.strip()]
    rels = {rid: r for rid, r in d.part.rels.items() if r.reltype == RT.HYPERLINK and r.is_external}
    used = [h.get(qn("r:id")) for h in body.iter(qn("w:hyperlink"))]
    order = list(dict.fromkeys(rid for rid in used if rid in rels))
    return texts + [rels[rid].target_ref for rid in order if _URL.match(rels[rid].target_ref)]


def acquire(pkg: Package, fulltext: str | None = None, role: str | None = None,
            note: str = "", unpack: bool = True, repos: Iterable[str] | None = None,
            selected: Iterable[str] | None = None, commits: dict[str, str] | None = None) -> dict:
    """Detect repository links in a manuscript and fetch them. Returns the links found, the resources added,
    and the failures: one per link whose repository couldn't be read (no ``file``), and one per file that
    couldn't be downloaded or was skipped for the download limit (with ``file`` and ``file_url``; ``code``
    ``acquire_too_large`` for skips). A failure never stops the other links or files.
    ``selected`` restricts the download to those file keys (``repo:source:path``); ``None`` fetches all.
    ``commits`` maps a git link's ``repo:source`` to the commit to fetch (the one a preview showed)."""
    text = manuscript_text(pkg, fulltext)
    links = detect(text, repos)
    resources: list[Resource] = []
    existing: list[Resource] = []
    failures: list[dict[str, str]] = []
    out_links: list[dict] = []
    chosen = set(selected) if selected is not None else None
    for link in links:
        if chosen is not None and not any(k.startswith(f"{link.repo}:{link.source}:") for k in chosen):
            out_links.append(_link_out(link))  # nothing chosen from it: don't even ask the repository
            continue
        job = _run(pkg, link, role, note, unpack, selected=chosen, pin=(commits or {}).get(f"{link.repo}:{link.source}"))
        resources += job.resources
        existing += [r for r in job.existing if r.name not in {x.name for x in existing}]
        out_links.append(_link_out(link, job) | {"added": [r.name for r in job.resources], "existing": [r.name for r in job.existing]})
        where = _where(link)
        if job.error:
            failures.append({**where, "code": job.error_code, "error": job.error})
        for f in job.failures:
            failures.append({**where, "file": f["file"], "file_url": f["url"], "code": f["code"], "error": f["error"]})
    return {"links": out_links, "resources": resources, "existing": existing, "failures": failures}
