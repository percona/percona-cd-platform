import json
import re
from collections import deque
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from functools import reduce
from typing import Literal
from urllib.parse import quote

import re2
import requests
from bs4 import BeautifulSoup
from loguru import logger
from requests import Response
from requests.auth import HTTPBasicAuth
from requests.exceptions import HTTPError

from mcp_jenkins.jenkins import rest_endpoint
from mcp_jenkins.jenkins.model.build import Artifact, Build, BuildReplay, ChangeSetItem, PipelineStages
from mcp_jenkins.jenkins.model.item import (
    FreeStyleProject,
    ItemType,
    Job,
    serialize_item,
)
from mcp_jenkins.jenkins.model.node import Node
from mcp_jenkins.jenkins.model.queue import Queue, QueueItem

MAX_USER_PATTERN_LEN = 2000  # longest caller-supplied regex accepted by any tool

_MIB = 1024 * 1024
STREAM_CHUNK_BYTES = 64 * 1024
# An inline artifact answer holds at most 10 MiB of body, about 13 MiB once base64 encoded.
MAX_INLINE_ARTIFACT_BYTES = 10 * _MIB
# One console answer goes to an LLM client: 1 MiB is about 250k tokens, more than a client can use.
# The same bound limits what a console read buffers, plus one line and one chunk.
MAX_CONSOLE_BYTES = _MIB
# A console line is cut at this length, so a log without newlines never buffers past it.
MAX_CONSOLE_LINE_BYTES = 64 * 1024
# The projected test report of a 15k-case build is a few MiB. A body past this is refused.
MAX_TEST_REPORT_BYTES = 32 * _MIB


def _size_text(size: int) -> str:
    """A byte count as '10 MiB' when it is a whole number of MiB, else as bytes."""
    return f'{size // _MIB} MiB' if size and size % _MIB == 0 else f'{size} bytes'


class PayloadTooLargeError(ValueError):
    """A body from a master is larger than the limit of the tool that reads it."""


def _content_length(response: Response) -> int | None:
    """The Content-Length header as an int, or None when it is absent or not a number."""
    value = response.headers.get('Content-Length')
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def _read_capped(response: Response, max_bytes: int, refusal: str) -> bytearray:
    """Read a streamed body and refuse it once it passes max_bytes.

    A declared Content-Length above the cap is refused before any read. The cap also holds while
    reading, so at most max_bytes plus one chunk is ever held. The buffer is returned without a copy.
    """
    declared = _content_length(response)
    if declared is not None and declared > max_bytes:
        msg = f'{refusal} (Content-Length {declared} bytes)'
        raise PayloadTooLargeError(msg)
    body = bytearray()
    for chunk in response.iter_content(chunk_size=STREAM_CHUNK_BYTES):
        body.extend(chunk)
        if len(body) > max_bytes:
            msg = f'{refusal} (more than {max_bytes} bytes)'
            raise PayloadTooLargeError(msg)
    return body


def _console_line(raw: bytes | bytearray, max_line: int) -> tuple[str, int]:
    """Decode one console line, cut at max_line with a marker, with its answer size in bytes."""
    marker = f' [line cut at {max_line} bytes]' if len(raw) > max_line else ''
    kept = bytes(raw[:max_line]).removesuffix(b'\r')
    return kept.decode('utf-8', 'replace') + marker, len(kept) + len(marker) + 1


def _iter_console_lines(chunks: Iterable[bytes], max_line: int = MAX_CONSOLE_LINE_BYTES) -> Iterator[tuple[str, int]]:
    """Split a byte stream into (line, size) pairs while holding at most one line and one chunk.

    A line longer than max_line is cut there with a marker, and the rest of it is dropped.
    """
    pending = bytearray()
    dropping = False
    for chunk in chunks:
        pending.extend(chunk)
        start = 0
        while (newline := pending.find(b'\n', start)) != -1:
            if dropping:
                dropping = False
            else:
                yield _console_line(pending[start:newline], max_line)
            start = newline + 1
        del pending[:start]
        if len(pending) > max_line:
            if not dropping:
                yield _console_line(pending, max_line)
                dropping = True
            pending.clear()
    if pending and not dropping:
        yield _console_line(pending, max_line)


_PARAMETERS_TREE = 'property[parameterDefinitions[name,type,description,defaultParameterValue[value],choices]]'


# include_builds reads allBuilds (builds stops at 100) and needs longer than the default timeout:
# a cold master loads every requested build record from disk (ps80, 200 per job: 82 s cold, 8 s warm).
_BUILDS_TREE = 'allBuilds[number,result,timestamp,duration,building,actions[causes[shortDescription]]]{{0,{count}}}'
_BUILDS_TIMEOUT = 180

# The path part of an endpoint must not hold a dot segment, a backslash, a fragment marker or a
# percent-encoded dot, slash or backslash. The query part is free, it carries tree=...[...]{0,5}.
_UNSAFE_ENDPOINT_CHARS = re.compile(r'[\\#]|%2e|%2f|%5c', re.IGNORECASE)
# A node name must not hold a slash, a URL delimiter, a backslash or a percent sign. A job name part
# may hold a percent sign (a branch job such as dev%2Ffoo), because it is percent-encoded before use.
_UNSAFE_NAME_CHARS = ('/', '?', '#', '\\', '%')
_UNSAFE_JOB_PART_CHARS = ('?', '#', '\\')


def _check_endpoint_path(endpoint: str) -> None:
    """Raise ValueError when the path part of an endpoint is unsafe."""
    path = str(endpoint).split('?', 1)[0]
    if _UNSAFE_ENDPOINT_CHARS.search(path) or any(segment in ('.', '..') for segment in path.split('/')):
        msg = 'unsafe path in Jenkins endpoint'
        raise ValueError(msg)


def _check_name_part(value: str, kind: str, unsafe_chars: tuple[str, ...] = _UNSAFE_NAME_CHARS) -> None:
    """Raise ValueError for an empty, '.' or '..' name, or one that holds an unsafe character."""
    if not isinstance(value, str) or value in ('', '.', '..') or any(c in value for c in unsafe_chars):
        msg = f'unsafe {kind}: {value!r}'
        raise ValueError(msg)


def _parse_builds(builds: list | None) -> list[dict]:
    """Builds from an allBuilds projection: number, result, building, timestamp, duration, causes."""
    parsed = []
    for build in builds or []:
        if not isinstance(build, dict):
            continue
        causes = [
            c.get('shortDescription')
            for a in build.get('actions') or []
            if isinstance(a, dict)
            for c in a.get('causes') or []
            if isinstance(c, dict)
        ]
        parsed.append(
            {
                'number': build.get('number'),
                'result': build.get('result'),
                'building': bool(build.get('building')),
                'timestamp': build.get('timestamp'),
                'duration': build.get('duration'),
                'causes': list(dict.fromkeys(c for c in causes if c)),
            }
        )
    return parsed


def _parse_parameter_definitions(properties: list | None) -> list[dict]:
    """Flatten a job's `property[].parameterDefinitions` into name, type, defaultValue,
    description, and choices (only for choice parameters)."""
    params: list[dict] = []
    for prop in properties or []:
        for definition in prop.get('parameterDefinitions') or []:
            default = definition.get('defaultParameterValue') or {}
            entry = {
                'name': definition.get('name', ''),
                'type': definition.get('type', ''),
                'defaultValue': default.get('value', ''),
                'description': definition.get('description', ''),
            }
            if definition.get('choices'):
                entry['choices'] = definition['choices']
            params.append(entry)
    return params


# Python flag letters of a global group. RE2 knows i, m and s. a and u are dropped because RE2
# classes are ASCII and its input is UTF-8 already. x and L have no RE2 form.
_PY_FLAG_LETTERS = frozenset('aiLmsux')
_RE2_FLAG_LETTERS = 'ims'
_DROPPED_FLAG_LETTERS = frozenset('au')
_FLAG_LETTER_OF = {re.IGNORECASE: 'i', re.MULTILINE: 'm', re.DOTALL: 's'}

# A compiled RE2 program is cached by the re2 module (128 entries), so its memory budget bounds the cache.
_RE2_OPTIONS = re2.Options()
_RE2_OPTIONS.max_mem = 1 << 20
_RE2_OPTIONS.log_errors = False

# Constructs that backtracking engines accept and RE2 refuses, with the name the caller sees.
_UNSUPPORTED_GROUPS = (
    ('(?<=', 'lookbehind (?<=...)'),
    ('(?<!', 'negative lookbehind (?<!...)'),
    ('(?=', 'lookahead (?=...)'),
    ('(?!', 'negative lookahead (?!...)'),
    ('(?>', 'atomic group (?>...)'),
    ('(?P=', 'named backreference (?P=name)'),
    ('(?(', 'conditional group (?(...)...)'),
    ('(?#', 'comment group (?#...)'),
)


def _scan_pattern(pattern: str) -> tuple[list[tuple[int, int, str]], str | None]:
    """Walk a pattern outside escapes and character classes.

    Returns the spans of bare global flag groups such as (?i), and the name of the first construct
    that RE2 does not support, or None.
    """
    flag_groups: list[tuple[int, int, str]] = []
    unsupported: str | None = None
    i, n, in_class = 0, len(pattern), False
    while i < n:
        ch = pattern[i]
        if ch == '\\':
            nxt = pattern[i + 1 : i + 2]
            if unsupported is None and not in_class and nxt in set('123456789'):
                unsupported = f'backreference \\{nxt}'
            elif unsupported is None and nxt == 'Z':
                unsupported = r'\Z (use \z for the end of the text)'
            i += 2
            continue
        if in_class:
            in_class = ch != ']'
            i += 1
            continue
        if ch == '[':
            i += 1
            i += pattern[i : i + 1] == '^'
            i += pattern[i : i + 1] == ']'
            in_class = True
            continue
        if pattern.startswith('(?', i):
            end = i + 2
            while end < n and pattern[end] in _PY_FLAG_LETTERS:
                end += 1
            if end > i + 2 and pattern[end : end + 1] == ')':
                flag_groups.append((i, end + 1, pattern[i + 2 : end]))
                i = end + 1
                continue
            if unsupported is None:
                unsupported = next(
                    (name for prefix, name in _UNSUPPORTED_GROUPS if pattern.startswith(prefix, i)), None
                )
        elif ch in '*+?}' and pattern[i + 1 : i + 2] == '+' and unsupported is None:
            unsupported = f'possessive quantifier {ch}+'
        i += 1
    return flag_groups, unsupported


def hoist_inline_flags(pattern: str) -> str:
    """Move global flag groups that are not at the start, like 'a|(?i)b', to the front.

    Callers write them anywhere and mean the whole pattern. RE2 would apply a later group only
    from its position on, so every bare group is merged into one group at the front.
    """
    groups, _ = _scan_pattern(pattern)
    if not groups or (len(groups) == 1 and groups[0][0] == 0):
        return pattern
    flags = ''.join(dict.fromkeys(''.join(letters for _, _, letters in groups)))
    body, cursor = [], 0
    for start, end, _ in groups:
        body.append(pattern[cursor:start])
        cursor = end
    body.append(pattern[cursor:])
    return f'(?{flags}){"".join(body)}'


def compile_user_regex(pattern: str, flags: int = 0) -> 're2._Regexp':
    """Compile a caller-supplied pattern with the linear-time RE2 engine.

    Global flag groups are hoisted, and IGNORECASE, MULTILINE and DOTALL in flags become inline
    flags. Any failure raises ValueError with a message that names the cause.
    """
    if len(pattern) > MAX_USER_PATTERN_LEN:
        msg = f'pattern too long ({len(pattern)} > {MAX_USER_PATTERN_LEN} chars)'
        raise ValueError(msg)
    hoisted = hoist_inline_flags(pattern)
    groups, unsupported = _scan_pattern(hoisted)
    letters = set(groups[0][2]) if groups and groups[0][0] == 0 else set()
    body = hoisted[groups[0][1] :] if letters else hoisted
    for flag, letter in _FLAG_LETTER_OF.items():
        if flags & flag:
            letters.add(letter)
    if flags & ~(re.IGNORECASE | re.MULTILINE | re.DOTALL):
        msg = f'invalid regex pattern: flags {flags!r} are not supported'
        raise ValueError(msg)
    letters -= _DROPPED_FLAG_LETTERS
    if unknown := sorted(letters - set(_RE2_FLAG_LETTERS)):
        msg = (
            f'invalid regex pattern: the inline flag (?{"".join(unknown)}) is not supported. '
            f'Use only the flags i, m and s.'
        )
        raise ValueError(msg)
    prefix = ''.join(c for c in _RE2_FLAG_LETTERS if c in letters)
    final = f'(?{prefix}){body}' if prefix else body
    try:
        return re2.compile(final, _RE2_OPTIONS)
    except (re2.error, UnicodeEncodeError) as e:
        if unsupported is not None:
            msg = (
                f'invalid regex pattern: {unsupported} is not supported. Regex filters use the '
                'linear-time RE2 engine, which has no backreferences, lookaround, atomic groups or '
                'possessive quantifiers. Simplify the pattern, or use literal matching where the tool '
                'offers it (literal=True).'
            )
        else:
            detail = e.args[0] if e.args else e
            if isinstance(detail, bytes):
                detail = detail.decode('utf-8', 'replace')
            msg = f'invalid regex pattern: {detail} (RE2 syntax)'
        raise ValueError(msg) from e


def _compile_query_pattern(pattern: str | None) -> 're2._Regexp | None':
    """Compile a query_items filter pattern with the caller-pattern rules of compile_user_regex.

    An invalid, unsupported or over-long pattern raises a clean ValueError before any API call.
    """
    if not pattern:
        return None
    return compile_user_regex(pattern)


# Names that a catch-all such as ".", ".+" or "[\s\S]" matches and a narrowing pattern does not.
_CATCH_ALL_PROBES = ('\x00', '~', 'Q', '7', ' ')


def pattern_narrows(pattern: str | None) -> bool:
    """True when pattern is a valid regex that leaves some names out.

    A pattern that matches the empty string (".*", "a|.*", "x?") or every probe name (".", ".+")
    selects everything. An invalid pattern raises ValueError.
    """
    compiled = _compile_query_pattern(pattern)
    if compiled is None or compiled.search('') is not None:
        return False
    return not all(compiled.search(probe) for probe in _CATCH_ALL_PROBES)


def require_narrow_pattern(pattern: str, tool: str) -> None:
    """Reject a job-selecting regex that is invalid or matches every name.

    A fan-out tool would read every job for a catch-all. The pattern is compiled once up front,
    so a bad regex fails the call instead of every master or job.
    """
    if not pattern_narrows(pattern):
        msg = f'{tool} needs a fullname_pattern that narrows the jobs (it must not match every name)'
        raise ValueError(msg)


class Jenkins:
    DEFAULT_HEADERS = {'Content-Type': 'text/xml; charset=utf-8'}

    def __init__(
        self,
        *,
        url: str,
        username: str,
        password: str,
        timeout: int = 75,
        verify_ssl: bool = True,
    ) -> None:
        self.url = url
        self.timeout = timeout

        self._crumb_header = None

        self._session = requests.Session()
        self._session.auth = HTTPBasicAuth(username, password)
        self._session.verify = verify_ssl

    def endpoint_url(self, endpoint: str) -> str:
        """Construct the full URL for a given Jenkins REST endpoint.

        Args:
            endpoint: The Jenkins REST endpoint path.

        Returns:
            The full URL as a string. (e.g., https://example.com/crumbIssuer/api/json)

        Raises:
            ValueError: If the path part of the endpoint is unsafe. Every request URL is built here.
        """
        _check_endpoint_path(endpoint)
        return '/'.join(str(s).strip('/') for s in [self.url, endpoint])

    def request(
        self,
        method: Literal['GET', 'POST', 'PUT', 'DELETE', 'PATCH'],
        endpoint: str,
        *,
        data: dict | str = None,
        headers: dict = None,
        crumb: bool = True,
        params: dict = None,
        timeout: int | None = None,
    ) -> Response:
        """Send an HTTP request to a Jenkins REST endpoint.

        Args:
            method: HTTP method to use.
            endpoint: Jenkins REST endpoint path.
            data: Data to send.
            headers: Optional headers to include in the request.
            crumb: Whether to include a CSRF crumb header.
            params: Optional query parameters to include in the request.
            timeout: Seconds to wait for this request, instead of the client default.

        Returns:
            Response: The HTTP response object.

        Raises:
            HTTPError: If the response status is not successful.
        """
        url = self.endpoint_url(endpoint)
        if crumb:
            if headers is None:
                headers = {}
            headers.update(self.crumb_header)

        logger.debug(f'Sending [{method}] request to {url}')

        response = self._session.request(
            method=method,
            url=url,
            headers=headers,
            params=params,
            data=data,
            timeout=timeout or self.timeout,
        )

        # When a Jenkins HTTP session expires the cached CSRF crumb becomes
        # invalid and every POST returns 403.  Retry once with a fresh crumb
        # before giving up — this covers the stale-session case while still
        # surfacing genuine permission errors on the second attempt.
        if crumb and response.status_code == 403 and self._crumb_header:
            logger.warning('Received 403 with a cached crumb — refreshing crumb and retrying the request')
            self._crumb_header = None
            headers.update(self.crumb_header)
            response = self._session.request(
                method=method,
                url=url,
                headers=headers,
                params=params,
                data=data,
                timeout=timeout or self.timeout,
            )

        response.raise_for_status()

        return response

    @contextmanager
    def _stream(self, endpoint: str, params: dict | None = None) -> Iterator[Response]:
        """Open a streaming GET of an endpoint and close it on every path, an HTTP error included."""
        kwargs = {'params': params} if params else {}
        response = self._session.get(self.endpoint_url(endpoint), timeout=self.timeout, stream=True, **kwargs)
        try:
            response.raise_for_status()
            yield response
        finally:
            response.close()

    @property
    def crumb_header(self) -> dict[str, str]:
        """Get the CSRF crumb header for Jenkins requests.

        Returns:
            A dictionary containing the crumb header.
        """
        if self._crumb_header is None:
            try:
                response = self.request('GET', rest_endpoint.CRUMB, crumb=False)
                crumb = response.json()
                self._crumb_header = {crumb['crumbRequestField']: crumb['crumb']}
            except HTTPError as e:
                if e.response.status_code == 404:
                    self._crumb_header = {}
                else:
                    raise

        return self._crumb_header

    def _parse_fullname(self, fullname: str) -> tuple[str, str]:
        """Parse a fullname into folder URL and short name.

        Args:
            fullname: A string representing the full path (e.g., "folder1/folder2/name").

        Returns:
            A tuple containing:
                - folder: The constructed folder URL (e.g., "job/folder1/job/folder2/").
                - name: The last component of the path (e.g., "name").
            Every part is percent-encoded once, so both values are for an endpoint path only.

        Raises:
            ValueError: If a part is empty, '.' or '..', or holds '?', '#' or a backslash.
        """
        if not isinstance(fullname, str):
            msg = f'unsafe job fullname: {fullname!r}'
            raise ValueError(msg)
        parts = fullname.split('/')
        for part in parts:
            _check_name_part(part, 'job fullname', _UNSAFE_JOB_PART_CHARS)
        parts = [quote(part, safe='') for part in parts]
        name = parts[-1]
        folder = f'job/{"/job/".join(parts[:-1])}/' if len(parts) > 1 else ''
        return folder, name

    def _build_view_path(self, view_path: str) -> str:
        """Build a Jenkins view URL path from a slash-separated view path.

        Args:
            view_path: Slash-separated view path (e.g. "frontend/nightly").

        Returns:
            The Jenkins URL path segment (e.g. "view/frontend/view/nightly").
        """
        from urllib.parse import quote

        parts = [quote(p.strip(), safe='') for p in view_path.split('/') if p.strip()]
        return '/'.join(f'view/{p}' for p in parts)

    def get_views(self) -> list[dict]:
        """Get all top-level views from Jenkins.

        Returns:
            A list of dictionaries with 'name' and 'url' for each view.
        """
        response = self.request('GET', rest_endpoint.VIEWS)
        return response.json().get('views', [])

    def get_view(self, *, view_path: str, depth: int = 0) -> dict:
        """Get a specific view by path.

        Supports nested views using slash-separated paths
        (e.g. "All", "frontend/nightly", "frontend/nightly/nightly linux").

        Args:
            view_path: Slash-separated view path.
            depth: The depth of the information to retrieve.

        Returns:
            A dictionary with the view's name, jobs, and/or nested views.
        """
        url_path = self._build_view_path(view_path)
        response = self.request('GET', rest_endpoint.VIEW(view_path=url_path, depth=depth))
        return response.json()

    def get_queue(self, *, depth: int = 1) -> Queue:
        """Get queue.

        Args:
            depth: The depth of the information to retrieve.

        Returns:
            A list of QueueItem objects.
        """
        response = self.request('GET', rest_endpoint.QUEUE(depth=depth))
        return Queue.model_validate(response.json())

    def get_queue_item(self, *, id: int, depth: int = 0) -> 'QueueItem':
        """Get a queue item by its ID.

        Args:
            id: The ID of the queue item.
            depth: The depth of the information to retrieve.

        Returns:
            The QueueItem object.
        """
        response = self.request('GET', rest_endpoint.QUEUE_ITEM(id=id, depth=depth))
        return QueueItem.model_validate(response.json())

    def cancel_queue_item(self, *, id: int) -> None:
        """Cancel a queue item by its ID.

        Args:
            id: The ID of the queue item to cancel.
        """
        self.request('POST', rest_endpoint.QUEUE_CANCEL_ITEM(id=id))

    def get_node(self, *, name: str, depth: int = 0) -> Node:
        """Get a specific node by name.

        Args:
            name: The name of the node.
            depth: The depth of the information to retrieve.

        Returns:
            The Node object.
        """
        _check_name_part(name, 'node name')
        name = '(master)' if name in ('master', 'Built-In Node') else name
        response = self.request('GET', rest_endpoint.NODE(name=name, depth=depth))
        return Node.model_validate(response.json())

    def get_nodes(self, *, depth: int = 0) -> list[Node]:
        """Get a list of nodes connected to the Master

        Args:
            depth: The depth of the information to retrieve.

        Returns:
            A list of Node objects.
        """
        response = self.request('GET', rest_endpoint.NODES(depth=depth))
        return [Node.model_validate(node) for node in response.json()['computer']]

    def get_node_config(self, *, name: str) -> str:
        """Get the configuration for a node.

        Args:
            name: The name of the node.

        Returns:
            The node configuration as an XML string.
        """
        _check_name_part(name, 'node name')
        response = self.request('GET', rest_endpoint.NODE_CONFIG(name=name))
        return response.text

    def set_node_config(self, *, name: str, config_xml: str) -> None:
        """Set the configuration for a node.

        Args:
            name: The name of the node.
            config_xml: The node configuration as an XML string.
        """
        _check_name_part(name, 'node name')
        self.request(
            'POST',
            rest_endpoint.NODE_CONFIG(name=name),
            headers=self.DEFAULT_HEADERS,
            data=config_xml,
        )

    def get_build(self, *, fullname: str, number: int, depth: int = 0) -> Build:
        """Get build by fullname and number.

        Args:
            fullname: The fullname of the job.
            number: The build number.
            depth: The depth of the information to retrieve.

        Returns:
            The Build object.
        """
        folder, name = self._parse_fullname(fullname)
        response = self.request(
            'GET',
            rest_endpoint.BUILD(folder=folder, name=name, number=number, depth=depth),
        )
        return Build.model_validate(response.json())

    def get_build_console_output(
        self,
        *,
        fullname: str,
        number: int,
        pattern: str | None = None,
        offset: int = 0,
        limit: int | None = None,
        max_bytes: int = MAX_CONSOLE_BYTES,
    ) -> str:
        """Get the console output of a specific build.

        The console is read as a stream. The answer holds at most max_bytes of lines. When more
        lines would follow, it ends with a truncation line that gives the offset to continue from.

        Args:
            fullname: The fullname of the job.
            number: The build number.
            pattern: Optional regex pattern to filter lines (only matching lines are returned).
            offset: Number of lines to skip from the beginning (after pattern filtering).
            limit: Maximum number of lines to return (after pattern filtering and offset).
            max_bytes: Largest answer in bytes.

        Returns:
            The console output as a string.
        """
        folder, name = self._parse_fullname(fullname)
        compiled = compile_user_regex(pattern) if pattern else None

        matched: list[str] = []
        used = skipped = 0
        truncated = False
        with self._stream(rest_endpoint.BUILD_CONSOLE_OUTPUT(folder=folder, name=name, number=number)) as response:
            for line, size in _iter_console_lines(response.iter_content(chunk_size=STREAM_CHUNK_BYTES)):
                if compiled is not None and not compiled.search(line):
                    continue
                if skipped < offset:
                    skipped += 1
                    continue
                if used + size > max_bytes:
                    truncated = True
                    break
                matched.append(line)
                used += size
                if limit is not None and len(matched) >= limit:
                    break

        if truncated:
            matched.append(
                f'[output truncated: one call returns at most {max_bytes} bytes of console text. '
                f'Continue with offset={offset + len(matched)}, use get_build_console_tail for the end, '
                'or export_build_log for the whole log]'
            )
        return '\n'.join(matched)

    def get_build_console_tail(
        self, *, fullname: str, number: int, lines: int = 200, max_bytes: int = MAX_CONSOLE_BYTES
    ) -> str:
        """Return the last `lines` lines of a build's console without buffering the whole log.

        Streams the console and keeps only the most recent lines that fit in max_bytes, so it is
        cheap even on a multi-MB log. When the byte bound leaves lines out, a truncation line
        comes first. The failure summary and `Finished: <result>` marker live at the end.

        Args:
            fullname: The fullname of the job.
            number: The build number.
            lines: Number of trailing lines to return.
            max_bytes: Largest answer in bytes.

        Returns:
            The last `lines` lines joined by newlines.
        """
        folder, name = self._parse_fullname(fullname)
        tail: deque[tuple[str, int]] = deque()
        used = seen = 0
        with self._stream(rest_endpoint.BUILD_CONSOLE_OUTPUT(folder=folder, name=name, number=number)) as response:
            for line, size in _iter_console_lines(response.iter_content(chunk_size=STREAM_CHUNK_BYTES)):
                seen += 1
                tail.append((line, size))
                used += size
                while len(tail) > lines or used > max_bytes:
                    used -= tail.popleft()[1]

        text = [line for line, _ in tail]
        if len(text) < min(lines, seen):
            text.insert(
                0,
                f'[output truncated: the last {lines} lines are more than {max_bytes} bytes, only the last '
                f'{len(text)} are shown. Use export_build_log for the whole log]',
            )
        return '\n'.join(text)

    def stop_build(self, *, fullname: str, number: int) -> None:
        """Stop a running Jenkins build.

        Args:
            fullname: The fullname of the job.
            number: The build number.
        """
        folder, name = self._parse_fullname(fullname)
        self.request('POST', rest_endpoint.BUILD_STOP(folder=folder, name=name, number=number))

    def get_build_replay(self, *, fullname: str, number: int) -> BuildReplay:
        """Get the build replay of a specific build.

        If you want to get the pipeline source code of a specific build in Jenkins, you can use this method.

        Args:
            fullname: The fullname of the job.
            number: The build number.

        Returns:
            The build replay object containing the pipeline scripts.
        """

        folder, name = self._parse_fullname(fullname)
        response = self.request('GET', rest_endpoint.BUILD_REPLAY(folder=folder, name=name, number=number))

        soup = BeautifulSoup(response.text, 'html.parser')

        scripts = [textarea.text for textarea in soup.find_all('textarea', {'name': re.compile(r'_\..*Script.*')})]
        return BuildReplay(scripts=scripts)

    def get_build_parameters(self, *, fullname: str, number: int) -> dict:
        """Get the build parameters of a specific build.

        Args:
            fullname: The fullname of the job.
            number: The build number.

        Returns:
            A dictionary representing the build parameters.
        """
        folder, name = self._parse_fullname(fullname)
        response = self.request(
            'GET',
            rest_endpoint.BUILD_PARAMETERS(folder=folder, name=name, number=number),
        )

        for action in response.json().get('actions', []):
            if 'parameters' in action:
                return {p['name']: p.get('value') for p in action['parameters']}
        return {}

    def get_build_test_report(
        self,
        *,
        fullname: str,
        number: int,
        depth: int = 0,
        tree: str | None = None,
        max_bytes: int = MAX_TEST_REPORT_BYTES,
    ) -> dict:
        """Get the test report of a specific build.

        Args:
            fullname: The fullname of the job.
            number: The build number.
            depth: The depth of the information to retrieve.
            tree: Optional Jenkins `tree` field projection. When set it narrows the payload to the
                requested fields (e.g. drop per-case stdout/stderr/stackTrace), which keeps a large
                parallel-test report small. Jenkins prefers tree over depth when both are present.
            max_bytes: Largest report body read. A larger one raises PayloadTooLargeError.

        Returns:
            A dictionary representing the test report.
        """
        folder, name = self._parse_fullname(fullname)
        params = {'tree': tree} if tree else None
        endpoint = rest_endpoint.BUILD_TEST_REPORT(folder=folder, name=name, number=number, depth=depth)
        refusal = f'the test report is larger than the {_size_text(max_bytes)} read limit'
        with self._stream(endpoint, params=params) as response:
            body = _read_capped(response, max_bytes, refusal)
        return json.loads(body)

    def get_build_history(self, *, fullname: str, count: int = 10) -> list[Build]:
        """Get the most recent builds of a job.

        Args:
            fullname: The fullname of the job.
            count: The maximum number of recent builds to return.

        Returns:
            A list of Build objects, most recent first.
        """
        folder, name = self._parse_fullname(fullname)
        response = self.request(
            'GET',
            rest_endpoint.JOB_BUILDS(folder=folder, name=name, count=count),
        )
        return [Build.model_validate(b) for b in response.json().get('builds', [])]

    def get_job_builds(self, *, fullname: str, count: int) -> list[dict]:
        """The most recent `count` builds of one job from allBuilds, parsed like get_items(include_builds)."""
        folder, name = self._parse_fullname(fullname)
        response = self.request(
            'GET',
            rest_endpoint.JOB_ALL_BUILDS(folder=folder, name=name, count=count),
            timeout=_BUILDS_TIMEOUT,
        )
        return _parse_builds(response.json().get('allBuilds'))

    def get_job_builds_match(self, *, fullname: str, count: int) -> list[dict]:
        """The newest `count` builds of one job from allBuilds, raw, with parameters and causes.

        Each cause carries its _class, userId (user causes only) and shortDescription.
        """
        folder, name = self._parse_fullname(fullname)
        response = self.request(
            'GET',
            rest_endpoint.JOB_ALL_BUILDS_MATCH(folder=folder, name=name, count=count),
            timeout=_BUILDS_TIMEOUT,
        )
        builds = response.json().get('allBuilds')
        return [b for b in builds if isinstance(b, dict)] if isinstance(builds, list) else []

    def get_build_walk(self, *, fullname: str, count: int = 10) -> list[dict]:
        """Get the most recent builds of a job with their parameters and test counts, in one request.

        Args:
            fullname: The fullname of the job.
            count: The maximum number of recent builds to return.

        Returns:
            Raw build dicts, most recent first, each with an `actions` list to parse.
        """
        folder, name = self._parse_fullname(fullname)
        response = self.request(
            'GET',
            rest_endpoint.JOB_BUILDS_WALK(folder=folder, name=name, count=count),
        )
        return response.json().get('builds', [])

    def get_build_stages(self, *, fullname: str, number: int) -> PipelineStages:
        """Get the pipeline stage breakdown of a build via the Stage View workflow API.

        Returns empty stages for a freestyle job or when the pipeline-stage-view plugin is
        absent (the wfapi endpoint 404s in both cases).

        Args:
            fullname: The fullname of the job.
            number: The build number.

        Returns:
            A PipelineStages object (empty stages if not a pipeline build).
        """
        folder, name = self._parse_fullname(fullname)
        try:
            response = self.request(
                'GET',
                rest_endpoint.BUILD_WORKFLOW_DESCRIBE(folder=folder, name=name, number=number),
            )
        except HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return PipelineStages()
            raise
        return PipelineStages.model_validate(response.json())

    def get_build_changeset(self, *, fullname: str, number: int) -> list[ChangeSetItem]:
        """Get the SCM changes (commits) included in a build.

        Merges the freestyle `changeSet` (single object) and pipeline `changeSets` (list)
        shapes, flattening author.fullName to a plain author name.

        Args:
            fullname: The fullname of the job.
            number: The build number.

        Returns:
            A list of ChangeSetItem objects across all change sets.
        """
        folder, name = self._parse_fullname(fullname)
        response = self.request(
            'GET',
            rest_endpoint.BUILD_CHANGESETS(folder=folder, name=name, number=number),
        )
        data = response.json()

        raw_sets = []
        change_set = data.get('changeSet')
        if isinstance(change_set, dict):
            raw_sets.append(change_set)
        change_sets = data.get('changeSets')
        if isinstance(change_sets, list):
            raw_sets.extend(change_sets)

        items = []
        for raw in raw_sets:
            for item in (raw or {}).get('items', []):
                author = item.get('author') or {}
                items.append(
                    ChangeSetItem(
                        commitId=item.get('commitId'),
                        author=author.get('fullName'),
                        msg=item.get('msg'),
                        timestamp=item.get('timestamp'),
                        affectedPaths=item.get('affectedPaths', []),
                    )
                )
        return items

    def get_build_artifacts(self, *, fullname: str, number: int) -> list[Artifact]:
        """Get the list of artifacts from a specific build.

        Args:
            fullname: The fullname of the job.
            number: The build number.

        Returns:
            A list of Artifact objects.
        """
        folder, name = self._parse_fullname(fullname)
        response = self.request(
            'GET',
            rest_endpoint.BUILD_ARTIFACTS(folder=folder, name=name, number=number),
        )
        return [Artifact.model_validate(a) for a in response.json().get('artifacts', [])]

    def get_build_artifact(
        self, *, fullname: str, number: int, relative_path: str, max_bytes: int = MAX_INLINE_ARTIFACT_BYTES
    ) -> bytearray:
        """Download the content of a specific artifact from a build, up to max_bytes.

        Args:
            fullname: The fullname of the job.
            number: The build number.
            relative_path: The relative path of the artifact.
            max_bytes: Largest artifact read inline. A larger one raises PayloadTooLargeError.

        Returns:
            The artifact content as a bytearray, the read buffer itself.
        """
        folder, name = self._parse_fullname(fullname)
        endpoint = rest_endpoint.BUILD_ARTIFACT(folder=folder, name=name, number=number, relative_path=relative_path)
        refusal = (
            f'the artifact is larger than the inline limit of {_size_text(max_bytes)}. '
            'Use export_build_artifact for the whole file, or grep_build_artifact to search a text artifact'
        )
        with self._stream(endpoint) as response:
            return _read_capped(response, max_bytes, refusal)

    def get_build_artifact_url(self, *, fullname: str, number: int, relative_path: str) -> str:
        """Get the direct URL of a specific artifact from a build.

        Args:
            fullname: The fullname of the job.
            number: The build number.
            relative_path: The relative path of the artifact.

        Returns:
            The direct URL of the artifact as a string.
        """
        folder, name = self._parse_fullname(fullname)
        return self.endpoint_url(
            rest_endpoint.BUILD_ARTIFACT(folder=folder, name=name, number=number, relative_path=relative_path),
        )

    @contextmanager
    def stream_build_console_output(self, *, fullname: str, number: int) -> Iterator[Response]:
        """Open a streaming GET of the whole raw console log.

        Yields an open response with stream=True so the caller can pipe response.raw straight to a
        sink without buffering the whole log in memory. Unlike get_build_console_output this applies
        no line filtering. decode_content lets the caller read decompressed bytes from response.raw.

        Args:
            fullname: The fullname of the job.
            number: The build number.

        Yields:
            The open requests.Response; closed when the context exits.
        """
        folder, name = self._parse_fullname(fullname)
        with self._stream(rest_endpoint.BUILD_CONSOLE_OUTPUT(folder=folder, name=name, number=number)) as response:
            response.raw.decode_content = True
            yield response

    @contextmanager
    def stream_build_artifact(self, *, fullname: str, number: int, relative_path: str) -> Iterator[Response]:
        """Open a streaming GET of a build artifact's raw bytes.

        Yields an open response with stream=True so the caller can pipe response.raw straight to a
        sink without buffering the whole artifact in memory (unlike get_build_artifact, which reads
        up to its inline limit). The caller must validate relative_path; it is interpolated into the URL.

        Args:
            fullname: The fullname of the job.
            number: The build number.
            relative_path: The relative path of the artifact.

        Yields:
            The open requests.Response; closed when the context exits.
        """
        folder, name = self._parse_fullname(fullname)
        endpoint = rest_endpoint.BUILD_ARTIFACT(folder=folder, name=name, number=number, relative_path=relative_path)
        with self._stream(endpoint) as response:
            response.raw.decode_content = True
            yield response

    def get_running_builds(self) -> list[Build]:
        """Get all running builds across all nodes, deduplicated.

        A build that occupies several executors (e.g. a parallel pipeline) appears once per
        executor in the node data; keying by build URL returns each running build once. The
        executor's currentExecutable carries no `building` flag, so it is set True here (a
        currently-executing build is building by definition).

        Returns:
            A list of unique running Build objects (number, url, timestamp, building=True).
        """
        builds: dict[str, Build] = {}

        for node in self.get_nodes(depth=2):
            for executor in node.executors:
                executable = executor.currentExecutable
                if executable and executable.number:
                    build = Build.model_validate(executable.model_dump(mode='json'))
                    build.building = True
                    builds[build.url] = build

        return list(builds.values())

    def get_items(
        self,
        *,
        folder_depth: int | None = None,
        folder_depth_per_request: int = 10,
        include_parameters: bool = False,
        include_builds: int = 0,
    ) -> list[ItemType]:
        """Get items in the Jenkins instance up to a specified folder depth.

        Args:
            folder_depth: The maximum depth of folders to traverse. If None, traverses all levels.
            folder_depth_per_request: The depth of folders to request per API call.
            include_parameters: Also fetch each job's parameter definitions in the same request,
                set on the item's `parameters` field.
            include_builds: Also fetch up to this many most recent builds per job in the same
                request, set on the item's `builds` field (0 = none).

        Returns:
            A list of ItemType objects representing the items.
        """
        fields = 'url,color,name,lastBuild[number,url],assignedLabel[name]'
        if include_parameters:
            fields += f',{_PARAMETERS_TREE}'
        if include_builds:
            fields += ',' + _BUILDS_TREE.format(count=include_builds)
        query = reduce(
            lambda q, _: f'jobs[{fields},{q}]',
            range(folder_depth_per_request),
            'jobs',
        )
        response = self.request(
            'GET',
            rest_endpoint.ITEMS(folder='', query=query),
            timeout=_BUILDS_TIMEOUT if include_builds else None,
        )

        items = []

        item_stack = [(0, [], response.json()['jobs'])]
        for level, path, level_items in item_stack:
            current_items = level_items if isinstance(level_items, list) else [level_items]

            for item in current_items:
                job_path = path + [item['name']]
                item.setdefault('fullname', '/'.join(job_path))
                if include_parameters and not isinstance(item.get('jobs'), list):
                    item['parameters'] = _parse_parameter_definitions(item.pop('property', None))
                if include_builds and 'allBuilds' in item:
                    item['builds'] = _parse_builds(item.pop('allBuilds'))
                items.append(serialize_item(item))

                children = item.get('jobs')
                if isinstance(children, list) and (folder_depth is None or level < folder_depth):
                    item_stack.append((level + 1, job_path, children))

        return items

    def get_item(self, *, fullname: str, depth: int = 0) -> ItemType:
        """Get item by its fullname.

        Args:
            fullname: The full name of the item (e.g., "folder1/folder2/item").
            depth: The depth of the information to retrieve.

        Returns:
            The ItemType object representing the item.
        """
        folder, name = self._parse_fullname(fullname)
        response = self.request('GET', rest_endpoint.ITEM(folder=folder, name=name, depth=depth))
        return serialize_item(response.json())

    def get_item_config(self, *, fullname: str) -> str:
        """Get item configuration by its fullname.

        Args:
            fullname: The full name of the item (e.g., "folder1/folder2/item").

        Returns:
            The item configuration as an XML string.
        """
        folder, name = self._parse_fullname(fullname)
        response = self.request('GET', rest_endpoint.ITEM_CONFIG(folder=folder, name=name))
        return response.text

    def get_item_parameters(self, *, fullname: str) -> list[dict]:
        """Return a job's parameter definitions via the job API (Job/Read).

        Reads parameterDefinitions from the standard job api/json, not config.xml, which needs
        Job/ExtendedRead that the read-only service identity does not hold.

        Args:
            fullname: The full name of the item (e.g., "folder1/folder2/item").

        Returns:
            One dict per parameter: name, type, defaultValue, description, and choices (only for
            choice parameters).
        """
        folder, name = self._parse_fullname(fullname)
        response = self.request('GET', rest_endpoint.ITEM_PARAMETERS(folder=folder, name=name))
        return _parse_parameter_definitions(response.json().get('property'))

    def set_item_config(self, *, fullname: str, config_xml: str) -> None:
        """Set item configuration by its fullname.

        Args:
            fullname: The full name of the item (e.g., "folder1/folder2/item").
            config_xml: The item configuration as an XML string.
        """
        folder, name = self._parse_fullname(fullname)
        self.request(
            'POST',
            rest_endpoint.ITEM_CONFIG(folder=folder, name=name),
            headers=self.DEFAULT_HEADERS,
            data=config_xml,
        )

    def create_item(self, *, fullname: str, config_xml: str) -> None:
        """Create a new item (job/folder) from a config.xml under its parent folder.

        The parent folder must already exist; Jenkins returns an error if an item with this
        fullname is already present. The leaf name is sent as the createItem `name` query param.

        Args:
            fullname: The full name of the item to create (e.g., "folder1/new-job").
            config_xml: The item configuration as an XML string.
        """
        folder, _ = self._parse_fullname(fullname)
        # requests encodes query params itself, so the createItem name stays unencoded.
        self.request(
            'POST',
            rest_endpoint.ITEM_CREATE(folder=folder),
            headers=self.DEFAULT_HEADERS,
            data=config_xml,
            params={'name': fullname.split('/')[-1]},
        )

    def delete_item(self, *, fullname: str) -> None:
        """Delete an item (job/folder) by its fullname, including its build history.

        Args:
            fullname: The full name of the item (e.g., "folder1/folder2/item").
        """
        folder, name = self._parse_fullname(fullname)
        self.request('POST', rest_endpoint.ITEM_DELETE(folder=folder, name=name))

    def query_items(
        self,
        *,
        folder_depth: int | None = None,
        folder_depth_per_request: int = 10,
        class_pattern: str | None = None,
        fullname_pattern: str | None = None,
        color_pattern: str | None = None,
        label_pattern: str | None = None,
        include_parameters: bool = False,
        include_builds: int = 0,
    ) -> list['ItemType']:
        """Query items by specific field patterns.

        Args:
            folder_depth: The maximum depth of folders to traverse. If None, traverses all levels.
            folder_depth_per_request: The depth of folders to request per API call.
            class_pattern: The pattern of the _class.
            fullname_pattern: The pattern of the fullname.
            color_pattern: The pattern of the color.
            label_pattern: The pattern of the assigned agent label. Matches freestyle/matrix jobs
                (which expose assignedLabel); pipeline jobs keep their label in the Jenkinsfile and
                so never match.
            include_parameters: Also fetch each job's parameter definitions (same single request).
            include_builds: Also fetch up to this many recent builds per job (same single request).

        Returns:
            A list of ItemType objects matching the specified patterns.
        """
        class_re, fullname_re, color_re, label_re = (
            _compile_query_pattern(pattern)
            for pattern in (class_pattern, fullname_pattern, color_pattern, label_pattern)
        )

        items = self.get_items(
            folder_depth=folder_depth,
            folder_depth_per_request=folder_depth_per_request,
            include_parameters=include_parameters,
            include_builds=include_builds,
        )

        result = []

        for item in items:
            if class_re and not class_re.search(item.class_):
                continue
            # fullname may be None for some items
            if item.fullname is None or (fullname_re and not fullname_re.search(item.fullname)):
                continue
            if color_re:
                # Only Job has color attribute
                if not isinstance(item, Job | FreeStyleProject) or not color_re.search(item.color):
                    continue
            if label_re:
                label = item.assigned_label_name()
                if label is None or not label_re.search(label):
                    continue
            result.append(item)

        return result

    def build_item(
        self,
        *,
        fullname: str,
        build_type: Literal['build', 'buildWithParameters'],
        data: dict | None = None,
    ) -> int:
        """Trigger a build for a specific item.

        Warnings:
            If your job is configured with parameters, you must use 'buildWithParameters' as build_type.

        Args:
            fullname: The fullname of the job.
            build_type: The type of build to trigger.
            data: The parameters to trigger the build with. Required if build_type is 'buildWithParameters'.

        Return:
            The queue item number of the job.
        """
        folder, name = self._parse_fullname(fullname)
        response = self.request(
            'POST',
            rest_endpoint.ITEM_BUILD(folder=folder, name=name, build_type=build_type),
            data=data,
        )

        return int(response.headers.get('Location', None).strip('/').split('/')[-1])

    def get_plugins(self, *, depth: int = 0) -> list[dict]:
        """Get a list of all installed plugins.

        Args:
            depth: The depth of the information to retrieve.

        Returns:
            A list of plugin dictionaries.
        """
        response = self.request('GET', rest_endpoint.PLUGIN_LIST(depth=depth))
        return response.json().get('plugins', [])

    def get_plugin(self, *, short_name: str, depth: int = 2) -> dict | None:
        """Get a specific plugin by short name.

                Args:
                    short_name: The short name of the plugin.
                    depth: The depth of the information to retrieve. Default is 2 (includes dependencies).

        Returns:
                    A list of plugins that can be downgraded.
        """
        plugins = self.get_plugins(depth=depth)
        for plugin in plugins:
            if plugin.get('shortName') == short_name:
                return plugin
        return None

    def get_plugins_with_problems(self) -> list[dict]:
        """Get a list of plugins that have dependency problems.

        Checks each plugin's dependencies against the installed plugins
        to identify missing dependencies or version mismatches.

        Returns:
            A list of plugins with dependency problems.
        """
        jenkins_version = self._get_jenkins_version()
        plugins = self.get_plugins(depth=2)

        installed = {p['shortName']: p for p in plugins}

        problems = []
        for plugin in plugins:
            short_name = plugin.get('shortName', '')
            version = plugin.get('version', '')
            required_core = plugin.get('requiredCoreVersion', '')

            if required_core and jenkins_version:
                if not self._is_core_compatible(jenkins_version, required_core):
                    problems.append(
                        {
                            'shortName': short_name,
                            'problem': 'incompatible_core_version',
                            'pluginVersion': version,
                            'requiredCoreVersion': required_core,
                            'jenkinsVersion': jenkins_version,
                            'severity': 'error',
                            'message': (
                                f'Plugin requires Jenkins {required_core}, but current version is {jenkins_version}'
                            ),
                        }
                    )

            if not plugin.get('enabled'):
                problems.append(
                    {
                        'shortName': short_name,
                        'problem': 'plugin_disabled',
                        'pluginVersion': version,
                        'severity': 'warning',
                        'message': 'Plugin is currently disabled',
                    }
                )

            deps = plugin.get('dependencies', [])
            for dep in deps:
                dep_name = dep.get('shortName', '')
                dep_version = dep.get('version', '')
                is_optional = dep.get('optional', False)
                is_bundled = dep.get('bundled', False)

                if dep_name not in installed:
                    if is_optional:
                        problems.append(
                            {
                                'shortName': short_name,
                                'problem': 'missing_optional_dependency',
                                'dependency': dep_name,
                                'requiredVersion': dep_version,
                                'severity': 'info',
                                'message': f'Missing optional dependency: {dep_name}',
                            }
                        )
                    elif not is_bundled:
                        problems.append(
                            {
                                'shortName': short_name,
                                'problem': 'missing_dependency',
                                'dependency': dep_name,
                                'requiredVersion': dep_version,
                                'severity': 'error',
                                'message': f'Missing required dependency: {dep_name}',
                            }
                        )
                else:
                    installed_ver = installed[dep_name].get('version', '')
                    if dep_version and installed_ver and installed_ver != dep_version:
                        if self._is_version_greater(installed_ver, dep_version):
                            continue
                        if is_optional:
                            problems.append(
                                {
                                    'shortName': short_name,
                                    'problem': 'version_mismatch_optional',
                                    'dependency': dep_name,
                                    'requiredVersion': dep_version,
                                    'installedVersion': installed_ver,
                                    'severity': 'info',
                                    'message': (
                                        f'Optional dependency {dep_name} version mismatch: '
                                        f'required {dep_version}, installed {installed_ver}'
                                    ),
                                }
                            )
                        else:
                            problems.append(
                                {
                                    'shortName': short_name,
                                    'problem': 'version_mismatch',
                                    'dependency': dep_name,
                                    'requiredVersion': dep_version,
                                    'installedVersion': installed_ver,
                                    'severity': 'error',
                                    'message': (
                                        f'Dependency {dep_name} version mismatch: '
                                        f'required {dep_version}, installed {installed_ver}'
                                    ),
                                }
                            )

        return problems

    def get_plugins_with_updates(self, depth: int = 0) -> list[dict]:
        """Get plugins that have available updates.

        Args:
            depth: The depth of the information to retrieve.

        Returns:
            A list of plugins with available updates.
        """
        plugins = self.get_plugins(depth=depth)
        return [
            {
                'shortName': p.get('shortName'),
                'longName': p.get('longName'),
                'version': p.get('version'),
            }
            for p in plugins
            if p.get('hasUpdate')
        ]

    def get_plugins_with_backup(self, depth: int = 0) -> list[dict]:
        """Get plugins that can be downgraded.

        Plugins with backupVersion and downgradable=true can be rolled back.

        Args:
            depth: The depth of the information to retrieve.

        Returns:
            A list of plugins that can be downgraded.
        """
        response = self.request('GET', rest_endpoint.PLUGIN_LIST(depth=depth))
        plugins = response.json().get('plugins', [])
        return [
            {
                'shortName': p.get('shortName'),
                'longName': p.get('longName'),
                'version': p.get('version'),
                'backupVersion': p.get('backupVersion'),
                'downgradable': p.get('downgradable'),
            }
            for p in plugins
            if p.get('backupVersion') and p.get('downgradable')
        ]

    def get_version(self) -> str:
        """Return the Jenkins core version from the X-Jenkins response header.

        Doubles as a lightweight liveness/auth check: a successful call means the
        master is reachable and the credentials are accepted.
        """
        return self._get_jenkins_version()

    def _get_jenkins_version(self) -> str:
        """Get the Jenkins core version from response header."""
        response = self.request('GET', '', crumb=False)
        return response.headers.get('X-Jenkins', '')

    def _is_core_compatible(self, jenkins_ver: str, required_ver: str) -> bool:
        """Check if Jenkins version is compatible with required core version."""
        if not isinstance(jenkins_ver, str) or not isinstance(required_ver, str):
            return True

        def normalize_version(v: str) -> tuple:
            parts = v.split('.')
            return tuple(int(p) if p.isdigit() else 0 for p in parts[:3])

        core = normalize_version(jenkins_ver)
        required = normalize_version(required_ver)
        return core >= required

    def _is_version_greater(self, installed_ver: str, required_ver: str) -> bool:
        """Check if installed version is greater than required version."""
        if not isinstance(installed_ver, str) or not isinstance(required_ver, str):
            return False

        def normalize_version(v: str) -> tuple:
            parts = v.split('.')
            return tuple(int(p) if p.isdigit() else 0 for p in parts[:3])

        installed = normalize_version(installed_ver)
        required = normalize_version(required_ver)
        return installed > required

    def get_plugin_dependency_graph(self, short_name: str) -> dict:
        """Get dependency graph for a specific plugin in Graphviz format.

        Recursively analyzes dependencies down to leaf nodes (plugins with no dependencies).

        Args:
            short_name: The short name of the plugin to analyze.

        Returns:
            A dictionary containing 'nodes' and 'edges' for Graphviz rendering.
        """
        plugins = self.get_plugins(depth=2)
        installed = {p['shortName']: p for p in plugins}

        if short_name not in installed:
            return {'nodes': [], 'edges': [], 'error': f'Plugin not found: {short_name}'}

        nodes = []
        edges = []
        visited = set()

        def traverse(name: str) -> None:
            if name in visited:
                return
            visited.add(name)

            if name not in installed:
                nodes.append({'id': name, 'label': name, 'status': 'missing'})
                return

            plugin = installed[name]
            nodes.append(
                {
                    'id': name,
                    'label': f'{name}\n({plugin.get("version", "?")})',
                    'status': 'installed',
                }
            )

            deps = plugin.get('dependencies', [])
            for dep in deps:
                dep_name = dep.get('shortName', '')
                edges.append({'from': name, 'to': dep_name})
                traverse(dep_name)

        traverse(short_name)

        return {'nodes': nodes, 'edges': edges}

    def run_script(self, script: str) -> str:  # noqa: N802
        """Execute a Groovy script on Jenkins.

        Args:
            script: The Groovy script code to execute.

        Returns:
            The result of the script execution.
        """
        response = self.request('POST', rest_endpoint.SCRIPT_TEXT, data={'script': script.encode('utf-8')})

        result = response.text
        result_prefix = 'Result: '
        if result.startswith(result_prefix):
            return result[len(result_prefix) :].rstrip('\n')
        return result
