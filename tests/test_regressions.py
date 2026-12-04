import io
import json
import time
from multiprocessing import Value
from threading import Event
from unittest.mock import Mock

import pandas as pd
import pytest
from stimulus_generator import backend
from stimulus_generator import app as web


def large_result():
    return 'x' * 1_000_000


def slow_result():
    time.sleep(5)


def failed_result():
    raise ValueError('provider failed')


@pytest.mark.parametrize('func,timeout,expected', [(large_result, 5, None), (slow_result, .1, 'timed out'), (failed_result, 5, 'provider failed')])
def test_process_result(func, timeout, expected):
    result = backend.call_with_timeout(func, (), {}, timeout)
    if expected:
        assert expected in result['error']
    else:
        assert result == 'x' * 1_000_000


@pytest.mark.parametrize('result', [{}, {'criterion': 'false'}, {'criterion': 1}, {'criterion': None}, [], {'criterion': True, 'extra': True}])
def test_validation_fails_closed(result):
    assert 'error' in backend.validate_boolean_result(result, {'criterion': {'type': 'boolean'}})


def test_validation_retains_real_false():
    assert backend.validate_boolean_result({'criterion': False}, {'criterion': {}}) == {'criterion': False}


@pytest.mark.parametrize('result', [{'error': 'outage'}, {}, {'quality': '7'}, {'quality': True}, {'quality': 8}, {'quality': 2.5}])
def test_invalid_scores_are_missing(result):
    assert backend.validate_scores(result, {'quality': {'type': 'integer', 'minimum': 1, 'maximum': 7}}) == {'quality': None}


def test_real_zero_is_preserved():
    assert backend.validate_scores({'quality': 0}, {'quality': {'type': 'integer', 'minimum': 0}}) == {'quality': 0}


def test_openai_parameters(monkeypatch):
    create = Mock(return_value={})
    monkeypatch.setattr(backend.openai.ChatCompletion, 'create', create)
    backend.OpenAIClient('dummy')._api_call('prompt', {}, {'model': 'gpt-4o', 'temperature': 0}, 'dummy')
    assert create.call_args.kwargs['temperature'] == 0


@pytest.mark.parametrize('address', ['127.0.0.1', '10.0.0.1', '169.254.169.254', '::1', '::ffff:127.0.0.1'])
def test_private_api_blocked(monkeypatch, address):
    monkeypatch.setattr(backend.socket, 'getaddrinfo', lambda *a, **k: [(2, 1, 6, '', (address, 443))])
    with pytest.raises(ValueError):
        backend.resolve_public_api('https://example.com/chat')


def test_https_pinned_and_redirect_blocked(monkeypatch):
    monkeypatch.setattr(backend.socket, 'getaddrinfo', lambda *a, **k: [(2, 1, 6, '', ('8.8.8.8', 443))])
    pool = Mock()
    pool.request.return_value.status = 302
    factory = Mock(return_value=pool)
    monkeypatch.setattr(backend.urllib3, 'HTTPSConnectionPool', factory)
    with pytest.raises(backend.RequestException):
        backend.post_public_json('https://example.com/chat', {}, {})
    assert factory.call_args.kwargs['host'] == '8.8.8.8'
    assert factory.call_args.kwargs['server_hostname'] == 'example.com'
    assert factory.call_args.kwargs['cert_reqs'] == 'CERT_REQUIRED'
    assert pool.request.call_args.kwargs['redirect'] is False
    pool.close.assert_called_once()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, 'SESSION_DIR', str(tmp_path))
    web.active_sessions.clear()
    return web.app.test_client()


def test_duplicate_submission_does_not_mutate_worker(client):
    state = web.load_session('test')
    state['generation_thread'] = Mock(is_alive=Mock(return_value=True))
    state['generation_file'] = 'old.csv'
    response = client.post('/test/generate_stimulus', json={'iteration': 1, 'experimentDesign': 'design'})
    assert response.status_code == 409
    assert not state['stop_event'].is_set()
    assert state['generation_file'] == 'old.csv'


def test_invalid_input_keeps_results(client):
    state = web.load_session('test')
    state['generation_file'] = 'old.csv'
    response = client.post('/test/generate_stimulus', json={'iteration': None, 'experimentDesign': 'design'})
    assert response.status_code == 400
    assert state['generation_file'] == 'old.csv'


def test_repeat_download_and_disk_restore(client):
    state = web.load_session('test')
    state['generation_file'] = 'test.csv'
    state['dataframe'] = pd.DataFrame([{'stimulus_content': {'text': 'hello'}, 'quality': None, 'scoring_error': 'API error'}])
    web.save_session('test', state)
    web.active_sessions.clear()
    for _ in range(2):
        response = client.get('/test/download/test.csv')
        assert response.status_code == 200
        df = pd.read_csv(io.BytesIO(response.data))
        assert df.loc[0, 'text'] == 'hello'
        assert pd.isna(df.loc[0, 'score_quality'])
        assert df.loc[0, 'scoring_status'] == 'failed'
        detail = client.get('/test/download/test.csv?variant=detailed')
        assert pd.read_csv(io.BytesIO(detail.data)).loc[0, 'scoring_error'] == 'API error'
    assert web.active_sessions['test']['dataframe'] is not None


def test_history_survives_new_batches_and_disk_restore(client, monkeypatch):
    model = Mock()
    model.get_default_params.return_value = {}
    model.generate_completion.side_effect = [
        {'text': '第一批：香港中文大學'}, {'ok': True}, {'quality': 6},
        {'text': '第二批：中文，逗号与换行\n第二行'}, {'ok': True}, {'quality': 5}]
    monkeypatch.setattr(backend, 'create_model_client', lambda *args: model)
    request = {'iteration': 1, 'experimentDesign': '中文实验', 'modelChoice': 'GPT-4o',
               'agent1Properties': json.dumps({'text': {'type': 'string'}}),
               'agent2Properties': json.dumps({'ok': {'type': 'boolean'}}),
               'agent3Properties': json.dumps({'quality': {'type': 'integer'}})}
    for _ in range(2):
        assert client.post('/history/generate_stimulus', json=request).status_code == 200
        web.active_sessions['history']['generation_thread'].join(5)
    web.active_sessions.clear()
    history = client.get('/history/generation_history').get_json()['history']
    assert len(history) == 2
    assert history[0]['filename'] != history[1]['filename']
    assert all(row['rows'] == 1 and not row['partial'] for row in history)
    for entry, expected in zip(history, ['第二批：中文，逗号与换行\n第二行', '第一批：香港中文大學']):
        response = client.get('/history/download/' + entry['filename'])
        assert response.status_code == 200
        assert response.data.startswith(b'\xef\xbb\xbf')
        assert 'charset=utf-8' in response.content_type
        assert pd.read_csv(io.BytesIO(response.data)).loc[0, 'text'] == expected
        assert client.get('/another-session/download/' + entry['filename']).status_code == 404


def test_history_migrates_existing_latest_result_once(client):
    state = web.load_session('legacy')
    state['generation_file'] = 'legacy.csv'
    state['dataframe'] = pd.DataFrame([{'stimulus_content': {'条件': '繁體中文、简体中文'}}])
    web.save_session('legacy', state)
    for _ in range(2):
        assert len(client.get('/legacy/generation_history').get_json()['history']) == 1
    web.active_sessions.clear()
    response = client.get('/legacy/download/legacy.csv')
    assert response.data.startswith(b'\xef\xbb\xbf')
    assert '繁體中文、简体中文' in response.data.decode('utf-8-sig')


def test_partial_results_are_in_history(client, monkeypatch):
    dataframe = pd.DataFrame([{'stimulus_content': {'text': 'partial'}}])
    monkeypatch.setattr(web, 'generate_stimuli', lambda settings: (dataframe, 'partial.csv'))
    assert client.post('/partial-history/generate_stimulus', json={
        'iteration': 2, 'experimentDesign': 'design', 'modelChoice': 'GPT-4o'}).status_code == 200
    web.active_sessions['partial-history']['generation_thread'].join(5)
    history = client.get('/partial-history/generation_history').get_json()['history']
    assert len(history) == 1 and history[0]['partial'] and history[0]['rows'] == 1


@pytest.mark.parametrize('fields', ['Verb', [1], ['unknown']])
def test_invalid_duplication_fields_leave_results_intact(client, fields):
    state = web.load_session('invalid-fields')
    state['generation_file'] = 'existing.csv'
    response = client.post('/invalid-fields/generate_stimulus', json={
        'iteration': 1, 'experimentDesign': 'design', 'modelChoice': 'GPT-4o',
        'avoidDuplicationFields': fields})
    assert response.status_code == 400
    assert state['generation_file'] == 'existing.csv'


def test_server_orders_elements_before_numeric_conditions(client, monkeypatch):
    captured = {}
    def generate(config):
        captured.update(config)
        return pd.DataFrame([{'stimulus_content': {'Verb': 'walk', '1': 'A sentence.'}}]), 'result.csv'
    monkeypatch.setattr(web, 'generate_stimuli', generate)
    response = client.post('/field-order/generate_stimulus', json={
        'iteration': 1, 'experimentDesign': 'design', 'modelChoice': 'GPT-4o',
        'agent1Properties': json.dumps({'1': {'type': 'string'}, 'Verb': {'type': 'string'}}),
        'previousStimuli': json.dumps([{'1': 'Example.', 'Verb': 'eat'}]),
        'avoidDuplicationFields': ['Verb']})
    assert response.status_code == 200
    web.active_sessions['field-order']['generation_thread'].join(5)
    assert list(captured['agent_1_properties']) == ['Verb', '1']
    assert list(captured['previous_stimuli'][0]) == ['Verb', '1']


def test_uniqueness_fields_reach_generator_but_are_hidden_from_logs(monkeypatch, capsys):
    config = settings()
    config['previous_stimuli'] = [{'Verb': 'eat', 'Active': 'Example sentence.'}]
    config['agent_1_properties'] = {'Verb': {'type': 'string'}, 'Active': {'type': 'string'}}
    config['avoid_duplication_fields'] = ['Verb']
    events = []
    config['websocket_callback'] = lambda kind, message: events.append((kind, message))
    model = Mock()
    model.get_default_params.return_value = {}
    model.generate_completion.side_effect = [
        {'Verb': 'jump', 'Active': 'A new sentence.'}, {'ok': True}, {'quality': 6}]
    monkeypatch.setattr(backend, 'create_model_client', lambda *args: model)
    dataframe, _ = backend.generate_stimuli(config)
    prompt, properties, _ = model.generate_completion.call_args_list[0].args
    assert list(properties) == ['Verb', 'Active']
    assert "'Verb': 'eat'" in prompt
    assert dataframe.loc[0, 'stimulus_content']['Verb'] == 'jump'
    generator_output = next(message for kind, message in events if "Generator's Output:" in message)
    assert json.loads(generator_output.split(': ', 1)[1]) == {'Active': 'A new sentence.'}
    assert not any('Verb' in message or 'jump' in message for _, message in events)
    assert 'jump' not in capsys.readouterr().out


def settings():
    return dict(stop_event=Event(), current_iteration=Value('i', 0), total_iterations=Value('i', 1),
                experiment_design='design', previous_stimuli=[], model_choice='GPT-4o', iteration=1,
                agent_1_properties={'text': {'type': 'string'}},
                agent_2_properties={'ok': {'type': 'boolean'}},
                agent_3_properties={'quality': {'type': 'integer', 'minimum': 1, 'maximum': 7}})


def test_full_flow(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    client = Mock()
    client.get_default_params.return_value = {'model': 'gpt-4o'}
    client.generate_completion.side_effect = [{'text': 'hello'}, {'ok': True}, {'quality': 6}]
    monkeypatch.setattr(backend, 'create_model_client', lambda *a: client)
    df, filename = backend.generate_stimuli(settings())
    assert len(df) == 1 and df.loc[0, 'scores']['quality'] == 6
    assert df.loc[0, 'stimulus_content'] == {'text': 'hello'}
    assert client.generate_completion.call_count == 3
    assert filename.endswith('.csv')


def test_provider_failure_is_bounded(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    client = Mock()
    client.generate_completion.return_value = {'error': 'bad key'}
    monkeypatch.setattr(backend, 'create_model_client', lambda *a: client)
    assert backend.generate_stimuli(settings()) == (None, None)
    assert client.generate_completion.call_count == 50


def test_failed_score_still_exports_missing_value(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    client = Mock()
    client.get_default_params.return_value = {}
    client.generate_completion.side_effect = [{'text': 'hello'}, {'ok': True}, {'error': 'outage'}]
    monkeypatch.setattr(backend, 'create_model_client', lambda *a: client)
    df, _ = backend.generate_stimuli(settings())
    assert pd.isna(df.loc[0, 'scores']['quality'])
    assert df.loc[0, 'scoring_error']


def test_legacy_stimulus_and_nonzero_index():
    df = pd.DataFrame([{'stimulus_content': "{'text': 'legacy'}"}], index=[5])
    result = pd.read_csv(io.BytesIO(web.export_csv_bytes(df)))
    assert len(result) == 1 and result.loc[0, 'text'] == 'legacy'


def test_session_path_is_confined():
    with pytest.raises(ValueError):
        web.get_session_file('../outside')


def test_individual_validation_and_scoring():
    client = Mock()
    client.get_default_params.return_value = {}
    client.generate_completion.return_value = {'ok': 'false'}
    assert 'error' in backend.agent_2_validate_stimulus_individual(client, {}, 'design', {'ok': {'type': 'boolean'}})
    client.generate_completion.return_value = {'quality': 99}
    assert backend.agent_3_score_stimulus_individual(client, {}, 'design', {'quality': {'minimum': 1, 'maximum': 7}}) == {'quality': None}


def test_http_generate_status_download_and_websocket(client, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    model = Mock()
    model.get_default_params.return_value = {'model': 'gpt-4o'}
    scoring_started, finish_scoring = Event(), Event()
    responses = iter([{'text': 'hello'}, {'ok': True}, {'quality': 6}])

    def complete(*_):
        result = next(responses)
        if 'quality' in result:
            scoring_started.set()
            assert finish_scoring.wait(5)
        return result

    model.generate_completion.side_effect = complete
    monkeypatch.setattr(backend, 'create_model_client', lambda *a: model)
    ws = web.socketio.test_client(web.app)
    ws.emit('join_session', {'session_id': 'integration'})
    response = client.post('/integration/generate_stimulus', json={
        'iteration': 1, 'experimentDesign': 'design', 'modelChoice': 'GPT-4o',
        'agent1Properties': json.dumps({'text': {'type': 'string'}}),
        'agent2Properties': json.dumps({'ok': {'type': 'boolean'}}),
        'agent3Properties': json.dumps({'quality': {'type': 'integer', 'minimum': 1, 'maximum': 7}})})
    assert response.status_code == 200
    try:
        assert scoring_started.wait(5)
        running = client.get('/integration/generation_status').get_json()
        assert running['status'] == 'running' and running['progress'] == 0
        assert (running['stage']['name'], running['stage']['item'], running['stage']['total']) == ('scoring', 1, 1)
    finally:
        finish_scoring.set()
    web.active_sessions['integration']['generation_thread'].join(5)
    assert not web.active_sessions['integration']['generation_thread'].is_alive()
    status = client.get('/integration/generation_status').get_json()
    assert status['status'] == 'completed'
    download = client.get('/integration/download/' + status['file'])
    assert download.status_code == 200
    assert b'hello' in download.data
    assert any(event['name'] == 'stimulus_update' for event in ws.get_received())
    ws.disconnect()


def test_stop_retains_partial_results(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    config = settings()
    config['iteration'] = 2
    client = Mock()
    client.get_default_params.return_value = {}
    responses = iter([{'text': 'first'}, {'ok': True}, {'quality': 5}, {'text': 'second'}])
    def completion(*args):
        value = next(responses)
        if value == {'text': 'second'}:
            config['stop_event'].set()
        return value
    client.generate_completion.side_effect = completion
    monkeypatch.setattr(backend, 'create_model_client', lambda *a: client)
    df, filename = backend.generate_stimuli(config)
    assert len(df) == 1 and df.loc[0, 'scores']['quality'] == 5
    assert df.loc[0, 'stopped_by_user']
    assert '_stopped' in filename


def test_custom_api_payload_and_response(monkeypatch):
    response = {'choices': [{'message': {'content': '{"ok": true}'}}]}
    post = Mock(return_value=response)
    monkeypatch.setattr(backend, 'post_public_json', post)
    monkeypatch.setattr(backend, 'call_with_timeout', lambda func, args, kwargs, timeout: func(*args, **kwargs))
    client = backend.CustomModelClient('https://example.com/chat', 'dummy', 'custom-model')
    assert client.generate_completion('prompt', {'ok': {'type': 'boolean'}}, {'temperature': 0}) == {'ok': True}
    url, headers, payload = post.call_args.args
    assert url == 'https://example.com/chat'
    assert headers['Authorization'] == 'Bearer dummy'
    assert payload['model'] == 'custom-model' and payload['temperature'] == 0


def test_empty_worker_queue(monkeypatch):
    import queue
    result_queue = Mock()
    result_queue.get.side_effect = queue.Empty
    process = Mock()
    process.is_alive.return_value = False
    monkeypatch.setattr(backend, 'Queue', lambda: result_queue)
    monkeypatch.setattr(backend, 'Process', lambda **kwargs: process)
    assert 'no result' in backend.call_with_timeout(None, (), {}, 1)['error']
    result_queue.close.assert_called_once()


@pytest.mark.parametrize('url,expected', [
    ('https://api.openai.com/v1/chat/completions', 'json_schema'),
    ('https://api.deepseek.com/chat/completions', 'json_object'),
    ('https://openrouter.ai/api/v1/chat/completions', 'json_object'),
    ('https://example.com/v1/chat/completions', 'json_object'),
    ('https://api.openai.com.example.com/chat/completions', 'json_object'),
])
@pytest.mark.parametrize('prompt,properties,instruction', [
    ('Generate one item', {'Text': {'type': 'string'}}, 'field types'),
    ('Evaluate the following stimulus', {'Valid': {'type': 'boolean'}}, 'JSON booleans'),
    ('Rate the following stimulus', {'Fluency': {'type': 'integer', 'minimum': 0, 'maximum': 10}}, 'inclusive ranges'),
])
def test_response_format_matches_provider(monkeypatch, url, expected, prompt, properties, instruction):
    post = Mock(return_value={'choices': [{'message': {'content': '{}'}}]})
    monkeypatch.setattr(backend, 'post_public_json', post)
    monkeypatch.setattr(backend, 'call_with_timeout', lambda func, args, kwargs, timeout: func(*args, **kwargs))
    backend.CustomModelClient(url, 'dummy', 'test-model').generate_completion(prompt, properties, {'max_tokens': 2000, 'temperature': 0.7})
    payload = post.call_args.args[2]
    assert payload['response_format']['type'] == expected
    assert payload['max_tokens'] == 2000
    assert payload['temperature'] == 0.7
    if expected == 'json_object':
        message = payload['messages'][-1]['content']
        assert json.dumps(properties, ensure_ascii=False) in message
        assert instruction in message
        assert 'exactly these fields' in message
    else:
        assert payload['response_format']['json_schema']['schema']['properties'] == properties


def test_existing_repetition_rule_is_preserved():
    assert backend.check_stimulus_repetition({'text': 'new', 'condition': 'A'}, [{'text': 'old', 'condition': 'A'}])
    assert not backend.check_stimulus_repetition({'text': 'new'}, [{'text': 'old'}])


@pytest.mark.parametrize('url,model,params,effort_key', [
    ('https://api.openai.com/v1/chat/completions', 'gpt-5.4', {'temperature': 0}, 'reasoning_effort'),
    ('https://openrouter.ai/api/v1/chat/completions', 'openai/gpt-5.4', {'temperature': 0}, 'reasoning'),
    ('https://api.openai.com/v1/chat/completions', 'gpt-5.4', {'temperature': 0, 'reasoning_effort': 'high'}, 'reasoning_effort'),
    ('https://openrouter.ai/api/v1/chat/completions', 'openai/gpt-5.4', {'temperature': 0, 'reasoning': {'effort': 'high'}}, 'reasoning'),
])
def test_gpt54_sampling_compatibility(monkeypatch, url, model, params, effort_key):
    post = Mock(return_value={'choices': [{'message': {'content': '{"ok": true}'}}]})
    monkeypatch.setattr(backend, 'post_public_json', post)
    monkeypatch.setattr(backend, 'call_with_timeout', lambda func, args, kwargs, timeout: func(*args, **kwargs))
    assert backend.CustomModelClient(url, 'dummy', model).generate_completion('prompt', {}, params) == {'ok': True}
    payload = post.call_args.args[2]
    effort = payload[effort_key]
    effort = effort['effort'] if isinstance(effort, dict) else effort
    assert effort == ('high' if 'reasoning' in params or 'reasoning_effort' in params else 'none')
    assert ('temperature' in payload) == (effort == 'none')


@pytest.mark.parametrize('url,model,token_key', [
    ('https://api.openai.com/v1/chat/completions', 'gpt-5.4', 'max_completion_tokens'),
    ('https://openrouter.ai/api/v1/chat/completions', 'openai/gpt-5.4', 'max_tokens'),
])
def test_prefilled_params_work_with_reference_models(monkeypatch, url, model, token_key):
    post = Mock(return_value={'choices': [{'message': {'content': '{"text": "item"}'}}]})
    monkeypatch.setattr(backend, 'post_public_json', post)
    monkeypatch.setattr(backend, 'call_with_timeout', lambda func, args, kwargs, timeout: func(*args, **kwargs))
    params = {'max_tokens': 2000, 'temperature': 0.7}
    backend.CustomModelClient(url, 'dummy', model).generate_completion('prompt', {}, params)
    payload = post.call_args.args[2]
    assert payload[token_key] == 2000
    assert payload['temperature'] == 0.7
    if token_key == 'max_completion_tokens':
        assert 'max_tokens' not in payload
    assert params == {'max_tokens': 2000, 'temperature': 0.7}



def test_dimension_heavy_websocket_output_stays_parseable(client):
    ws = web.socketio.test_client(web.app)
    ws.emit('join_session', {'session_id': 'many-dimensions'})
    ws.get_received()
    dimensions = {f'Validation criterion {i}': True for i in range(80)}
    message = "Validator's Output: " + json.dumps(dimensions)
    assert len(message) > 1000
    web.websocket_send('many-dimensions', 'validator', message)
    events = [event for event in ws.get_received() if event['name'] == 'stimulus_update']
    assert events[0]['args'][0]['message'] == message
    ws.disconnect()


def test_json_object_property_drafting_preserves_requested_structure(monkeypatch):
    post = Mock(return_value={'choices': [{'message': {'content': '{"criteria": {"Valid": "Requirement"}}'}}]})
    monkeypatch.setattr(backend, 'post_public_json', post)
    monkeypatch.setattr(backend, 'call_with_timeout', lambda func, args, kwargs, timeout: func(*args, **kwargs))
    client = backend.CustomModelClient('https://openrouter.ai/api/v1/chat/completions', 'dummy', 'test-model')
    result = client.generate_completion('Draft criteria and aspects as JSON', {})
    message = post.call_args.args[2]['messages'][-1]['content']
    assert 'exactly these fields' not in message
    assert 'structure requested above' in message
    assert result['criteria']['Valid'] == 'Requirement'


@pytest.mark.parametrize("reject", [False, True])
def test_agent_requests_batch_complete_items(monkeypatch, tmp_path, reject):
    monkeypatch.chdir(tmp_path)
    config = settings()
    config.update(iteration=25, batch_size=10)
    config["agent_1_properties"]["condition_b"] = {"type": "string"}
    calls = {"string": [], "boolean": [], "integer": []}
    client = Mock()
    client.get_default_params.return_value = {}

    def respond(prompt, properties, params):
        kind = next(iter(properties.values()))["type"]
        size = len(properties) // (2 if kind == "string" else 1)
        calls[kind].append(size)
        if kind == "string":
            return {key: f"{len(calls[kind])}_{key}" for key in properties}
        if kind == "boolean":
            return {key: not (reject and len(calls[kind]) == 1 and key == "item_2_ok")
                    for key in properties}
        return dict.fromkeys(properties, 6)

    client.generate_completion.side_effect = respond
    rows, _ = backend.generate_stimuli(config, model_client=client)
    assert len(rows) == 25
    expected = [10, 10, 6 if reject else 5]
    assert calls["string"] == calls["boolean"] == expected
    assert calls["integer"] == ([9, 10, 6] if reject else expected)
    assert all(set(item) == {"text", "condition_b"} for item in rows.stimulus_content)
    assert all(scores == {"quality": 6} for scores in rows.scores)


def test_failed_candidate_releases_shared_value_and_skips_later_criteria():
    config = settings()
    config.update(iteration=2, batch_size=2, agent_2_individual_validation=True)
    config['agent_2_properties']['second'] = {'type': 'boolean'}
    config['agent_1_properties']['verb'] = {'type': 'string'}
    model = Mock()
    model.get_default_params.return_value = {}
    model.generate_completion.side_effect = [
        {'item_1_text': 'bad', 'item_1_verb': 'read', 'item_2_text': 'good', 'item_2_verb': 'READ'},
        {'item_1_ok': False, 'item_2_ok': True}, {'item_2_second': True}, {'item_2_quality': 5},
        {'text': 'replacement', 'verb': 'paint'}, {'ok': True}, {'second': True}, {'quality': 6},
    ]
    result, _ = backend.generate_stimuli(config, model_client=model)
    assert [row['text'] for row in result.stimulus_content] == ['good', 'replacement']
    assert list(model.generate_completion.call_args_list[2].args[1]) == ['item_2_second']
    assert list(model.generate_completion.call_args_list[3].args[1]) == ['item_2_quality']
    assert model.generate_completion.call_count == 8


def test_retry_of_same_submission_runs_once_after_completion_and_reload(client, monkeypatch):
    dataframe = pd.DataFrame([{'stimulus_content': {'text': 'result'}}])
    worker = Mock(return_value=(dataframe, 'result.csv'))
    monkeypatch.setattr(web, 'generate_stimuli', worker)
    data = {'requestId': 'local-test-1', 'iteration': 1, 'experimentDesign': 'design', 'modelChoice': 'GPT-4o'}
    endpoint = '/idempotent/generate_stimulus'
    assert client.post(endpoint, json=data).status_code == 200
    web.active_sessions['idempotent']['generation_thread'].join(5)
    web.active_sessions.clear()
    assert client.post(endpoint, json=data).status_code == 200
    assert worker.call_count == 1
    assert client.post(endpoint, json={**data, 'requestId': 'local-test-2'}).status_code == 200
    web.active_sessions['idempotent']['generation_thread'].join(5)
    assert client.post(endpoint, json=data).status_code == 409
    assert worker.call_count == 2


def reject_credentials():
    raise backend.ModelRequestRejected('HTTP 401')


def test_terminal_provider_rejection_survives_process_boundary():
    with pytest.raises(backend.ModelRequestRejected, match='401'):
        backend.call_with_timeout(reject_credentials, (), {}, 5)


def test_partial_results_preserve_terminal_provider_error():
    config = settings()
    config['iteration'] = 2
    model = Mock()
    model.get_default_params.return_value = {}
    model.generate_completion.side_effect = [{'text': 'one'}, {'ok': True}, {'quality': 5},
                                            backend.ModelRequestRejected('HTTP 403')]
    frame, _ = backend.generate_stimuli(config, model_client=model)
    assert len(frame) == 1 and 'HTTP 403' in frame.iloc[0]['error_message']
    assert model.generate_completion.call_count == 4
