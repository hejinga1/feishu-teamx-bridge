import json

import pytest

from app.connectors.feishu import parse_event
from app.connectors.feishu_callback import FeishuCallbackError, decode_callback, verify_signature
from app.crypto import SecretBox
from app.schemas import validate_base_url
from tests.conftest import ENCRYPT_KEY, event_payload, signed_headers


def test_secret_box_roundtrip(settings):
    box = SecretBox(settings)
    encrypted = box.encrypt("super-secret")
    assert encrypted != "super-secret"
    assert "super-secret" not in encrypted
    assert box.decrypt(encrypted) == "super-secret"


def test_signature_and_callback_v2(settings):
    body = json.dumps(event_payload(), ensure_ascii=False).encode()
    headers = signed_headers(body)
    verify_signature(headers["X-Lark-Request-Timestamp"], headers["X-Lark-Request-Nonce"], ENCRYPT_KEY, body, headers["X-Lark-Signature"])
    payload = decode_callback(body, ENCRYPT_KEY)
    assert payload["type"] == "im.message.receive_v1"
    with pytest.raises(FeishuCallbackError):
        verify_signature(headers["X-Lark-Request-Timestamp"], headers["X-Lark-Request-Nonce"], ENCRYPT_KEY, body + b" ", headers["X-Lark-Signature"])


def test_parse_group_mention_and_post_files():
    event = event_payload(text="@_user_1 请读取附件")
    event["event"]["message"]["mentions"] = [{"key": "@_user_1", "name": "机器人", "id": {"open_id": "ou_bot"}}]
    parsed = parse_event(event)
    assert parsed.text == "@机器人 请读取附件"
    assert parsed.mentions[0]["open_id"] == "ou_bot"


def test_parse_file_and_post():
    parsed = parse_event(event_payload(file_key="file_1", filename="model.step"))
    assert parsed.files == [{"file_key": "file_1", "filename": "model.step", "resource_type": "file"}]
    post = event_payload()
    post["event"]["message"]["message_type"] = "post"
    post["event"]["message"]["content"] = json.dumps({"title": "任务", "content": [[{"tag": "text", "text": "请计算"}, {"tag": "img", "image_key": "img_1"}]]})
    parsed_post = parse_event(post)
    assert "请计算" in parsed_post.text
    assert parsed_post.files[0]["file_key"] == "img_1"


def test_url_validation():
    assert validate_base_url("https://teamx.example.com/") == "https://teamx.example.com"
    assert validate_base_url("http://localhost:8080") == "http://localhost:8080"
    for invalid in ("ftp://example.com", "http://teamx.example.com", "https://user:pass@example.com", "https://example.com?x=1", "not-a-url"):
        with pytest.raises(ValueError):
            validate_base_url(invalid)
