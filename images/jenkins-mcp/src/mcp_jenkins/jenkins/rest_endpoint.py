from string import Formatter


class RestEndpoint(str):
    def __new__(cls, value: str) -> str:
        obj = str.__new__(cls, value)
        obj._fields = {name for _, name, _, _ in Formatter().parse(value) if name}
        return obj

    def __call__(self, **kwargs: str | int) -> str:
        if missing := self._fields.difference(kwargs):
            raise KeyError(f'Missing: {missing}')

        return self.format(**kwargs)


CRUMB = RestEndpoint('crumbIssuer/api/json')

ITEM = RestEndpoint('{folder}job/{name}/api/json?depth={depth}')
ITEMS = RestEndpoint('{folder}/api/json?tree={query}')
ITEM_CONFIG = RestEndpoint('{folder}job/{name}/config.xml')
ITEM_PARAMETERS = RestEndpoint(
    '{folder}job/{name}/api/json'
    '?tree=property[parameterDefinitions[name,type,description,defaultParameterValue[value],choices]]'
)
ITEM_BUILD = RestEndpoint('{folder}job/{name}/{build_type}')
ITEM_CREATE = RestEndpoint('{folder}createItem')
ITEM_DELETE = RestEndpoint('{folder}job/{name}/doDelete')

QUEUE = RestEndpoint('queue/api/json?depth={depth}')
QUEUE_ITEM = RestEndpoint('queue/item/{id}/api/json?depth={depth}')
QUEUE_CANCEL_ITEM = RestEndpoint('queue/cancelItem?id={id}')

NODE = RestEndpoint('computer/{name}/api/json?depth={depth}')
NODES = RestEndpoint('computer/api/json?depth={depth}')
NODE_CONFIG = RestEndpoint('computer/{name}/config.xml')

VIEW = RestEndpoint('{view_path}/api/json?depth={depth}')
VIEWS = RestEndpoint('api/json?tree=views[name,url]')

BUILD = RestEndpoint('{folder}job/{name}/{number}/api/json?depth={depth}')
BUILD_CONSOLE_OUTPUT = RestEndpoint('{folder}job/{name}/{number}/consoleText')
BUILD_STOP = RestEndpoint('{folder}job/{name}/{number}/stop')
BUILD_REPLAY = RestEndpoint('{folder}job/{name}/{number}/replay')
BUILD_PARAMETERS = RestEndpoint('{folder}job/{name}/{number}/api/json?tree=actions[parameters[name,value]]')
BUILD_TEST_REPORT = RestEndpoint('{folder}job/{name}/{number}/testReport/api/json?depth={depth}')
BUILD_ARTIFACT = RestEndpoint('{folder}job/{name}/{number}/artifact/{relative_path}')
BUILD_ARTIFACTS = RestEndpoint('{folder}job/{name}/{number}/api/json?tree=artifacts[fileName,relativePath,displayPath]')
JOB_BUILDS = RestEndpoint(
    '{folder}job/{name}/api/json?tree=builds[number,result,timestamp,duration,building,url,queueId]{{0,{count}}}'
)
# One GET for a build walk: history plus each build's parameters and JUnit counts. ParametersAction and
# TestResultAction both surface under actions, in no fixed position.
JOB_ALL_BUILDS = RestEndpoint(
    '{folder}job/{name}/api/json?tree=allBuilds[number,result,timestamp,duration,building,'
    'actions[causes[shortDescription]]]{{0,{count}}}'
)
# One GET for find_last_build: allBuilds is not cut at 100 like builds, the range bounds it.
JOB_ALL_BUILDS_MATCH = RestEndpoint(
    '{folder}job/{name}/api/json?tree=allBuilds[number,result,timestamp,building,'
    'actions[parameters[name,value],causes[userId,shortDescription]]]{{0,{count}}}'
)
JOB_BUILDS_WALK = RestEndpoint(
    '{folder}job/{name}/api/json?tree=builds[number,result,timestamp,duration,building,url,queueId,'
    'actions[parameters[name,value],failCount,skipCount,totalCount,causes[shortDescription]]]{{0,{count}}}'
)
BUILD_WORKFLOW_DESCRIBE = RestEndpoint('{folder}job/{name}/{number}/wfapi/describe')
BUILD_CHANGESETS = RestEndpoint(
    '{folder}job/{name}/{number}/api/json'
    '?tree=changeSet[items[commitId,author[fullName],msg,timestamp,affectedPaths]],'
    'changeSets[items[commitId,author[fullName],msg,timestamp,affectedPaths]]'
)

PLUGIN_LIST = RestEndpoint('pluginManager/api/json?depth={depth}')
PLUGIN_LIST_TREE = RestEndpoint('pluginManager/api/json?tree=plugins[{tree}]')

SCRIPT_TEXT = RestEndpoint('scriptText')
