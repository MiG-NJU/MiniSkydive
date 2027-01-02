"""Deterministic tests for persistent user preferences & forbidden rules (#258)."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from skydive_agent.agent.prompts import build_system_prompt
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.api.server import create_app
from skydive_agent.config import AppConfig, ContextConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.context.memory import SharedKVCacheMemory32K
from skydive_agent.context.user_rules import UserRulesStore, parse_rule_command


def test_parse_rule_command_explicit_only():
    cmd = parse_rule_command("记住：以后不要直接操作微信")
    assert cmd is not None
    assert cmd.action == "add"
    assert cmd.kind == "forbid"
    assert cmd.text == "以后不要直接操作微信"

    cmd_en = parse_rule_command("Remember: always reply in English")
    assert cmd_en is not None
    assert cmd_en.action == "add"
    assert cmd_en.kind == "preference"
    assert cmd_en.text == "always reply in English"

    cmd_del = parse_rule_command("删除规则：微信")
    assert cmd_del is not None and cmd_del.action == "delete" and cmd_del.text == "微信"

    assert parse_rule_command("清空所有规则").action == "clear"
    assert parse_rule_command("查看所有规则").action == "list"

    # Ordinary user commands must never be hijacked as rule commands.
    for normal in (
        "打开微信发消息给张三",
        "帮我记住这个页面上的数字然后填进去",
        "Click the Remember me checkbox",
        "不要点取消按钮，点确定",
    ):
        assert parse_rule_command(normal) is None


def test_user_rules_store_crud_dedup_secrets_and_restart(tmp_path: Path):
    rules_file = tmp_path / "user_rules.json"
    store = UserRulesStore(rules_file)

    r1, created1 = store.add_rule("以后不要直接操作微信")
    assert created1 is True
    assert r1.kind == "forbid"

    # Idempotent deduplication on identical rule text.
    r1_dup, created_dup = store.add_rule("以后不要直接操作微信。")
    assert created_dup is False
    assert r1_dup.id == r1.id
    assert len(store.list_rules()) == 1

    r2, created2 = store.add_rule("Prefer concise Chinese replies")
    assert created2 is True
    assert r2.kind == "preference"

    # Rejects secrets/credentials.
    for secret in (
        "My password=hunter2-secret",
        "Use sk-proj-1234567890abcdef",
        "Authorization: Bearer abcdefghijklmnop",
        "密码：12345678",
    ):
        with pytest.raises(ValueError, match="secret|credential"):
            store.add_rule(secret)

    # Reload from disk (simulated restart).
    reloaded = UserRulesStore(rules_file)
    assert [r.text for r in reloaded.list_rules()] == [
        "以后不要直接操作微信。",
        "Prefer concise Chinese replies",
    ]

    # Update and delete.
    updated = reloaded.update_rule(r2.id, text="Never open Telegram", kind="forbid")
    assert updated is not None and updated.kind == "forbid"
    assert reloaded.delete_rule(r1.id) is True
    assert len(UserRulesStore(rules_file).list_rules()) == 1

    # Corrupt file degrades safely without crashing startup.
    rules_file.write_text("{corrupt json", encoding="utf-8")
    assert UserRulesStore(rules_file).list_rules() == []


def test_rules_survive_repeated_hysteresis_compactions_without_duplication(tmp_path: Path):
    store = UserRulesStore(tmp_path / "user_rules.json")
    store.add_rule("以后不要直接操作微信")
    store.add_rule("回复尽量简短")

    cfg = ContextConfig(max_tokens=4096, reserve_output_tokens=512, evict_high_ratio=0.70, evict_target_ratio=0.45)
    sys_prompt = build_system_prompt("windows", user_rules_block=store.format_for_system_prompt())
    mem = SharedKVCacheMemory32K(sys_prompt, cfg)
    initial_epoch = mem.prefix_epoch

    # Push enough turns to trigger at least two hysteresis compactions.
    evictions = 0
    for i in range(40):
        evicted = mem.append_user(f"Step {i}: " + ("checking window state " * 20))
        if evicted:
            evictions += 1
        mem.append_assistant(f'say "step {i} ok"\ndone "ok"')

    assert evictions >= 2
    msgs = mem.messages()
    msg0 = msgs[0]["content"]
    assert msg0.count("以后不要直接操作微信") == 1
    assert msg0.count("回复尽量简短") == 1
    # Unchanged rules never bump prefix_epoch when re-applied.
    epoch_before = mem.prefix_epoch
    assert mem.set_system_prompt(build_system_prompt("windows", user_rules_block=store.format_for_system_prompt())) is False
    assert mem.prefix_epoch == epoch_before

    # Deleting a rule updates Message 0 immediately and removes it cleanly.
    store.delete_by_query("微信")
    assert mem.set_system_prompt(build_system_prompt("windows", user_rules_block=store.format_for_system_prompt())) is True
    assert "以后不要直接操作微信" not in mem.messages()[0]["content"]
    assert "回复尽量简短" in mem.messages()[0]["content"]


def test_runtime_voice_rule_command_and_api_crud(tmp_path: Path):
    cfg = AppConfig()
    cfg.agent.dry_run = True
    cfg.context.runs_dir = str(tmp_path / "runs")
    cfg.context.persistent_desktop_memory = False
    cfg.context.restore_recent_memory = False

    class _NoCallLLM:
        async def stream_fast(self, *args, **kwargs):
            raise AssertionError("Rule management commands should not call the LLM")

        async def call_reflect(self, *args, **kwargs):
            raise AssertionError("Rule management commands should not call the LLM")

    rt = SkyDiveRuntime(
        cfg,
        llm=_NoCallLLM(),
        history=HistoryStore(cfg.context.runs_dir, session_id="test_rules"),
    )

    # 1. Explicit voice/text rule addition updates Message 0 with zero LLM calls.
    res = asyncio.run(rt.submit_text("记住：以后不要直接操作微信", source="voice"))
    assert res["status"] == "completed"
    assert res["rule_command"] == "add"
    assert res["created"] is True
    assert "以后不要直接操作微信" in rt.memory.system_prompt

    # Secret rule is rejected cleanly.
    bad = asyncio.run(rt.submit_text("Remember: api_key=sk-1234567890abcdef", source="text"))
    assert bad["status"] == "rejected"

    # 2. Restarting runtime reloads persisted rules automatically into Message 0.
    rt2 = SkyDiveRuntime(
        cfg,
        llm=_NoCallLLM(),
        history=HistoryStore(cfg.context.runs_dir, session_id="test_rules_2"),
    )
    assert "以后不要直接操作微信" in rt2.memory.system_prompt

    # 3. REST API CRUD under LocalOriginGuard refreshes Message 0 across sessions.
    app = create_app(runtime=rt2)
    with TestClient(app) as client:
        r_list = client.get("/v1/rules")
        assert r_list.status_code == 200
        assert len(r_list.json()["rules"]) == 1

        r_add = client.post("/v1/rules", json={"text": "Always keep replies concise"})
        assert r_add.status_code == 201
        rid = r_add.json()["rule"]["id"]
        assert "Always keep replies concise" in rt2.memory.system_prompt

        r_patch = client.patch(f"/v1/rules/{rid}", json={"text": "Never delete local files", "kind": "forbid"})
        assert r_patch.status_code == 200
        assert "Never delete local files" in rt2.memory.system_prompt
        assert "Always keep replies concise" not in rt2.memory.system_prompt

        r_del = client.delete(f"/v1/rules/{rid}")
        assert r_del.status_code == 200
        assert "Never delete local files" not in rt2.memory.system_prompt

        r_clear = client.delete("/v1/rules")
        assert r_clear.status_code == 200
        assert r_clear.json()["cleared"] == 1
        assert "以后不要直接操作微信" not in rt2.memory.system_prompt


def test_rule_command_preserves_active_task_and_cancels_prefill(tmp_path: Path):
    async def run():
        cfg = AppConfig()
        cfg.context.runs_dir = str(tmp_path / "runs")
        cfg.context.persistent_desktop_memory = False
        cfg.context.restore_recent_memory = False
        rt = SkyDiveRuntime(cfg, llm=object(), history=HistoryStore(cfg.context.runs_dir))
        active_started = asyncio.Event()
        prefill_started = asyncio.Event()
        release = asyncio.Event()

        async def active():
            active_started.set()
            await release.wait()

        async def prefill():
            prefill_started.set()
            await release.wait()

        active_task = rt._active_task = asyncio.create_task(active())
        prefill_task = rt._prefill_task = asyncio.create_task(prefill())
        await active_started.wait()
        await prefill_started.wait()
        try:
            # Rule handling must use the same transition lock as ordinary input.
            async with rt._task_lock:
                command = asyncio.create_task(rt.submit_text("Remember: keep replies concise"))
                await asyncio.sleep(0)
                assert not command.done()
                assert not prefill_task.done()
            result = await command
            assert result["rule_command"] == "add"
            assert prefill_task.cancelled()
            assert rt._prefill_task is None
            assert rt._active_task is active_task
            assert not active_task.done()
            assert "keep replies concise" in rt.memory.system_prompt
        finally:
            release.set()
            await asyncio.gather(active_task, prefill_task, return_exceptions=True)
            await rt.aclose()

    asyncio.run(asyncio.wait_for(run(), 5))
