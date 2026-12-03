import inspect

import pytest
from requests.exceptions import ConnectionError as RequestsConnectionError

from mcp_jenkins.jenkins.model.build import PipelineStage, PipelineStages
from mcp_jenkins.server import build_find

_USER = 'hudson.model.Cause$UserIdCause'
_TIMER = 'hudson.triggers.TimerTrigger$TimerTriggerCause'
_TS = 1788739200000  # 2026-09-07T00:00Z


@pytest.fixture
def mock_jenkins(mocker):
    client = mocker.Mock()
    mocker.patch('mcp_jenkins.server.build_find.jenkins', return_value=client)
    client.get_build_stages.return_value = PipelineStages()
    return client


def _job(mocker, fullname: str, *, built: bool = True):
    return mocker.Mock(fullname=fullname, lastBuild=mocker.Mock() if built else None)


def _build(number: int, *, params=None, user=None, cause=_TIMER, building=False, result='SUCCESS') -> dict:
    causes = [{'_class': _USER, 'userId': user, 'shortDescription': f'Started by user {user}'}] if user else []
    if not user:
        causes = [{'_class': cause, 'shortDescription': 'Started by timer'}]
    actions = [{'causes': causes}]
    if params is not None:
        actions.append({'parameters': [{'name': k, 'value': v} for k, v in params.items()]})
    return {'number': number, 'result': result, 'timestamp': _TS, 'building': building, 'actions': actions}


def _stages(*names: str) -> PipelineStages:
    return PipelineStages(stages=[PipelineStage(id=str(i), name=n) for i, n in enumerate(names)])


def _call(mocker, **kwargs: object):
    return build_find.find_last_build(mocker.Mock(), **kwargs)


def test_tool_is_sync_so_fastmcp_offloads_it():
    assert not inspect.iscoroutinefunction(build_find.find_last_build)


def test_parameter_value_hit_returns_newest_match(mock_jenkins, mocker):
    mock_jenkins.query_items.return_value = [_job(mocker, 'j1'), _job(mocker, 'j2'), _job(mocker, 'folder')]
    mock_jenkins.query_items.return_value[2].lastBuild = None
    mock_jenkins.get_job_builds_match.side_effect = lambda fullname, count: {
        'j1': [_build(9, params={'OS': 'jammy'}), _build(8, params={'OS': 'Debian-Bullseye'}, user='manika')],
        'j2': [_build(4, params={'OS': 'noble'})],
    }[fullname]

    result = _call(mocker, pattern='bullseye')

    assert result['hits'] == [
        {
            'fullname': 'j1',
            'number': 8,
            'started': '2026-09-07T00:00Z',
            'result': 'SUCCESS',
            'cause': 'user:manika',
            'match': 'parameter OS=Debian-Bullseye',
        }
    ]
    assert result['jobs_selected'] == 2
    assert result['jobs_scanned'] == 2
    assert result['builds_scanned'] == 3
    assert result['next_cursor'] is None
    mock_jenkins.get_build_stages.assert_not_called()


def test_boolean_parameter_named_like_the_pattern_hits(mock_jenkins, mocker):
    mock_jenkins.query_items.return_value = [_job(mocker, 'j1')]
    mock_jenkins.get_job_builds_match.return_value = [
        _build(3, params={'PUSHBULLSEYE': False}),
        _build(2, params={'PUSHBULLSEYE': True}),
    ]

    result = _call(mocker, pattern='bullseye')

    assert result['hits'][0]['number'] == 2
    assert result['hits'][0]['match'] == 'parameter PUSHBULLSEYE=true'
    assert result['hits'][0]['cause'] == 'TimerTriggerCause'


def test_stage_hit_only_within_stage_scan_builds(mock_jenkins, mocker):
    mock_jenkins.query_items.return_value = [_job(mocker, 'j1')]
    mock_jenkins.get_job_builds_match.return_value = [_build(n, params={}) for n in (176, 175, 174)]
    stages = {176: _stages('Build'), 175: _stages('Build'), 174: _stages('Debian Bullseye(11) AMD')}
    mock_jenkins.get_build_stages.side_effect = lambda fullname, number: stages[number]

    result = _call(mocker, pattern='bullseye', match_in=['parameters', 'stages'], stage_scan_builds=3)

    assert result['hits'][0]['number'] == 174
    assert result['hits'][0]['match'] == 'stage Debian Bullseye(11) AMD'
    assert result['stage_requests'] == 3

    mock_jenkins.get_build_stages.reset_mock()
    result = _call(mocker, pattern='bullseye', match_in=['stages'], stage_scan_builds=2)

    assert result['hits'] == []
    assert mock_jenkins.get_build_stages.call_count == 2


def test_excluded_user_and_running_builds_are_skipped(mock_jenkins, mocker):
    mock_jenkins.query_items.return_value = [_job(mocker, 'j1')]
    mock_jenkins.get_job_builds_match.return_value = [
        _build(12, params={'OS': 'bullseye'}, building=True),
        _build(11, params={'OS': 'bullseye'}, user='anderson.nogueira'),
        _build(10, params={'OS': 'bullseye'}, user='manika-percona'),
    ]

    result = _call(mocker, pattern='bullseye', exclude_user_pattern='(?i)nogueira|anderson')

    assert result['hits'][0]['number'] == 10
    assert result['hits'][0]['cause'] == 'user:manika-percona'
    assert result['builds_excluded'] == 1
    assert result['builds_scanned'] == 1


def test_cause_match(mock_jenkins, mocker):
    mock_jenkins.query_items.return_value = [_job(mocker, 'j1')]
    mock_jenkins.get_job_builds_match.return_value = [_build(5, user='manika')]

    assert _call(mocker, pattern='manika')['hits'] == []
    result = _call(mocker, pattern='manika', match_in=['causes'])

    assert result['hits'][0]['match'] == 'cause Started by user manika'


def test_max_builds_is_capped_and_reported(mock_jenkins, mocker):
    mock_jenkins.query_items.return_value = [_job(mocker, 'j1')]
    mock_jenkins.get_job_builds_match.return_value = [_build(n, params={}) for n in range(2, 0, -1)]

    result = _call(mocker, pattern='bullseye', max_builds=2)

    mock_jenkins.get_job_builds_match.assert_called_once_with(fullname='j1', count=2)
    assert result['jobs_at_build_cap'] == 1

    result = _call(mocker, pattern='bullseye', max_builds=5000)

    assert mock_jenkins.get_job_builds_match.call_args.kwargs['count'] == 500
    assert 'max_builds adjusted from 5000 to 500' in result['notes']


def test_paging_cursor_resumes_after_the_last_scanned_job(mock_jenkins, mocker):
    mock_jenkins.query_items.return_value = [_job(mocker, n) for n in ('c', 'a', 'b')]
    mock_jenkins.get_job_builds_match.side_effect = lambda fullname, count: [
        _build(1, params={'OS': f'bullseye-{fullname}'})
    ]

    first = _call(mocker, pattern='bullseye', max_jobs=2)
    second = _call(mocker, pattern='bullseye', max_jobs=2, cursor=first['next_cursor'])

    assert [h['fullname'] for h in first['hits']] == ['a', 'b']
    assert first['next_cursor'] == 'b'
    assert [h['fullname'] for h in second['hits']] == ['c']
    assert second['next_cursor'] is None


def test_page_size_budget_stops_before_overflow(mock_jenkins, mocker):
    mocker.patch.object(build_find, '_PAGE_CHARS', 400)
    mock_jenkins.query_items.return_value = [_job(mocker, f'job-{i}') for i in range(5)]
    mock_jenkins.get_job_builds_match.return_value = [_build(1, params={'OS': 'bullseye'})]

    result = _call(mocker, pattern='bullseye')

    assert 0 < len(result['hits']) < 5
    assert result['next_cursor'] == result['hits'][-1]['fullname']


def test_exclude_folders_and_fetch_errors(mock_jenkins, mocker):
    mock_jenkins.query_items.return_value = [_job(mocker, n) for n in ('previews/x', 'previewsfoo', 'ok')]
    mock_jenkins.get_job_builds_match.side_effect = lambda fullname, count: (
        (_ for _ in ()).throw(RequestsConnectionError()) if fullname == 'ok' else []
    )

    result = _call(mocker, pattern='bullseye', exclude_folders=['previews/'])

    assert result['jobs_selected'] == 2
    assert result['errors'] == [{'fullname': 'ok', 'error': 'builds: ConnectionError'}]


def test_time_budget_moves_past_the_slow_job(mock_jenkins, mocker):
    mock_jenkins.query_items.return_value = [_job(mocker, n) for n in ('a', 'b')]
    mocker.patch.object(build_find, '_bounded', side_effect=TimeoutError)

    result = _call(mocker, pattern='bullseye')

    assert result['timed_out'] is True
    assert result['errors'] == [{'fullname': 'a', 'error': 'time budget spent inside this job'}]
    assert result['next_cursor'] == 'a'


def test_bad_arguments_fail_before_any_request(mock_jenkins, mocker):
    with pytest.raises(ValueError, match='match_in'):
        _call(mocker, pattern='x', match_in=['console'])
    with pytest.raises(ValueError, match='pattern'):
        _call(mocker, pattern='(?<=x)')
    with pytest.raises(ValueError, match='exclude_user_pattern'):
        _call(mocker, pattern='x', exclude_user_pattern='(')
    mock_jenkins.query_items.assert_not_called()
