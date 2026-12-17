"""Feishu callback verification and optional AES-CBC payload decryption.

The signing contract was checked against lark-oapi 1.9.0's
`EventDispatcherHandler._verify_sign`: SHA-256(timestamp + nonce + key + body),
compared as lowercase hex. Encrypted payloads follow AESCipher: SHA256(key) as
AES key, first 16 ciphertext bytes as IV, CBC + PKCS#7.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


class FeishuCallbackError(ValueError):
    pass


def verify_signature(
    timestamp: str | None, nonce: str | None, encrypt_key: str,
    body: bytes, supplied_signature: str | None,
) -> None:
    if not timestamp or not nonce or not encrypt_key or not supplied_signature:
        raise FeishuCallbackError("缺少飞书验签参数")
    try:
        if abs(time.time() - int(timestamp)) > 300:
            raise FeishuCallbackError("请求时间戳过期")
    except ValueError as exc:
        raise FeishuCallbackError("请求时间戳无效") from exc
    expected = hashlib.sha256(
        timestamp.encode("utf-8") + nonce.encode("utf-8") + encrypt_key.encode("utf-8") + body
    ).hexdigest()
    if not hmac.compare_digest(expected, supplied_signature.lower()):
        raise FeishuCallbackError("飞书签名无效")


def decrypt_payload(encrypted: str, encrypt_key: str) -> str:
    try:
        raw = base64.b64decode(encrypted, validate=True)
        if len(raw) < 32 or len(raw) % 16:
            raise ValueError("invalid ciphertext length")
        iv, ciphertext = raw[:16], raw[16:]
        cipher = Cipher(algorithms.AES(hashlib.sha256(encrypt_key.encode()).digest()), modes.CBC(iv))
        decryptor = cipher.decryptor()
        padded = decryptor.update(ciphertext) + decryptor.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        plaintext = unpadder.update(padded) + unpadder.finalize()
        return plaintext.decode("utf-8")
    except Exception as exc:
        raise FeishuCallbackError("飞书加密事件解密失败") from exc


def decode_callback(body: bytes, encrypt_key: str) -> dict[str, Any]:
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise FeishuCallbackError("请求体必须是 JSON") from exc
    if not isinstance(payload, dict):
        raise FeishuCallbackError("请求体必须是 JSON 对象")
    if payload.get("encrypt"):
        if not encrypt_key:
            raise FeishuCallbackError("收到加密事件，但未配置 Encrypt Key")
        payload = json.loads(decrypt_payload(payload["encrypt"], encrypt_key))
    # Normalize v2 event envelope to the internal v1-like event shape.
    header = payload.get("header")
    if isinstance(header, dict) and header.get("event_type"):
        event = payload.get("event") or {}
        message = event.get("message") or {}
        payload = {
            "type": header["event_type"],
            "event_id": header.get("event_id"),
            "token": header.get("token"),
            "event": {
                "sender": event.get("sender"),
                "message": {
                    "message_id": message.get("message_id"),
                    "root_id": message.get("root_id"),
                    "parent_id": message.get("parent_id"),
                    "create_time": message.get("create_time"),
                    "chat_id": message.get("chat_id"),
                    "chat_type": message.get("chat_type"),
                    "message_type": message.get("message_type"),
                    "content": message.get("content"),
                    "mentions": message.get("mentions"),
                },
            },
        }
    return payload
