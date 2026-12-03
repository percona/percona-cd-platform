import json

import pytest
from requests import HTTPError

from mcp_jenkins.jenkins import Jenkins
from mcp_jenkins.jenkins.model.build import Artifact, Build, BuildReplay, ChangeSetItem
from mcp_jenkins.jenkins.model.item import (
    Folder,
    FreeStyleProject,
    Job,
    MultiBranchProject,
)
from mcp_jenkins.jenkins.model.node import (
    Node,
    NodeExecutor,
    NodeExecutorCurrentExecutable,
)
from mcp_jenkins.jenkins.model.queue import Queue, QueueItem, QueueItemTask


@pytest.fixture(autouse=True)
def mock_session(mocker):
    mock_session = mocker.Mock()
    mocker.patch(
        'mcp_jenkins.jenkins.rest_client.requests.Session',
        autospec=True,
        return_value=mock_session,
    )
    yield mock_session


@pytest.fixture
def jenkins(mocker):
    jenkins = Jenkins(url='https://example.com/', username='username', password='password')
    mocker.patch.object(
        Jenkins,
        'crumb_header',
        new_callable=mocker.PropertyMock,
        return_value={'Jenkins-Crumb': 'crumb-value'},
    )
    return jenkins


def test_endpoint_url(jenkins):
    assert jenkins.endpoint_url('/api/json') == jenkins.endpoint_url('api/json') == 'https://example.com/api/json'


class TestRequest:
    def test_request_with_crumb(self, jenkins, mock_session):
        jenkins.request('GET', 'api/json', crumb=True)

        mock_session.request.assert_called_once_with(
            method='GET',
            url='https://example.com/api/json',
            headers={
                'Jenkins-Crumb': 'crumb-value',
            },
            params=None,
            data=None,
            timeout=75,
        )

    def test_request_without_crumb(self, jenkins, mock_session):
        jenkins.request('GET', 'api/json', crumb=False, headers={'Custom-Header': 'value'})

        mock_session.request.assert_called_once_with(
            method='GET',
            url='https://example.com/api/json',
            headers={
                'Custom-Header': 'value',
            },
            params=None,
            data=None,
            timeout=75,
        )


class TestCrumbHeader:
    def test_crumb_header(self, mocker):
        jenkins = Jenkins(url='https://example.com/', username='username', password='password')
        mocker.patch.object(
            jenkins,
            'request',
            return_value=mocker.Mock(
                json=lambda: {
                    'crumbRequestField': 'Jenkins-Crumb',
                    'crumb': 'crumb-value',
                }
            ),
        )
        assert jenkins.crumb_header == {'Jenkins-Crumb': 'crumb-value'}

    def test_crumb_header_404(self, mocker):
        jenkins = Jenkins(url='https://example.com/', username='username', password='password')
        mocker.patch.object(
            jenkins,
            'request',
            side_effect=HTTPError(response=mocker.Mock(status_code=404)),
        )

        assert jenkins.crumb_header == {}

    def test_crumb_header_other_http_error(self, mocker):
        jenkins = Jenkins(url='https://example.com/', username='username', password='password')
        mocker.patch.object(
            jenkins,
            'request',
            side_effect=HTTPError(response=mocker.Mock(status_code=500)),
        )

        with pytest.raises(HTTPError):
            _ = jenkins.crumb_header


class TestCrumbRetry:
    def test_retry_on_403_refreshes_crumb(self, mock_session, mocker):
        j = Jenkins(url='https://example.com/', username='username', password='password')
        # Simulate stale crumb cached from earlier
        j._crumb_header = {'Jenkins-Crumb': 'stale-crumb'}

        forbidden_resp = mocker.Mock(status_code=403)
        forbidden_resp.raise_for_status.side_effect = HTTPError(response=forbidden_resp)

        success_resp = mocker.Mock(status_code=201)
        success_resp.raise_for_status.return_value = None

        crumb_resp = mocker.Mock(
            status_code=200,
            json=lambda: {'crumbRequestField': 'Jenkins-Crumb', 'crumb': 'fresh-crumb'},
        )
        crumb_resp.raise_for_status.return_value = None

        # First POST → 403, crumb refresh GET → new crumb, retry POST → 201
        mock_session.request.side_effect = [forbidden_resp, crumb_resp, success_resp]

        result = j.request('POST', 'job/test/build')

        assert result.status_code == 201
        assert j._crumb_header == {'Jenkins-Crumb': 'fresh-crumb'}
        assert mock_session.request.call_count == 3

    def test_no_retry_when_crumb_was_empty(self, mock_session, mocker):
        j = Jenkins(url='https://example.com/', username='username', password='password')
        # Empty crumb (CSRF disabled) — should NOT retry on 403
        j._crumb_header = {}

        forbidden_resp = mocker.Mock(status_code=403)
        forbidden_resp.raise_for_status.side_effect = HTTPError(response=forbidden_resp)
        mock_session.request.return_value = forbidden_resp

        with pytest.raises(HTTPError):
            j.request('POST', 'job/test/build')

        assert mock_session.request.call_count == 1

    def test_no_retry_on_non_403_errors(self, mock_session, mocker):
        """Server errors (500, 401, etc.) must not trigger the crumb retry path."""
        j = Jenkins(url='https://example.com/', username='username', password='password')
        j._crumb_header = {'Jenkins-Crumb': 'some-crumb'}

        for status in (401, 500, 502):
            mock_session.reset_mock()
            error_resp = mocker.Mock(status_code=status)
            error_resp.raise_for_status.side_effect = HTTPError(response=error_resp)
            mock_session.request.return_value = error_resp

            with pytest.raises(HTTPError):
                j.request('POST', 'job/test/build')

            # Only 1 call — no retry
            assert mock_session.request.call_count == 1

    def test_no_retry_when_crumb_is_false(self, mock_session, mocker):
        """Requests with crumb=False must never trigger the retry path, even on 403."""
        j = Jenkins(url='https://example.com/', username='username', password='password')
        j._crumb_header = {'Jenkins-Crumb': 'some-crumb'}

        forbidden_resp = mocker.Mock(status_code=403)
        forbidden_resp.raise_for_status.side_effect = HTTPError(response=forbidden_resp)
        mock_session.request.return_value = forbidden_resp

        with pytest.raises(HTTPError):
            j.request('GET', 'crumbIssuer/api/json', crumb=False)

        assert mock_session.request.call_count == 1

    def test_retry_also_fails_raises_original_error(self, mock_session, mocker):
        """When the retry request also returns 403, the error must propagate."""
        j = Jenkins(url='https://example.com/', username='username', password='password')
        j._crumb_header = {'Jenkins-Crumb': 'stale-crumb'}

        forbidden_resp = mocker.Mock(status_code=403)
        forbidden_resp.raise_for_status.side_effect = HTTPError(response=forbidden_resp)

        crumb_resp = mocker.Mock(
            status_code=200,
            json=lambda: {'crumbRequestField': 'Jenkins-Crumb', 'crumb': 'fresh-crumb'},
        )
        crumb_resp.raise_for_status.return_value = None

        still_forbidden_resp = mocker.Mock(status_code=403)
        still_forbidden_resp.raise_for_status.side_effect = HTTPError(response=still_forbidden_resp)

        # First POST → 403, crumb refresh → ok, retry POST → still 403
        mock_session.request.side_effect = [forbidden_resp, crumb_resp, still_forbidden_resp]

        with pytest.raises(HTTPError) as exc_info:
            j.request('POST', 'job/test/build')

        assert exc_info.value.response.status_code == 403
        assert mock_session.request.call_count == 3


def test_parse_fullname(jenkins):
    assert jenkins._parse_fullname('job-name') == ('', 'job-name')
    assert jenkins._parse_fullname('folder/job-name') == ('job/folder/', 'job-name')
    assert jenkins._parse_fullname('folder/subfolder/job-name') == (
        'job/folder/job/subfolder/',
        'job-name',
    )


_UNSAFE_ENDPOINTS = [
    '../config.xml',
    'job/a/../../config.xml',
    'job/./x',
    'job/..',
    '..',
    'job/a\\b',
    'job/a#b',
    'job/%2e%2e/x',
    'job/%2E%2E/x',
    'job/a%2fb',
    'job/a%2Fb',
    'job/a%5cb',
    'job/a%5Cb',
    '../x?tree=y',
]


class TestEndpointUrlSafety:
    @pytest.mark.parametrize('endpoint', _UNSAFE_ENDPOINTS)
    def test_rejects_unsafe_endpoint(self, jenkins, endpoint):
        with pytest.raises(ValueError, match='unsafe path in Jenkins endpoint'):
            jenkins.endpoint_url(endpoint)

    @pytest.mark.parametrize('endpoint', _UNSAFE_ENDPOINTS)
    def test_request_sends_nothing_for_unsafe_endpoint(self, jenkins, mock_session, endpoint):
        with pytest.raises(ValueError):
            jenkins.request('GET', endpoint)
        mock_session.request.assert_not_called()

    def test_query_part_is_not_checked(self, jenkins):
        url = jenkins.endpoint_url('job/a/api/json?tree=builds[number]{0,5}&x=..%2f')
        assert url == 'https://example.com/job/a/api/json?tree=builds[number]{0,5}&x=..%2f'

    def test_keeps_encoded_space_and_inner_dots(self, jenkins):
        assert jenkins.endpoint_url('view/nightly%20linux/api/json') == (
            'https://example.com/view/nightly%20linux/api/json'
        )
        assert jenkins.endpoint_url('job/percona-server-8.0_ASAN/1/artifact/a/b.c/big.bin').endswith('big.bin')

    def test_accepts_every_endpoint_constant(self, jenkins):
        from mcp_jenkins.jenkins import rest_endpoint

        samples = {
            'folder': 'job/percona/job/sub dir/',
            'name': 'percona-server-8.0_ASAN',
            'depth': 1,
            'query': 'jobs[name,url]',
            'build_type': 'buildWithParameters',
            'id': 42,
            'view_path': 'view/All/view/nightly%20linux',
            'number': 7,
            'relative_path': 'out/sub/big.bin',
            'count': 5,
            'tree': 'shortName,version',
        }
        constants = [v for v in vars(rest_endpoint).values() if isinstance(v, rest_endpoint.RestEndpoint)]
        assert len(constants) > 20
        for endpoint in constants:
            rendered = endpoint(**{field: samples[field] for field in endpoint._fields})
            assert jenkins.endpoint_url(rendered).startswith('https://example.com/')
        assert jenkins.endpoint_url(rest_endpoint.ITEMS(folder='', query='jobs[name]')).startswith(
            'https://example.com/'
        )


_UNSAFE_FULLNAMES = ['', '..', '.', 'a/..', '../a', 'a/./b', 'a//b', 'a/', 'a?b', 'a#b', 'a\\b', 'folder/x?y']


class TestParseFullnameSafety:
    @pytest.mark.parametrize('fullname', _UNSAFE_FULLNAMES)
    def test_rejects_unsafe_fullname(self, jenkins, fullname):
        with pytest.raises(ValueError):
            jenkins._parse_fullname(fullname)

    @pytest.mark.parametrize(
        ('fullname', 'expected'),
        [
            ('folder/sub/job', ('job/folder/job/sub/', 'job')),
            ('percona-server-8.0_ASAN', ('', 'percona-server-8.0_ASAN')),
            ('pvs-pr-tests/dev%2FCLOUD-873', ('job/pvs-pr-tests/', 'dev%252FCLOUD-873')),
            ('my folder/job (old)', ('job/my%20folder/', 'job%20%28old%29')),
            ('pipelines/tâche', ('job/pipelines/', 't%C3%A2che')),
            ('a..b', ('', 'a..b')),
            ('folder/%2e%2e', ('job/folder/', '%252e%252e')),
        ],
    )
    def test_encodes_valid_fullname(self, jenkins, fullname, expected):
        assert jenkins._parse_fullname(fullname) == expected

    @pytest.mark.parametrize('fullname', ['%2e%2e', 'folder/%2e%2e/job', 'a%2fb/%5c'])
    def test_encoded_percent_part_passes_endpoint_url(self, jenkins, fullname):
        from mcp_jenkins.jenkins import rest_endpoint

        folder, name = jenkins._parse_fullname(fullname)
        url = jenkins.endpoint_url(rest_endpoint.ITEM_CONFIG(folder=folder, name=name))
        assert url.endswith('/config.xml')
        assert '%25' in url

    def test_branch_job_url_is_encoded_once(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'name': 'dev/CLOUD-873',
                'url': 'https://example.com/job/pvs-pr-tests/job/dev%252FCLOUD-873/',
                '_class': 'org.jenkinsci.plugins.workflow.job.WorkflowJob',
                'fullName': 'pvs-pr-tests/dev%2FCLOUD-873',
                'color': 'blue',
            }
        )

        jenkins.get_item(fullname='pvs-pr-tests/dev%2FCLOUD-873')

        url = mock_session.request.call_args.kwargs['url']
        assert url == 'https://example.com/job/pvs-pr-tests/job/dev%252FCLOUD-873/api/json?depth=0'
        assert '/job/pvs-pr-tests/job/dev%252FCLOUD-873/' in url
        assert '%25252F' not in url

    def test_create_item_sends_the_unencoded_leaf_name(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(status_code=200)

        jenkins.create_item(fullname='my folder/job (old)', config_xml='<project/>')

        kwargs = mock_session.request.call_args.kwargs
        assert kwargs['url'] == 'https://example.com/job/my%20folder/createItem'
        assert kwargs['params'] == {'name': 'job (old)'}


_UNSAFE_NODE_NAMES = ['', '.', '..', 'a/b', '../config.xml', 'a?b', 'a#b', 'a\\b', 'a%2fb', '%2e%2e']


class TestNodeNameSafety:
    @pytest.mark.parametrize('name', _UNSAFE_NODE_NAMES)
    def test_node_methods_reject_unsafe_name(self, jenkins, mock_session, name):
        with pytest.raises(ValueError):
            jenkins.get_node(name=name)
        with pytest.raises(ValueError):
            jenkins.get_node_config(name=name)
        with pytest.raises(ValueError):
            jenkins.set_node_config(name=name, config_xml='<slave/>')
        mock_session.request.assert_not_called()
        mock_session.get.assert_not_called()

    @pytest.mark.parametrize('name', ['(built-in)', 'agent-1.example', 'docker x64'])
    def test_node_methods_keep_valid_name(self, jenkins, mock_session, mocker, name):
        mock_session.request.return_value = mocker.Mock(text='<slave/>')
        assert jenkins.get_node_config(name=name) == '<slave/>'
        jenkins.set_node_config(name=name, config_xml='<slave/>')
        assert mock_session.request.call_count == 2
        assert mock_session.request.call_args.kwargs['url'] == f'https://example.com/computer/{name}/config.xml'


class TestView:
    def test_build_view_path(self, jenkins):
        assert jenkins._build_view_path('All') == 'view/All'
        assert jenkins._build_view_path('frontend/nightly') == 'view/frontend/view/nightly'
        assert jenkins._build_view_path('frontend/nightly/nightly linux') == (
            'view/frontend/view/nightly/view/nightly%20linux'
        )

    def test_get_views(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'views': [
                    {'name': 'All', 'url': 'https://example.com/view/All/'},
                    {'name': 'frontend', 'url': 'https://example.com/view/frontend/'},
                ]
            }
        )

        assert jenkins.get_views() == [
            {'name': 'All', 'url': 'https://example.com/view/All/'},
            {'name': 'frontend', 'url': 'https://example.com/view/frontend/'},
        ]

        mock_session.request.assert_called_once_with(
            method='GET',
            url='https://example.com/api/json?tree=views[name,url]',
            headers={'Jenkins-Crumb': 'crumb-value'},
            params=None,
            data=None,
            timeout=75,
        )

    def test_get_view(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'name': 'frontend',
                'jobs': [
                    {
                        'name': 'build-ui',
                        'url': 'https://example.com/job/build-ui/',
                        'color': 'blue',
                    }
                ],
            }
        )

        result = jenkins.get_view(view_path='frontend')

        assert result == {
            'name': 'frontend',
            'jobs': [
                {
                    'name': 'build-ui',
                    'url': 'https://example.com/job/build-ui/',
                    'color': 'blue',
                }
            ],
        }

        mock_session.request.assert_called_once_with(
            method='GET',
            url='https://example.com/view/frontend/api/json?depth=0',
            headers={'Jenkins-Crumb': 'crumb-value'},
            params=None,
            data=None,
            timeout=75,
        )

    def test_get_view_nested(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'name': 'nightly linux',
                'jobs': [
                    {
                        'name': 'integration-tests',
                        'url': 'https://example.com/job/integration-tests/',
                        'color': 'blue',
                    }
                ],
            }
        )

        result = jenkins.get_view(view_path='frontend/nightly/nightly linux')

        assert result['name'] == 'nightly linux'
        assert len(result['jobs']) == 1

        mock_session.request.assert_called_once_with(
            method='GET',
            url='https://example.com/view/frontend/view/nightly/view/nightly%20linux/api/json?depth=0',
            headers={'Jenkins-Crumb': 'crumb-value'},
            params=None,
            data=None,
            timeout=75,
        )


class TestQueue:
    def test_get_queue(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'items': [
                    {
                        'id': 1,
                        'inQueueSince': 1767975558000,
                        'url': 'https://example.com/queue/item/1/',
                        'why': 'Waiting for next available executor',
                        'task': {
                            'fullDisplayName': 'Example Job',
                            'name': 'example-job',
                            'url': 'https://example.com/job/example-job/',
                        },
                    }
                ],
                'discoverableItems': [],
            }
        )

        assert jenkins.get_queue() == Queue(
            items=[
                QueueItem(
                    id=1,
                    inQueueSince=1767975558000,
                    url='https://example.com/queue/item/1/',
                    why='Waiting for next available executor',
                    task=QueueItemTask(
                        fullDisplayName='Example Job',
                        name='example-job',
                        url='https://example.com/job/example-job/',
                    ),
                )
            ],
            discoverableItems=[],
        )

    def test_get_queue_item(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'id': 1,
                'inQueueSince': 1767975558000,
                'url': 'https://example.com/queue/item/1/',
                'why': 'Waiting for next available executor',
                'task': {
                    'fullDisplayName': 'Example Job',
                    'name': 'example-job',
                    'url': 'https://example.com/job/example-job/',
                },
            }
        )

        assert jenkins.get_queue_item(id=1) == QueueItem(
            id=1,
            inQueueSince=1767975558000,
            url='https://example.com/queue/item/1/',
            why='Waiting for next available executor',
            task=QueueItemTask(
                fullDisplayName='Example Job',
                name='example-job',
                url='https://example.com/job/example-job/',
            ),
        )

    def test_cancel_queue_item(self, jenkins, mock_session):
        assert jenkins.cancel_queue_item(id=42) is None
        mock_session.request.assert_called_once_with(
            method='POST',
            url='https://example.com/queue/cancelItem?id=42',
            headers={'Jenkins-Crumb': 'crumb-value'},
            params=None,
            data=None,
            timeout=75,
        )


class TestNode:
    def test_get_node(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'displayName': 'node-1',
                'offline': False,
                'executors': [
                    {
                        'currentExecutable': {
                            'url': 'https://example.com/job/example-job/1/',
                            'timestamp': 1767975558000,
                            'number': 1,
                            'fullDisplayName': 'Example Job #1',
                        }
                    }
                ],
            }
        )

        assert jenkins.get_node(name='node-1') == Node(
            displayName='node-1',
            offline=False,
            executors=[
                NodeExecutor(
                    currentExecutable=NodeExecutorCurrentExecutable(
                        url='https://example.com/job/example-job/1/',
                        timestamp=1767975558000,
                        number=1,
                        fullDisplayName='Example Job #1',
                    )
                )
            ],
        )

        mock_session.request.assert_called_once_with(
            method='GET',
            url='https://example.com/computer/node-1/api/json?depth=0',
            headers={'Jenkins-Crumb': 'crumb-value'},
            params=None,
            data=None,
            timeout=75,
        )

    def test_get_node_master(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'displayName': 'Built-In Node',
                'offline': False,
                'executors': [
                    {
                        'currentExecutable': {
                            'url': 'https://example.com/job/example-job/1/',
                            'timestamp': 1767975558000,
                            'number': 1,
                            'fullDisplayName': 'Example Job #1',
                        }
                    }
                ],
            }
        )

        assert jenkins.get_node(name='Built-In Node') == Node(
            displayName='Built-In Node',
            offline=False,
            executors=[
                NodeExecutor(
                    currentExecutable=NodeExecutorCurrentExecutable(
                        url='https://example.com/job/example-job/1/',
                        timestamp=1767975558000,
                        number=1,
                        fullDisplayName='Example Job #1',
                    )
                )
            ],
        )

        mock_session.request.assert_called_once_with(
            method='GET',
            url='https://example.com/computer/(master)/api/json?depth=0',
            headers={'Jenkins-Crumb': 'crumb-value'},
            params=None,
            data=None,
            timeout=75,
        )

    def test_get_nodes(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'computer': [
                    {
                        'displayName': 'node-1',
                        'offline': False,
                        'executors': [],
                    },
                    {
                        'displayName': 'Built-In Node',
                        'offline': True,
                        'executors': [],
                    },
                ]
            }
        )

        assert jenkins.get_nodes() == [
            Node(displayName='node-1', offline=False, executors=[]),
            Node(displayName='Built-In Node', offline=True, executors=[]),
        ]

    def test_get_node_config(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(text='<node>config</node>')

        assert jenkins.get_node_config(name='node-1') == '<node>config</node>'

    def test_set_node_config(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(status_code=200)

        assert jenkins.set_node_config(name='node-1', config_xml='<node>new config</node>') is None

        mock_session.request.assert_called_once_with(
            method='POST',
            url='https://example.com/computer/node-1/config.xml',
            headers={
                'Jenkins-Crumb': 'crumb-value',
                'Content-Type': 'text/xml; charset=utf-8',
            },
            params=None,
            data='<node>new config</node>',
            timeout=75,
        )


class TestBuild:
    def test_get_build(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'number': 2,
                'url': 'https://example.com/job/example-job/2/',
                'timestamp': 1767975558000,
                'duration': 120000,
                'estimatedDuration': 130000,
                'building': False,
                'result': 'SUCCESS',
                'nextBuild': None,
                'previousBuild': {
                    'number': 1,
                    'url': 'https://example.com/job/example-job/1/',
                },
            }
        )

        assert jenkins.get_build(fullname='example-job', number=1) == Build(
            number=2,
            url='https://example.com/job/example-job/2/',
            timestamp=1767975558000,
            duration=120000,
            estimatedDuration=130000,
            building=False,
            result='SUCCESS',
            nextBuild=None,
            previousBuild=Build(
                number=1,
                url='https://example.com/job/example-job/1/',
            ),
        )

    def _mock_console_lines(self, mock_session, mocker, lines: list[str]):
        mock_response = mocker.Mock()
        body = ''.join(f'{line}\n' for line in lines).encode()
        mock_response.iter_content.return_value = iter([body[:7], body[7:]])
        mock_session.get.return_value = mock_response
        return mock_response

    def test_get_build_console_output(self, jenkins, mock_session, mocker):
        self._mock_console_lines(mock_session, mocker, ['line1', 'line2', 'line3'])

        assert jenkins.get_build_console_output(fullname='example-job', number=1) == 'line1\nline2\nline3'

        mock_session.get.assert_called_once_with(
            'https://example.com/job/example-job/1/consoleText',
            timeout=jenkins.timeout,
            stream=True,
        )

    def test_get_build_console_output_with_pattern(self, jenkins, mock_session, mocker):
        self._mock_console_lines(
            mock_session,
            mocker,
            ['ERROR: something failed', 'INFO: all good', 'ERROR: again'],
        )

        result = jenkins.get_build_console_output(fullname='example-job', number=1, pattern='ERROR')
        assert result == 'ERROR: something failed\nERROR: again'

    def test_get_build_console_output_with_offset(self, jenkins, mock_session, mocker):
        self._mock_console_lines(mock_session, mocker, ['line1', 'line2', 'line3', 'line4'])

        result = jenkins.get_build_console_output(fullname='example-job', number=1, offset=2)
        assert result == 'line3\nline4'

    def test_get_build_console_output_with_limit(self, jenkins, mock_session, mocker):
        self._mock_console_lines(mock_session, mocker, ['line1', 'line2', 'line3', 'line4'])

        result = jenkins.get_build_console_output(fullname='example-job', number=1, limit=2)
        assert result == 'line1\nline2'

    def test_get_build_console_output_with_offset_and_limit(self, jenkins, mock_session, mocker):
        self._mock_console_lines(mock_session, mocker, ['line1', 'line2', 'line3', 'line4', 'line5'])

        result = jenkins.get_build_console_output(fullname='example-job', number=1, offset=1, limit=2)
        assert result == 'line2\nline3'

    def test_get_build_console_output_pattern_with_offset_and_limit(self, jenkins, mock_session, mocker):
        self._mock_console_lines(
            mock_session,
            mocker,
            ['ERROR: a', 'INFO: b', 'ERROR: c', 'ERROR: d', 'ERROR: e'],
        )

        # pattern filters to: ERROR:a, ERROR:c, ERROR:d, ERROR:e → offset=1 → c,d,e → limit=2 → c,d
        result = jenkins.get_build_console_output(fullname='example-job', number=1, pattern='ERROR', offset=1, limit=2)
        assert result == 'ERROR: c\nERROR: d'

    def test_get_build_console_output_stops_early_on_limit(self, jenkins, mock_session, mocker):
        """Verify response.close() is called when limit is reached mid-stream."""
        mock_response = self._mock_console_lines(mock_session, mocker, ['a', 'b', 'c', 'd', 'e'])

        jenkins.get_build_console_output(fullname='example-job', number=1, limit=2)
        mock_response.close.assert_called_once()

    def test_stream_build_console_output(self, jenkins, mock_session, mocker):
        raw = mocker.Mock()
        mock_response = mocker.Mock(raw=raw)
        mock_session.get.return_value = mock_response

        with jenkins.stream_build_console_output(fullname='example-job', number=1) as resp:
            assert resp is mock_response

        mock_session.get.assert_called_once_with(
            'https://example.com/job/example-job/1/consoleText',
            timeout=jenkins.timeout,
            stream=True,
        )
        assert raw.decode_content is True
        mock_response.raise_for_status.assert_called_once()
        mock_response.close.assert_called_once()

    def test_stream_build_artifact(self, jenkins, mock_session, mocker):
        raw = mocker.Mock()
        mock_response = mocker.Mock(raw=raw)
        mock_session.get.return_value = mock_response

        with jenkins.stream_build_artifact(fullname='example-job', number=1, relative_path='dist/app.tar.gz') as resp:
            assert resp is mock_response

        mock_session.get.assert_called_once_with(
            'https://example.com/job/example-job/1/artifact/dist/app.tar.gz',
            timeout=jenkins.timeout,
            stream=True,
        )
        assert raw.decode_content is True
        mock_response.close.assert_called_once()

    def test_stop_build(self, jenkins, mock_session):
        assert jenkins.stop_build(fullname='example-job', number=42) is None

        mock_session.request.assert_called_once_with(
            method='POST',
            url='https://example.com/job/example-job/42/stop',
            headers={'Jenkins-Crumb': 'crumb-value'},
            params=None,
            data=None,
            timeout=75,
        )

    def test_get_build_replay(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            text=(
                '<textarea name="_.mainScript" checkMethod="post">main script code here</textarea>'
                '<textarea name="_.additionalScripts" checkMethod="post">additional script code here</textarea>'
                '<body>Foo</body>'
            )
        )

        assert jenkins.get_build_replay(fullname='example-job', number=1) == BuildReplay(
            scripts=['main script code here', 'additional script code here']
        )

    def test_get_build_parameters(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'actions': [
                    {
                        '_class': 'hudson.model.ParametersAction',
                        'parameters': [
                            {'name': 'BRANCH', 'value': 'main'},
                            {'name': 'DEBUG', 'value': True},
                        ],
                    },
                ]
            }
        )

        assert jenkins.get_build_parameters(fullname='example-job', number=1) == {
            'BRANCH': 'main',
            'DEBUG': True,
        }

        mock_session.request.assert_called_once_with(
            method='GET',
            url='https://example.com/job/example-job/1/api/json?tree=actions[parameters[name,value]]',
            headers={'Jenkins-Crumb': 'crumb-value'},
            params=None,
            data=None,
            timeout=75,
        )

    def test_get_build_parameters_no_params(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(json=lambda: {'actions': []})

        assert jenkins.get_build_parameters(fullname='example-job', number=1) == {}

    def test_get_build_test_report(self, jenkins, mock_session, mocker):
        report = {
            'suites': [
                {
                    'name': 'Example Suite',
                    'cases': [
                        {'name': 'test_case_1', 'className': 'ExampleTest', 'status': 'PASSED'},
                        {
                            'name': 'test_case_2',
                            'className': 'ExampleTest',
                            'status': 'FAILED',
                            'errorDetails': 'AssertionError: expected X but got Y',
                        },
                    ],
                }
            ]
        }
        body = json.dumps(report).encode()
        mock_session.get.return_value = mocker.Mock(headers={'Content-Length': str(len(body))})
        mock_session.get.return_value.iter_content.return_value = iter([body[:10], body[10:]])

        assert jenkins.get_build_test_report(fullname='example-job', number=1) == report
        mock_session.get.return_value.close.assert_called_once()

    def test_get_running_builds(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'computer': [
                    {
                        'displayName': 'node-1',
                        'offline': False,
                        'executors': [
                            {
                                'currentExecutable': {
                                    'number': 3,
                                    'url': 'https://example.com/job/example-job/3/',
                                    'timestamp': 1767975558000,
                                    'fullDisplayName': 'Example Job #3',
                                }
                            }
                        ],
                    }
                ]
            }
        )

        assert jenkins.get_running_builds() == [
            Build(
                url='https://example.com/job/example-job/3/',
                number=3,
                timestamp=1767975558000,
                building=True,
            )
        ]

    def test_get_running_builds_dedupes_across_executors(self, jenkins, mock_session, mocker):
        # The same parallel build occupies several executors; it must be returned once.
        executable = {
            'number': 3,
            'url': 'https://example.com/job/example-job/3/',
            'timestamp': 1767975558000,
            'fullDisplayName': 'Example Job #3',
        }
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'computer': [
                    {
                        'displayName': 'node-1',
                        'offline': False,
                        'executors': [{'currentExecutable': executable}, {'currentExecutable': executable}],
                    },
                    {
                        'displayName': 'node-2',
                        'offline': False,
                        'executors': [{'currentExecutable': executable}],
                    },
                ]
            }
        )

        builds = jenkins.get_running_builds()
        assert len(builds) == 1
        assert builds[0].url == 'https://example.com/job/example-job/3/'
        assert builds[0].building is True

    def test_get_build_artifacts(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'artifacts': [
                    {
                        'fileName': 'index.html',
                        'relativePath': 'playwright-report/index.html',
                        'displayPath': 'playwright-report/index.html',
                    },
                    {
                        'fileName': 'trace.zip',
                        'relativePath': 'trace.zip',
                        'displayPath': 'trace.zip',
                    },
                ]
            }
        )

        assert jenkins.get_build_artifacts(fullname='example-job', number=1) == [
            Artifact(
                fileName='index.html',
                relativePath='playwright-report/index.html',
                displayPath='playwright-report/index.html',
            ),
            Artifact(fileName='trace.zip', relativePath='trace.zip', displayPath='trace.zip'),
        ]

        mock_session.request.assert_called_once_with(
            method='GET',
            url='https://example.com/job/example-job/1/api/json?tree=artifacts[fileName,relativePath,displayPath]',
            headers={'Jenkins-Crumb': 'crumb-value'},
            params=None,
            data=None,
            timeout=75,
        )

    def test_get_build_artifacts_empty(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(json=lambda: {'artifacts': []})

        assert jenkins.get_build_artifacts(fullname='example-job', number=1) == []

    def test_get_build_artifact(self, jenkins, mock_session, mocker):
        mock_session.get.return_value = mocker.Mock(headers={})
        mock_session.get.return_value.iter_content.return_value = iter([b'<html>', b'report</html>'])

        result = jenkins.get_build_artifact(
            fullname='example-job', number=1, relative_path='playwright-report/index.html'
        )
        assert result == b'<html>report</html>'

        mock_session.get.assert_called_once_with(
            'https://example.com/job/example-job/1/artifact/playwright-report/index.html',
            timeout=75,
            stream=True,
        )
        mock_session.get.return_value.close.assert_called_once()

    def test_get_build_artifact_binary(self, jenkins, mock_session, mocker):
        binary_content = bytes(range(256))
        mock_session.get.return_value = mocker.Mock(headers={})
        mock_session.get.return_value.iter_content.return_value = iter([binary_content])

        result = jenkins.get_build_artifact(fullname='example-job', number=1, relative_path='trace.zip')
        assert result == binary_content

    def test_get_build_artifact_url(self, jenkins):
        url = jenkins.get_build_artifact_url(
            fullname='example-job', number=1, relative_path='playwright-report/index.html'
        )
        assert url == 'https://example.com/job/example-job/1/artifact/playwright-report/index.html'

    def test_get_build_artifact_url_nested_job(self, jenkins):
        url = jenkins.get_build_artifact_url(fullname='folder/example-job', number=42, relative_path='trace.zip')
        assert url == 'https://example.com/job/folder/job/example-job/42/artifact/trace.zip'

    def test_get_build_history(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'builds': [
                    {'number': 3, 'url': 'u3', 'result': 'SUCCESS', 'timestamp': 3, 'duration': 10, 'building': False},
                    {'number': 2, 'url': 'u2', 'result': 'FAILURE', 'timestamp': 2, 'duration': 20, 'building': False},
                ]
            }
        )

        result = jenkins.get_build_history(fullname='example-job', count=5)
        assert [b.number for b in result] == [3, 2]
        url = mock_session.request.call_args.kwargs['url']
        assert url.startswith('https://example.com/job/example-job/api/json?tree=builds[')
        assert url.endswith(']{0,5}')

    def test_get_build_walk(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(json=lambda: {'builds': [{'number': 3, 'actions': []}]})

        assert jenkins.get_build_walk(fullname='folder/example-job', count=7) == [{'number': 3, 'actions': []}]
        url = mock_session.request.call_args.kwargs['url']
        assert url.startswith('https://example.com/job/folder/job/example-job/api/json?tree=builds[')
        assert 'queueId,actions[parameters[name,value],failCount,skipCount,totalCount,causes[shortDescription]]]' in url
        assert url.endswith(']{0,7}')

    def test_get_build_stages(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'name': '#5',
                'status': 'FAILED',
                'stages': [{'id': '10', 'name': 'Build', 'status': 'SUCCESS', 'durationMillis': 100}],
            }
        )

        result = jenkins.get_build_stages(fullname='example-job', number=5)
        assert result.status == 'FAILED'
        assert result.stages[0].name == 'Build'
        assert mock_session.request.call_args.kwargs['url'].endswith('/job/example-job/5/wfapi/describe')

    def test_get_build_stages_freestyle_404(self, jenkins, mock_session, mocker):
        response = mocker.Mock(status_code=404)
        response.raise_for_status.side_effect = HTTPError(response=mocker.Mock(status_code=404))
        mock_session.request.return_value = response

        assert jenkins.get_build_stages(fullname='example-job', number=5).stages == []

    def test_get_build_changeset_freestyle(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'changeSet': {
                    'items': [
                        {
                            'commitId': 'abc',
                            'author': {'fullName': 'Jane'},
                            'msg': 'fix',
                            'timestamp': 1,
                            'affectedPaths': ['src/a.py'],
                        }
                    ]
                }
            }
        )

        assert jenkins.get_build_changeset(fullname='example-job', number=1) == [
            ChangeSetItem(commitId='abc', author='Jane', msg='fix', timestamp=1, affectedPaths=['src/a.py'])
        ]

    def test_get_build_changeset_pipeline_merges_sets(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'changeSets': [
                    {
                        'items': [
                            {
                                'commitId': 'def',
                                'author': {'fullName': 'Sam'},
                                'msg': 'feat',
                                'timestamp': 2,
                                'affectedPaths': ['pom.xml'],
                            }
                        ]
                    }
                ]
            }
        )

        assert jenkins.get_build_changeset(fullname='example-job', number=1) == [
            ChangeSetItem(commitId='def', author='Sam', msg='feat', timestamp=2, affectedPaths=['pom.xml'])
        ]


class TestItem:
    def test_get_items(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'jobs': [
                    {
                        'name': 'example-job',
                        'url': 'https://example.com/job/example-job/',
                        '_class': 'hudson.model.WorkflowJob',
                        'color': 'blue',
                        'fullName': 'example-job',
                    },
                    {
                        'name': 'example-folder',
                        'url': 'https://example.com/job/example-folder/',
                        '_class': 'com.cloudbees.hudson.plugins.folder.Folder',
                        'fullName': 'example-folder',
                        'jobs': [
                            {
                                'name': 'nested-job',
                                'url': 'https://example.com/job/example-folder/job/nested-job/',
                                '_class': 'hudson.model.FreeStyleProject',
                                'color': 'red',
                                'fullname': 'example-folder',
                            },
                            {
                                'name': 'nested-multibranch',
                                'url': 'https://example.com/job/example-folder/job/nested-multibranch',
                                '_class': 'org.jenkinsci.plugins.workflow.multibranch.WorkflowMultiBranchProject',
                                'fullname': 'example-multibranch',
                                'jobs': [
                                    {
                                        'name': 'example-job',
                                        'url': 'https://example.com/job/example-folder/job/nested-multibranch/job/example-job/',
                                        '_class': 'hudson.model.WorkflowJob',
                                        'color': 'blue',
                                        'fullname': 'example-multibranch/job/example-job',
                                    }
                                ],
                            },
                        ],
                    },
                ]
            }
        )

        assert jenkins.get_items() == [
            Job(
                class_='hudson.model.WorkflowJob',
                name='example-job',
                url='https://example.com/job/example-job/',
                fullname='example-job',
                color='blue',
            ),
            Folder(
                class_='com.cloudbees.hudson.plugins.folder.Folder',
                name='example-folder',
                url='https://example.com/job/example-folder/',
                fullname='example-folder',
                jobs=[
                    FreeStyleProject(
                        class_='hudson.model.FreeStyleProject',
                        name='nested-job',
                        url='https://example.com/job/example-folder/job/nested-job/',
                        fullname='example-folder',
                        color='red',
                    ),
                    MultiBranchProject(
                        class_='org.jenkinsci.plugins.workflow.multibranch.WorkflowMultiBranchProject',
                        name='nested-multibranch',
                        url='https://example.com/job/example-folder/job/nested-multibranch',
                        fullname='example-multibranch',
                        jobs=[
                            Job(
                                class_='hudson.model.WorkflowJob',
                                name='example-job',
                                url='https://example.com/job/example-folder/job/nested-multibranch/job/example-job/',
                                fullname='example-multibranch/job/example-job',
                                color='blue',
                            )
                        ],
                    ),
                ],
            ),
            FreeStyleProject(
                class_='hudson.model.FreeStyleProject',
                name='nested-job',
                url='https://example.com/job/example-folder/job/nested-job/',
                fullname='example-folder',
                color='red',
            ),
            MultiBranchProject(
                class_='org.jenkinsci.plugins.workflow.multibranch.WorkflowMultiBranchProject',
                name='nested-multibranch',
                url='https://example.com/job/example-folder/job/nested-multibranch',
                fullname='example-multibranch',
                jobs=[
                    Job(
                        class_='hudson.model.WorkflowJob',
                        name='example-job',
                        url='https://example.com/job/example-folder/job/nested-multibranch/job/example-job/',
                        fullname='example-multibranch/job/example-job',
                        color='blue',
                    )
                ],
            ),
            Job(
                class_='hudson.model.WorkflowJob',
                name='example-job',
                url='https://example.com/job/example-folder/job/nested-multibranch/job/example-job/',
                fullname='example-multibranch/job/example-job',
                color='blue',
            ),
        ]

    def test_get_items_requests_and_populates_last_build(self, jenkins, mock_session, mocker):
        # Regression: search_build_logs relied on job.lastBuild, but the get_items tree never
        # requested it, so lastBuild was always None and the cross-job search matched nothing.
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'jobs': [
                    {
                        'name': 'asan-mtr',
                        'url': 'https://example.com/job/asan-mtr/',
                        '_class': 'hudson.model.WorkflowJob',
                        'color': 'yellow',
                        'fullName': 'asan-mtr',
                        'lastBuild': {'number': 10, 'url': 'https://example.com/job/asan-mtr/10/'},
                    }
                ]
            }
        )

        items = jenkins.get_items()

        assert items[0].lastBuild is not None
        assert items[0].lastBuild.number == 10
        assert 'lastBuild[number,url]' in mock_session.request.call_args.kwargs['url']

    def test_get_item(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'name': 'example-folder',
                'url': 'https://example.com/job/example-folder/',
                '_class': 'com.cloudbees.hudson.plugins.folder.Folder',
                'fullName': 'example-folder',
                'jobs': [
                    {
                        'name': 'nested-job',
                        'url': 'https://example.com/job/example-folder/job/nested-job/',
                        '_class': 'hudson.model.WorkflowJob',
                        'color': 'red',
                        'fullname': 'example-folder/example-job',
                    }
                ],
            }
        )

        assert jenkins.get_item(fullname='example-folder') == Folder(
            class_='com.cloudbees.hudson.plugins.folder.Folder',
            name='example-folder',
            url='https://example.com/job/example-folder/',
            fullname='example-folder',
            jobs=[
                Job(
                    class_='hudson.model.WorkflowJob',
                    name='nested-job',
                    url='https://example.com/job/example-folder/job/nested-job/',
                    fullname='example-folder/example-job',
                    color='red',
                )
            ],
        )

    def test_get_item_config(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(text='<project>config</project>')

        assert jenkins.get_item_config(fullname='example-job') == '<project>config</project>'

    def test_get_item_parameters(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            **{
                'json.return_value': {
                    'property': [
                        {
                            '_class': 'hudson.model.ParametersDefinitionProperty',
                            'parameterDefinitions': [
                                {
                                    'name': 'BRANCH',
                                    'type': 'StringParameterDefinition',
                                    'description': 'Branch to build',
                                    'defaultParameterValue': {'value': 'main'},
                                },
                                {
                                    'name': 'ENV',
                                    'type': 'ChoiceParameterDefinition',
                                    'description': '',
                                    'defaultParameterValue': {'value': 'dev'},
                                    'choices': ['dev', 'prod'],
                                },
                                {'name': 'TOKEN', 'type': 'StringParameterDefinition'},
                            ],
                        },
                        {'_class': 'some.other.Property'},
                    ],
                },
            }
        )

        assert jenkins.get_item_parameters(fullname='example-job') == [
            {
                'name': 'BRANCH',
                'type': 'StringParameterDefinition',
                'defaultValue': 'main',
                'description': 'Branch to build',
            },
            {
                'name': 'ENV',
                'type': 'ChoiceParameterDefinition',
                'defaultValue': 'dev',
                'description': '',
                'choices': ['dev', 'prod'],
            },
            {'name': 'TOKEN', 'type': 'StringParameterDefinition', 'defaultValue': '', 'description': ''},
        ]

    def test_set_item_config(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(status_code=200)

        assert jenkins.set_item_config(fullname='example-job', config_xml='<project>new config</project>') is None

        mock_session.request.assert_called_once_with(
            method='POST',
            url='https://example.com/job/example-job/config.xml',
            headers={
                'Jenkins-Crumb': 'crumb-value',
                'Content-Type': 'text/xml; charset=utf-8',
            },
            params=None,
            data='<project>new config</project>',
            timeout=75,
        )

    def test_query_items(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'jobs': [
                    {
                        'name': 'example-job',
                        'url': 'https://example.com/job/example-job/',
                        '_class': 'hudson.model.WorkflowJob',
                        'color': 'blue',
                        'fullName': 'example-job',
                    },
                    {
                        'name': 'another-job',
                        'url': 'https://example.com/job/another-job/',
                        '_class': 'hudson.model.FreeStyleProject',
                        'color': 'red',
                        'fullName': 'another-job',
                    },
                ]
            }
        )

        assert jenkins.query_items(
            class_pattern='.*WorkflowJob',
        ) == [
            Job(
                class_='hudson.model.WorkflowJob',
                name='example-job',
                url='https://example.com/job/example-job/',
                fullname='example-job',
                color='blue',
            )
        ]

        assert jenkins.query_items(
            color_pattern='red',
        ) == [
            FreeStyleProject(
                class_='hudson.model.FreeStyleProject',
                name='another-job',
                url='https://example.com/job/another-job/',
                fullname='another-job',
                color='red',
            )
        ]

        assert jenkins.query_items(fullname_pattern='example') == [
            Job(
                class_='hudson.model.WorkflowJob',
                name='example-job',
                url='https://example.com/job/example-job/',
                fullname='example-job',
                color='blue',
            )
        ]

    def test_query_items_label_pattern_and_tree(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'jobs': [
                    {
                        'name': 'fs-arm',
                        'url': 'https://example.com/job/fs-arm/',
                        '_class': 'hudson.model.FreeStyleProject',
                        'color': 'blue',
                        'fullName': 'fs-arm',
                        'assignedLabel': {'name': 'docker-aarch64'},
                    },
                    {
                        'name': 'pipe',
                        'url': 'https://example.com/job/pipe/',
                        '_class': 'hudson.model.WorkflowJob',
                        'color': 'blue',
                        'fullName': 'pipe',
                    },
                ]
            }
        )

        matched = jenkins.query_items(label_pattern='.*aarch64.*')
        # only the freestyle job exposes assignedLabel; the pipeline job has none -> excluded
        assert [m.fullname for m in matched] == ['fs-arm']
        assert matched[0].assigned_label_name() == 'docker-aarch64'
        # the get_items tree must actually request the label
        assert 'assignedLabel[name]' in mock_session.request.call_args.kwargs['url']

    def test_query_items_include_parameters(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'jobs': [
                    {
                        'name': 'pipe',
                        'url': 'https://example.com/job/pipe/',
                        '_class': 'org.jenkinsci.plugins.workflow.job.WorkflowJob',
                        'color': 'blue',
                        'property': [
                            {},
                            {
                                'parameterDefinitions': [
                                    {
                                        'name': 'BRANCH',
                                        'type': 'StringParameterDefinition',
                                        'description': 'Branch',
                                        'defaultParameterValue': {'value': 'main'},
                                    },
                                    {
                                        'name': 'ARCH',
                                        'type': 'ChoiceParameterDefinition',
                                        'defaultParameterValue': {'value': 'amd64'},
                                        'choices': ['amd64', 'arm64'],
                                    },
                                ]
                            },
                        ],
                    },
                    {
                        'name': 'bare',
                        'url': 'https://example.com/job/bare/',
                        '_class': 'org.jenkinsci.plugins.workflow.job.WorkflowJob',
                        'color': 'blue',
                        'property': [],
                    },
                ]
            }
        )

        matched = jenkins.query_items(include_parameters=True)

        # one request for every job's parameters, projected through the tree
        assert mock_session.request.call_count == 1
        assert 'parameterDefinitions[' in mock_session.request.call_args.kwargs['url']
        assert matched[0].parameters == [
            {'name': 'BRANCH', 'type': 'StringParameterDefinition', 'defaultValue': 'main', 'description': 'Branch'},
            {
                'name': 'ARCH',
                'type': 'ChoiceParameterDefinition',
                'defaultValue': 'amd64',
                'description': '',
                'choices': ['amd64', 'arm64'],
            },
        ]
        assert matched[1].parameters == []

    def test_query_items_include_builds(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'jobs': [
                    {
                        'name': 'pipe',
                        'url': 'https://example.com/job/pipe/',
                        '_class': 'org.jenkinsci.plugins.workflow.job.WorkflowJob',
                        'color': 'blue',
                        'allBuilds': [
                            {
                                'number': 7,
                                'result': 'SUCCESS',
                                'building': False,
                                'timestamp': 1000,
                                'duration': 60000,
                                'actions': [{}, {'causes': [{'shortDescription': 'Started by timer'}]}],
                            },
                        ],
                    },
                    {
                        'name': 'dir',
                        'url': 'https://example.com/job/dir/',
                        '_class': 'com.cloudbees.hudson.plugins.folder.Folder',
                        'jobs': [],
                    },
                ]
            }
        )

        matched = jenkins.query_items(include_builds=50)

        kwargs = mock_session.request.call_args.kwargs
        assert mock_session.request.call_count == 1
        assert (
            'allBuilds[number,result,timestamp,duration,building,actions[causes[shortDescription]]]{0,50}'
            in kwargs['url']
        )
        assert kwargs['timeout'] == 180
        assert matched[0].builds == [
            {
                'number': 7,
                'result': 'SUCCESS',
                'building': False,
                'timestamp': 1000,
                'duration': 60000,
                'causes': ['Started by timer'],
            }
        ]
        assert matched[1].builds is None

    def test_query_items_include_parameters_skips_folders(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'jobs': [
                    {
                        'name': 'dir',
                        'url': 'https://example.com/job/dir/',
                        '_class': 'com.cloudbees.hudson.plugins.folder.Folder',
                        'jobs': [],
                    },
                ]
            }
        )

        matched = jenkins.query_items(include_parameters=True)

        assert matched[0].parameters is None

    def test_get_job_builds_reads_one_job_history(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'allBuilds': [{'number': 3, 'result': 'FAILURE', 'timestamp': 5, 'duration': 6, 'actions': []}]
            }
        )

        builds = jenkins.get_job_builds(fullname='folder/job', count=51)

        kwargs = mock_session.request.call_args.kwargs
        assert '/job/folder/job/job/api/json?tree=allBuilds[' in kwargs['url']
        assert kwargs['url'].endswith(']{0,51}')
        assert kwargs['timeout'] == 180
        assert builds == [
            {'number': 3, 'result': 'FAILURE', 'building': False, 'timestamp': 5, 'duration': 6, 'causes': []}
        ]

    def test_get_job_builds_match_reads_parameters_and_causes(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(json=lambda: {'allBuilds': [{'number': 3}, 'junk']})

        builds = jenkins.get_job_builds_match(fullname='folder/job', count=300)

        kwargs = mock_session.request.call_args.kwargs
        assert '/job/folder/job/job/api/json?tree=allBuilds[' in kwargs['url']
        assert 'actions[parameters[name,value],causes[userId,shortDescription]]]' in kwargs['url']
        assert kwargs['url'].endswith(']{0,300}')
        assert kwargs['timeout'] == 180
        assert builds == [{'number': 3}]

    def test_query_items_default_omits_parameters(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'jobs': [
                    {
                        'name': 'j',
                        'url': 'u',
                        '_class': 'org.jenkinsci.plugins.workflow.job.WorkflowJob',
                        'color': 'blue',
                    }
                ]
            }
        )

        matched = jenkins.query_items()

        assert 'parameterDefinitions' not in mock_session.request.call_args.kwargs['url']
        assert matched[0].parameters is None

    def test_query_items_rejects_bad_pattern(self, jenkins):
        # The pattern guard fires before any API call (raised during the compile of the 4 patterns).
        with pytest.raises(ValueError, match='invalid regex pattern'):
            jenkins.query_items(label_pattern='(unclosed')
        with pytest.raises(ValueError, match='pattern too long'):
            jenkins.query_items(fullname_pattern='x' * 3000)

    def test_build_item(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            status_code=201, headers={'Location': 'https://example.com/queue/item/123/'}
        )

        assert (
            jenkins.build_item(
                fullname='example-job',
                build_type='buildWithParameters',
                data={'param1': 'value1'},
            )
            == 123
        )

        mock_session.request.assert_called_once_with(
            method='POST',
            url='https://example.com/job/example-job/buildWithParameters',
            headers={'Jenkins-Crumb': 'crumb-value'},
            params=None,
            data={'param1': 'value1'},
            timeout=75,
        )


class TestPlugin:
    def test_get_plugins(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'plugins': [
                    {'shortName': 'plugin-a', 'version': '1.0', 'enabled': True},
                    {'shortName': 'plugin-b', 'version': '2.0', 'enabled': False},
                ]
            }
        )

        assert jenkins.get_plugins(depth=0) == [
            {'shortName': 'plugin-a', 'version': '1.0', 'enabled': True},
            {'shortName': 'plugin-b', 'version': '2.0', 'enabled': False},
        ]

    def test_get_plugin_found(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'plugins': [
                    {'shortName': 'plugin-a', 'version': '1.0'},
                    {'shortName': 'plugin-b', 'version': '2.0'},
                ]
            }
        )

        result = jenkins.get_plugin(short_name='plugin-b')
        assert result == {'shortName': 'plugin-b', 'version': '2.0'}

    def test_get_plugin_not_found(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'plugins': [
                    {'shortName': 'plugin-a', 'version': '1.0'},
                ]
            }
        )

        result = jenkins.get_plugin(short_name='nonexistent')
        assert result is None

    def test_get_plugins_with_problems(self, jenkins, mock_session, mocker):
        pass

    def test_get_plugins_with_problems_missing_dependency(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'version': '2.479.3',
            }
        )
        mock_session.request.return_value.headers = {'X-Jenkins': '2.479.3'}

        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'plugins': [
                    {
                        'shortName': 'plugin-a',
                        'version': '1.0',
                        'enabled': True,
                        'dependencies': [
                            {'shortName': 'missing-dep', 'version': '1.0', 'optional': False, 'bundled': False},
                        ],
                    },
                ]
            }
        )

        problems = jenkins.get_plugins_with_problems()
        missing_dep = next((p for p in problems if p['problem'] == 'missing_dependency'), None)
        assert missing_dep is not None
        assert missing_dep['dependency'] == 'missing-dep'

    def test_get_plugins_with_problems_optional_dependency_ignored(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'version': '2.479.3',
            }
        )
        mock_session.request.return_value.headers = {'X-Jenkins': '2.479.3'}

        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'plugins': [
                    {
                        'shortName': 'plugin-a',
                        'version': '1.0',
                        'enabled': True,
                        'dependencies': [
                            {'shortName': 'optional-dep', 'version': '1.0', 'optional': True, 'bundled': False},
                        ],
                    },
                ]
            }
        )

        problems = jenkins.get_plugins_with_problems()
        missing_optional = next((p for p in problems if p['problem'] == 'missing_optional_dependency'), None)
        assert missing_optional is not None

    def test_get_plugins_with_problems_version_mismatch(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'version': '2.479.3',
            }
        )
        mock_session.request.return_value.headers = {'X-Jenkins': '2.479.3'}

        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'plugins': [
                    {
                        'shortName': 'plugin-a',
                        'version': '1.0',
                        'enabled': True,
                        'dependencies': [
                            {'shortName': 'dep-plugin', 'version': '2.0', 'optional': False, 'bundled': False},
                        ],
                    },
                    {'shortName': 'dep-plugin', 'version': '1.5'},
                ]
            }
        )

        problems = jenkins.get_plugins_with_problems()
        version_issue = next((p for p in problems if p['problem'] == 'version_mismatch'), None)
        assert version_issue is not None

    def test_get_plugins_with_problems_installed_version_higher_no_issue(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'version': '2.479.3',
            }
        )
        mock_session.request.return_value.headers = {'X-Jenkins': '2.479.3'}

        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'plugins': [
                    {
                        'shortName': 'plugin-a',
                        'version': '1.0',
                        'enabled': True,
                        'dependencies': [
                            {'shortName': 'dep-plugin', 'version': '1.0', 'optional': False, 'bundled': False},
                        ],
                    },
                    {'shortName': 'dep-plugin', 'version': '2.0'},
                ]
            }
        )

        problems = jenkins.get_plugins_with_problems()
        version_issue = next((p for p in problems if p['problem'] == 'version_mismatch'), None)
        assert version_issue is None

    def test_get_plugins_with_updates(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'plugins': [
                    {'shortName': 'plugin-a', 'version': '1.0', 'hasUpdate': True},
                    {'shortName': 'plugin-b', 'version': '2.0', 'hasUpdate': False},
                ]
            }
        )

        result = jenkins.get_plugins_with_updates()
        assert len(result) == 1
        assert result[0]['shortName'] == 'plugin-a'

    def test_get_plugins_with_backup(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'plugins': [
                    {'shortName': 'plugin-a', 'version': '1.0', 'backupVersion': '0.9', 'downgradable': True},
                    {'shortName': 'plugin-b', 'version': '2.0'},
                ]
            }
        )

        result = jenkins.get_plugins_with_backup()
        assert len(result) == 1
        assert result[0]['shortName'] == 'plugin-a'
        assert result[0]['backupVersion'] == '0.9'

    def test_get_plugin_dependency_graph(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'plugins': [
                    {
                        'shortName': 'plugin-a',
                        'version': '1.0',
                        'dependencies': [
                            {'shortName': 'plugin-b', 'version': '1.0', 'optional': False},
                            {'shortName': 'plugin-c', 'version': '1.0', 'optional': True},
                        ],
                    },
                    {
                        'shortName': 'plugin-b',
                        'version': '1.0',
                        'dependencies': [],
                    },
                    {'shortName': 'plugin-c', 'version': '1.0', 'dependencies': []},
                ]
            }
        )

        result = jenkins.get_plugin_dependency_graph('plugin-a')
        assert 'nodes' in result
        assert 'edges' in result
        assert len(result['nodes']) == 3
        assert len(result['edges']) == 2

    def test_get_plugin_dependency_graph_not_found(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'plugins': [
                    {'shortName': 'plugin-a', 'version': '1.0', 'dependencies': []},
                ]
            }
        )

        result = jenkins.get_plugin_dependency_graph('nonexistent')
        assert 'error' in result
        assert result['error'] == 'Plugin not found: nonexistent'

    def test_get_plugins_with_problems_disabled_plugin(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'version': '2.479.3',
            }
        )
        mock_session.request.return_value.headers = {'X-Jenkins': '2.479.3'}

        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'plugins': [
                    {
                        'shortName': 'plugin-a',
                        'version': '1.0',
                        'enabled': False,
                        'dependencies': [],
                    },
                ]
            }
        )

        problems = jenkins.get_plugins_with_problems()
        disabled = next((p for p in problems if p['problem'] == 'plugin_disabled'), None)
        assert disabled is not None
        assert disabled['shortName'] == 'plugin-a'

    def test_get_plugins_with_problems_optional_version_mismatch(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'version': '2.479.3',
            }
        )
        mock_session.request.return_value.headers = {'X-Jenkins': '2.479.3'}

        mock_session.request.return_value = mocker.Mock(
            json=lambda: {
                'plugins': [
                    {
                        'shortName': 'plugin-a',
                        'version': '1.0',
                        'enabled': True,
                        'dependencies': [
                            {'shortName': 'optional-dep', 'version': '2.0', 'optional': True, 'bundled': False},
                        ],
                    },
                    {'shortName': 'optional-dep', 'version': '1.5'},
                ]
            }
        )

        problems = jenkins.get_plugins_with_problems()
        version_issue = next((p for p in problems if p['problem'] == 'version_mismatch_optional'), None)
        assert version_issue is not None
        assert version_issue['dependency'] == 'optional-dep'

    def test_run_script(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(text='Result: script output', raise_for_status=mocker.Mock())

        result = jenkins.run_script('println("test")')

        assert result == 'script output'
        mock_session.request.assert_called_once_with(
            method='POST',
            url='https://example.com/scriptText',
            headers={'Jenkins-Crumb': 'crumb-value'},
            data={'script': b'println("test")'},
            params=None,
            timeout=75,
        )

    def test_run_script_without_result_prefix(self, jenkins, mock_session, mocker):
        mock_session.request.return_value = mocker.Mock(text='direct output', raise_for_status=mocker.Mock())

        result = jenkins.run_script('return "direct"')

        assert result == 'direct output'
        mock_session.request.assert_called_once_with(
            method='POST',
            url='https://example.com/scriptText',
            headers={'Jenkins-Crumb': 'crumb-value'},
            data={'script': b'return "direct"'},
            params=None,
            timeout=75,
        )


@pytest.mark.parametrize(
    ('pattern', 'expected'),
    [
        ('conclusion=x|(?i)timeout', '(?i)conclusion=x|timeout'),
        ('x(?im)y(?s)z', '(?ims)xyz'),
        ('(?i)a|(?i)b', '(?i)a|b'),
        ('(?i)already-first', '(?i)already-first'),
        ('a(?i:scoped)c', 'a(?i:scoped)c'),
        ('plain|text', 'plain|text'),
    ],
)
def test_hoist_inline_flags(pattern, expected):
    from mcp_jenkins.jenkins.rest_client import hoist_inline_flags

    assert hoist_inline_flags(pattern) == expected


def test_compile_user_regex_matches_hoisted_flags_and_keeps_real_errors():
    from mcp_jenkins.jenkins.rest_client import compile_user_regex

    assert compile_user_regex('ok|(?i)timed out').search('Build TIMED OUT')
    with pytest.raises(ValueError, match=r'invalid regex pattern: missing \]'):
        compile_user_regex('a(?i)[')
