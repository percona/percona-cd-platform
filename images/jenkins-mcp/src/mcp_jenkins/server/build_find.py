"""find_last_build: the newest build of each job whose parameters, stages or causes match a regex.

It answers "when did each job last run a build that used X" without the Script Console. Each job
costs one allBuilds request (parameters and causes of up to max_builds builds) plus one stage
request per build for the first stage_scan_builds builds. A call stops on a job count, a time
budget and an answer size, and returns next_cursor to continue.

The tool is a plain `def` so FastMCP runs it in a worker thread, off the event loop.
"""

import json
import re
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from fastmcp import Context
from requests.exceptions import RequestException

from mcp_jenkins.core.lifespan import MasterArg, jenkins
from mcp_jenkins.jenkins.rest_client import compile_user_regex
from mcp_jenkins.server import mcp
from mcp_jenkins.server.search import _bounded, _clamp

if TYPE_CHECKING:
    import re2

    from mcp_jenkins.jenkins.rest_client import Jenkins

_MAX_BUILDS_LIMIT = 500
_STAGE_SCAN_LIMIT = 50
_MAX_JOBS_LIMIT = 500
_TIME_BUDGET_LIMIT = 300
# The hits of one answer stay under this many characters of JSON, like a query_items page.
_PAGE_CHARS = 30_000
_MATCH_TEXT_CHARS = 120
_USER_CAUSE = 'hudson.model.Cause$UserIdCause'
_MATCH_FIELDS = ('parameters', 'stages', 'causes')


def _short(text: str) -> str:
    text = ' '.join(text.split())
    return text if len(text) <= _MATCH_TEXT_CHARS else text[:_MATCH_TEXT_CHARS] + '...'


def _causes(build: dict) -> list[dict]:
    return [
        c
        for a in build.get('actions') or []
        if isinstance(a, dict)
        for c in a.get('causes') or []
        if isinstance(c, dict)
    ]


def _parameters(build: dict) -> list[dict]:
    return [
        p
        for a in build.get('actions') or []
        if isinstance(a, dict)
        for p in a.get('parameters') or []
        if isinstance(p, dict)
    ]


def _user_ids(build: dict) -> list[str]:
    return [c.get('userId') or '' for c in _causes(build) if c.get('_class') == _USER_CAUSE]


def _cause_label(build: dict) -> str:
    """'user:<id>' for a build a user started, else the simple class name of its first cause."""
    causes = _causes(build)
    user = next((c for c in causes if c.get('_class') == _USER_CAUSE), None)
    if user is not None:
        return f'user:{user.get("userId") or "?"}'
    if causes:
        return (causes[0].get('_class') or '?').rsplit('.', 1)[-1].rsplit('$', 1)[-1]
    return '?'


def _parameter_match(build: dict, regex: 're2._Regexp') -> str | None:
    """A parameter whose value matches, or a boolean parameter set to true whose name matches."""
    for p in _parameters(build):
        name, value = str(p.get('name') or ''), p.get('value')
        if isinstance(value, str) and regex.search(value):
            return _short(f'parameter {name}={value}')
        if (value is True or value == 'true') and regex.search(name):
            return f'parameter {name}=true'
    return None


def _cause_match(build: dict, regex: 're2._Regexp') -> str | None:
    for c in _causes(build):
        text = c.get('shortDescription') or ''
        if regex.search(text):
            return _short(f'cause {text}')
    return None


def _fetch_builds(client: 'Jenkins', fullname: str, count: int) -> list[dict]:
    return client.get_job_builds_match(fullname=fullname, count=count)


def _stage_match(client: 'Jenkins', fullname: str, number: int, regex: 're2._Regexp') -> str | None:
    for stage in client.get_build_stages(fullname=fullname, number=number).stages:
        if regex.search(stage.name):
            return _short(f'stage {stage.name}')
    return None


def _started(build: dict) -> str:
    return datetime.fromtimestamp((build.get('timestamp') or 0) / 1000, tz=UTC).strftime('%Y-%m-%dT%H:%MZ')


def _scan_job(
    client: 'Jenkins',
    fullname: str,
    *,
    regex: 're2._Regexp',
    exclude_users: 're2._Regexp | None',
    fields: set[str],
    max_builds: int,
    stage_scan_builds: int,
    deadline: float,
    counters: dict,
) -> dict | None:
    """The newest finished, not excluded build of one job that matches, as a hit, or None.

    Raises TimeoutError when the budget runs out inside the job.
    """
    builds = _bounded(_fetch_builds, client, fullname, max_builds, deadline=deadline)
    if len(builds) >= max_builds:
        counters['jobs_at_build_cap'] += 1
    stage_checks = 0
    for build in builds:
        if build.get('building'):
            continue
        if exclude_users is not None and any(exclude_users.search(u) for u in _user_ids(build)):
            counters['builds_excluded'] += 1
            continue
        counters['builds_scanned'] += 1
        match = None
        if 'parameters' in fields:
            match = _parameter_match(build, regex)
        if match is None and 'causes' in fields:
            match = _cause_match(build, regex)
        if match is None and 'stages' in fields and stage_checks < stage_scan_builds:
            stage_checks += 1
            counters['stage_requests'] += 1
            try:
                match = _bounded(_stage_match, client, fullname, build.get('number'), regex, deadline=deadline)
            except RequestException as e:
                counters['errors'].append(
                    {'fullname': fullname, 'number': build.get('number'), 'error': f'stages: {type(e).__name__}'}
                )
        if match is not None:
            return {
                'fullname': fullname,
                'number': build.get('number'),
                'started': _started(build),
                'result': build.get('result') or 'NONE',
                'cause': _cause_label(build),
                'match': match,
            }
    return None


@mcp.tool(tags=['read', 'untrusted-content'])
def find_last_build(
    ctx: Context,
    pattern: str,
    match_in: list[Literal['parameters', 'stages', 'causes']] | None = None,
    fullname_pattern: str | None = None,
    exclude_folders: list[str] | None = None,
    exclude_user_pattern: str | None = None,
    max_builds: int = 300,
    stage_scan_builds: int = 10,
    max_jobs: int = 100,
    time_budget_seconds: int = 60,
    cursor: str | None = None,
    master: MasterArg = None,
) -> dict:
    """Find the newest build of each job whose parameters, stage names or causes match a regex.

    Answers "when did each job last run a build that used X" (an OS, a branch, a flag) across many
    jobs. Builds are read newest first and the first match per job wins. Running builds are skipped.

    Args:
        pattern: Regex (RE2), matched case-insensitively. A parameter matches when its value matches,
            or when it is a boolean set to true and its name matches.
        match_in: Any of parameters, stages, causes (default parameters). Stages cost one request per
            build, so only the first stage_scan_builds builds of a job are checked for stage names.
        fullname_pattern: Regex selecting jobs by full name (default every job on the master).
        exclude_folders: Folder names whose jobs are skipped, e.g. ["previews", "validation"].
        exclude_user_pattern: Regex on the user id of builds started by a user. Matching builds
            are skipped, e.g. "(?i)alice|bob" leaves out your own probe builds.
        max_builds: Newest builds read per job (capped at 500).
        stage_scan_builds: Builds per job checked for stage names, with "stages" in match_in (capped at 50).
        max_jobs: Jobs scanned per call (capped at 500).
        time_budget_seconds: Wall-clock budget per call (capped at 300).
        cursor: The next_cursor of the previous result. Call again with it until next_cursor is null.

    Returns:
        A dict: hits [{fullname, number, started (UTC), result, cause ("user:<id>" or the cause
        class), match}] for jobs with a match only, jobs_selected, jobs_scanned (this call),
        builds_scanned, builds_excluded, stage_requests, jobs_at_build_cap (jobs with no hit in
        max_builds builds may have older ones), errors, notes, timed_out and next_cursor.
    """
    notes: list[str] = []
    fields = set(match_in or ['parameters'])
    if not fields <= set(_MATCH_FIELDS):
        msg = f'match_in takes only {", ".join(_MATCH_FIELDS)}'
        raise ValueError(msg)
    max_builds = _clamp(max_builds, _MAX_BUILDS_LIMIT, 'max_builds', notes)
    stage_scan_builds = max(0, min(stage_scan_builds, _STAGE_SCAN_LIMIT))
    max_jobs = _clamp(max_jobs, _MAX_JOBS_LIMIT, 'max_jobs', notes)
    time_budget_seconds = _clamp(time_budget_seconds, _TIME_BUDGET_LIMIT, 'time_budget_seconds', notes)
    try:
        regex = compile_user_regex(pattern, re.IGNORECASE)
    except ValueError as e:
        msg = f'pattern: {e}'
        raise ValueError(msg) from e
    try:
        exclude_users = compile_user_regex(exclude_user_pattern) if exclude_user_pattern else None
    except ValueError as e:
        msg = f'exclude_user_pattern: {e}'
        raise ValueError(msg) from e
    prefixes = tuple(f'{f.strip("/")}/' for f in exclude_folders or [] if f.strip('/'))

    started = time.monotonic()
    deadline = started + time_budget_seconds
    client = jenkins(ctx, master)
    found = client.query_items(fullname_pattern=fullname_pattern)
    selected = sorted(
        i.fullname
        for i in found
        if getattr(i, 'lastBuild', None) is not None and i.fullname and not i.fullname.startswith(prefixes)
    )
    remaining = [name for name in selected if cursor is None or name > cursor]

    counters: dict = {
        'builds_scanned': 0,
        'builds_excluded': 0,
        'stage_requests': 0,
        'jobs_at_build_cap': 0,
        'errors': [],
    }
    hits: list[dict] = []
    size = 2
    done = 0
    timed_out = False
    for fullname in remaining[:max_jobs]:
        if time.monotonic() >= deadline:
            timed_out = True
            break
        try:
            hit = _scan_job(
                client,
                fullname,
                regex=regex,
                exclude_users=exclude_users,
                fields=fields,
                max_builds=max_builds,
                stage_scan_builds=stage_scan_builds,
                deadline=deadline,
                counters=counters,
            )
        except TimeoutError:
            # The job counts as done so the next call moves past it, and errors says it is incomplete.
            counters['errors'].append({'fullname': fullname, 'error': 'time budget spent inside this job'})
            done += 1
            timed_out = True
            break
        except (RequestException, ValueError) as e:
            counters['errors'].append({'fullname': fullname, 'error': f'builds: {type(e).__name__}'})
            done += 1
            continue
        if hit is not None:
            n = len(json.dumps(hit, separators=(',', ':'))) + 1
            if hits and size + n > _PAGE_CHARS:
                break
            hits.append(hit)
            size += n
        done += 1

    next_cursor = remaining[done - 1] if done and done < len(remaining) else None
    if not done and remaining:
        next_cursor = cursor
        notes.append('no job finished in this call, raise time_budget_seconds or lower max_builds')
    return {
        'pattern': pattern,
        'match_in': sorted(fields),
        'hits': hits,
        'jobs_selected': len(selected),
        'jobs_scanned': done,
        'builds_scanned': counters['builds_scanned'],
        'builds_excluded': counters['builds_excluded'],
        'stage_requests': counters['stage_requests'],
        'jobs_at_build_cap': counters['jobs_at_build_cap'],
        'errors': counters['errors'],
        'notes': notes,
        'timed_out': timed_out,
        'elapsed_seconds': round(time.monotonic() - started, 1),
        'next_cursor': next_cursor,
    }
