# -*- coding: utf-8 -*-
"""Tests for PM direct multimodal image passthrough and Groq Qwen TPM compaction on media prompts."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import assistant
import gemini_client as gc
import media_tools
import vision


@pytest.mark.asyncio
async def test_prepare_direct_pm_image_urls_roundtrip(tmp_path):
    p1 = tmp_path / "rim1.jpg"
    p2 = tmp_path / "rim2.jpg"
    p1.write_bytes(b"img1")
    p2.write_bytes(b"img2")
    raw_jpg = b"\xff\xd8\xff\xe0FAKEJPEG"

    with (
        patch.object(
            media_tools,
            "prepare_image_for_analysis",
            new=AsyncMock(side_effect=[(raw_jpg, None), (None, "corrupt_file")]),
        ),
    ):
        urls = await assistant._prepare_direct_pm_image_urls([str(p1), str(p2), str(tmp_path / "missing.jpg")])

    assert len(urls) == 1
    assert urls[0].startswith("data:image/jpeg;base64,")
    assert base64.b64decode(urls[0].split(",", 1)[1]) == raw_jpg


@pytest.mark.asyncio
async def test_prepare_direct_pm_image_urls_respects_budget(tmp_path):
    p1 = tmp_path / "big.jpg"
    p1.write_bytes(b"big")
    big_bytes = b"\xff\xd8" + (b"A" * 5000)
    small_bytes = b"\xff\xd8" + (b"B" * 100)

    with (
        patch.object(vision, "VISION_MAX_TOTAL_RAW_BYTES", 1000),
        patch.object(media_tools, "prepare_image_for_analysis", new=AsyncMock(return_value=(big_bytes, None))),
        patch.object(vision, "_fit_images_to_budget_sync", return_value=([small_bytes], True)) as mock_fit,
    ):
        urls = await assistant._prepare_direct_pm_image_urls([str(p1)])

    mock_fit.assert_called_once()
    assert base64.b64decode(urls[0].split(",", 1)[1]) == small_bytes


def test_qwen_compacts_or_skips_oversized_prompt_even_with_image_urls(monkeypatch):
    """Qwen on Groq receives text-only inside gemini_client.generate_text, so image_urls must NOT bypass TPM compaction."""
    monkeypatch.setattr(
        gc,
        "cascade_for_context",
        lambda ctx, prompt=None: [("qwen/qwen3.8-27b", "groq")],
    )
    monkeypatch.setattr(gc, "active_models", lambda c: list(c))
    monkeypatch.setattr(gc, "provider_pool", lambda p: ["gsk_test_key_12345"])
    monkeypatch.setattr(gc, "available_keys", lambda p, ks, model_name=None: (list(ks), [], 0))

    seen_calls = []

    def fake_compactor(text, target_tokens=6000, model_name=""):
        seen_calls.append((len(text), target_tokens, model_name))
        return "short compacted prompt"

    fake_resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="OK clinical answer"), finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )

    class FakeCompletions:
        def create(self, **kwargs):
            # Ensure raw image_urls are NOT sent to Groq Qwen
            user_content = kwargs["messages"][-1]["content"]
            assert isinstance(user_content, str), "Groq Qwen must receive adapted text-only content"
            return fake_resp

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))

    huge_prompt = ("Клинический контекст ортопедии. " * 2000) + "\nВопрос врача: оцени валики."
    with (
        patch.object(gc, "_compact_prompt_for_groq", side_effect=fake_compactor),
        patch.object(gc, "get_openai_client", return_value=fake_client),
    ):
        resp = gc.generate_text(
            huge_prompt,
            status_context={
                "kind": "pm_chat",
                "has_media": True,
                "image_urls": ["data:image/jpeg;base64,/9j/4AAQ"],
                "media_description": "Восковые валики в окклюзии",
            },
            timeout=30.0,
        )

    assert resp is not None and "OK" in resp.text
    assert len(seen_calls) == 1
    assert seen_calls[0][1] == 6000
