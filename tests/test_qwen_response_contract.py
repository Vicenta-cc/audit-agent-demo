import pytest

from backend.audit_agent.qwen_client import ChatCompletionText, QwenClient


@pytest.mark.parametrize('body', ['[]', '[{"segment_summary":"x"}]', 'null', '"text"', '42', 'true'])
@pytest.mark.parametrize('metadata', [{}, {'model': 'test', 'finish_reason': 'stop'}])
def test_chat_response_non_object_preserves_raw_for_contract_validation(body, metadata):
    client = QwenClient.__new__(QwenClient)
    result = client._parse_chat_json(ChatCompletionText(body, metadata))
    assert result.get('raw_response') == body
    assert 'segment_summary' not in result
    assert 'risk_level' not in result
    if metadata:
        assert result['_llm_meta'] == metadata


def test_chat_response_object_and_malformed_json_keep_existing_contract():
    client = QwenClient.__new__(QwenClient)
    assert client._parse_chat_json('{"segment_summary":"ok","visual_risks":[]}') == {
        'segment_summary': 'ok', 'visual_risks': []}
    assert client._parse_chat_json('not-json') == {'raw_response': 'not-json'}
    # Other callers of the lower-level parser retain their original contract.
    assert client._parse_json_object('[1,2]', fallback={}) == [1, 2]
