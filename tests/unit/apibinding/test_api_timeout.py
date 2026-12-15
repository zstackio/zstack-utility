"""Deadline behaviour of the 4.8.x Python 2 API client."""
import json
import sys

import pytest


class PollingMsg(object):
    FULL_NAME = 'TestMsg'


@pytest.fixture
def client(monkeypatch):
    if sys.version_info[0] != 2:
        pytest.skip('4.8.x apibinding runs on Python 2')
    from apibinding import api

    calls = []

    def post(url, cmd, **kwargs):
        calls.append('POST')
        return json.dumps({'state': 'Processing', 'uuid': 'test-job'})

    def wait_for(state, success=True, exception_on_error=True, timeout=500,
                 interval=500):
        def get(url, **kwargs):
            calls.append('GET')
            assert url.endswith('/test-job')
            event = {'success': success, 'error': {'code': 'TEST_ERROR',
                     'description': 'test failure', 'details': 'from server'}}
            return json.dumps({'state': state, 'result': json.dumps({'TestEvent': event})})

        monkeypatch.setattr(api.http, 'json_dump_get', get)
        cmd = PollingMsg()
        cmd.timeout = timeout
        return api.Api(result_path='/api/result/').async_call_wait_for_complete(
            cmd, apievent=object(), exception_on_error=exception_on_error, interval=interval)

    monkeypatch.setattr(api.http, 'json_dump_post', post)
    monkeypatch.setattr(api.time, 'sleep', lambda seconds: None)
    yield api, wait_for
    assert calls == ['POST', 'GET']


@pytest.mark.parametrize('timeout,interval', [(500, 500), (250, 500), (5000, 500)])
def test_final_success(client, timeout, interval):
    _, wait_for = client
    name, event = wait_for('Done', timeout=timeout, interval=interval)
    assert name == 'TestEvent'
    assert event.success


def test_final_business_error(client):
    api, wait_for = client
    with pytest.raises(api.ApiError, match='TEST_ERROR'):
        wait_for('Done', success=False)


def test_final_business_error_can_be_returned(client):
    _, wait_for = client
    name, event = wait_for('Done', success=False, exception_on_error=False)
    assert name == 'TestEvent'
    assert not event.success
    assert event.error.code == 'TEST_ERROR'


@pytest.mark.parametrize('timeout,interval', [(500, 500), (None, 1800000)])
def test_unfinished_request_times_out(client, timeout, interval):
    api, wait_for = client
    with pytest.raises(api.ApiError) as error:
        wait_for('Processing', timeout=timeout, interval=interval)
    assert str(error.value) == 'API call[TestMsg] timeout after %dms' % interval
