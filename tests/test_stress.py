"""
Stress and robustness tests for the onboarding agent.

Covers:
  - parse_thought fuzzing, edge cases, and throughput
  - tool edge cases (missing data, bad types, load)
  - data schema / referential integrity checks
  - ReAct loop behavior with a mocked LLM (complete, recover, max-steps,
    parse error, ask_human, cache resume)
  - CLI behavior (dry run, no args, bad flags)
  - concurrent tool invocation

Run:
  .venv/Scripts/python.exe -m pytest tests -v
"""

import io
import os
import sys
import json
import time
import random
import string
import types
import contextlib
import subprocess
import threading

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

import agent  # noqa: E402


# ── fixtures ──────────────────────────────────────────────────────

@pytest.fixture
def isolated_cache(tmp_path, monkeypatch):
    """Point the session cache at a throwaway file and restore after."""
    monkeypatch.setattr(agent, 'CACHE_PATH', str(tmp_path / 'session_cache.json'))
    yield tmp_path


def silent_stdout():
    return contextlib.redirect_stdout(io.StringIO())


def make_fake_llm(script):
    """Return a call_llm stub that replays `script`, recording prompts."""
    calls = []
    def fake(prompt):
        calls.append(prompt)
        return script[min(len(calls) - 1, len(script) - 1)]
    fake.calls = calls
    return fake


# ── A. parse_thought ──────────────────────────────────────────────

def test_parse_normal_call_tool():
    r = agent.parse_thought(
        "THOUGHT: first step\n"
        "ACTION: call_tool\n"
        "TOOL: get_employee_profile\n"
        "INPUT: {\"employee_id\": \"EMP-2026-0849\"}"
    )
    assert r['type'] == 'call_tool'
    assert r['tool'] == 'get_employee_profile'
    assert r['input'] == {"employee_id": "EMP-2026-0849"}
    assert r['thought']


def test_parse_multiline_json_input():
    r = agent.parse_thought(
        "THOUGHT: build args\n"
        "ACTION: call_tool\n"
        "TOOL: provision_access\n"
        "INPUT: {\n"
        "  \"employee_id\": \"EMP-2026-0849\",\n"
        "  \"access_profile\": {\"github\": \"platform-team\"}\n"
        "}"
    )
    assert r['type'] == 'call_tool'
    assert r['input']['employee_id'] == 'EMP-2026-0849'


def test_parse_broken_json_input_falls_back_to_raw():
    r = agent.parse_thought(
        "ACTION: call_tool\nTOOL: x\nINPUT: {bad json"
    )
    assert r['type'] == 'call_tool'
    assert r['input'] == {"raw": "{bad json"}


def test_parse_case_insensitive():
    r = agent.parse_thought(
        "thought: lowercase labels\n"
        "action: call_tool\n"
        "tool: send_notification\n"
        "input: {\"recipient\": \"a@b.c\"}"
    )
    assert r['type'] == 'call_tool'
    assert r['tool'] == 'send_notification'


def test_parse_ask_human():
    r = agent.parse_thought("ACTION: ask_human\nQUESTION: proceed?")
    assert r['type'] == 'ask_human'
    assert r['question'] == 'proceed?'


def test_parse_ask_human_default_question():
    r = agent.parse_thought("ACTION: ask_human")
    assert r['type'] == 'ask_human'
    assert r['question'] == 'Please confirm to proceed'


def test_parse_complete():
    r = agent.parse_thought("THOUGHT: done\nACTION: complete\nSUMMARY: all good")
    assert r['type'] == 'complete'
    assert r['summary'] == 'all good'


def test_parse_complete_default_summary():
    r = agent.parse_thought("ACTION: complete")
    assert r['type'] == 'complete'
    assert r['summary'] == 'Done'


def test_parse_garbage_is_unknown():
    r = agent.parse_thought("hello world this is not an action block")
    assert r['type'] == 'unknown'
    assert 'hello world' in r['raw']


def test_parse_empty_is_unknown():
    assert agent.parse_thought('')['type'] == 'unknown'
    assert agent.parse_thought('   \n  ')['type'] == 'unknown'


def test_parse_missing_action_is_unknown():
    r = agent.parse_thought("TOOL: x\nINPUT: {}")
    assert r['type'] == 'unknown'


def test_parse_prefix_substring_no_longer_matches():
    # Regression: action matching is exact. 'complete_now' / 'call_tool_please'
    # must not be silently treated as valid actions.
    assert agent.parse_thought("ACTION: complete_now")['type'] == 'unknown'
    assert agent.parse_thought("ACTION: complete_dance")['type'] == 'unknown'
    assert agent.parse_thought("ACTION: call_tool_please")['type'] == 'unknown'
    assert agent.parse_thought("ACTION: ask_human_please")['type'] == 'unknown'


def test_parse_extra_prose_before_block_is_ignored():
    r = agent.parse_thought(
        "Let me start.\nACTION: complete\nSUMMARY: ok"
    )
    assert r['type'] == 'complete'
    assert r['summary'] == 'ok'


FUZZ_CHARSET = (
    string.ascii_letters + string.digits + ' \t\n:{}[],"-_=<>()!@#$%^&*'
    + 'ACTIONTOOLINPUTQUESTIONSUMMARYTHOUGHT'
)


def test_fuzz_parser_never_raises():
    rng = random.Random(42)
    seeds = [
        "ACTION: complete", "ACTION: ask_human", "TOOL: x\nINPUT: {}",
        "ACTION: call_tool\nTOOL: y\nINPUT: {\"a\": 1}", "",
        "THOUGHT: \nACTION: \n", "{}{}{", "\x00\x01\x02",
    ]
    for _ in range(3000):
        if seeds and rng.random() < 0.3:
            s = seeds[rng.randrange(len(seeds))]
        else:
            s = ''.join(rng.choice(FUZZ_CHARSET) for _ in range(rng.randint(0, 300)))
        result = agent.parse_thought(s)
        assert isinstance(result, dict)
        assert 'type' in result
        assert result['type'] in ('call_tool', 'ask_human', 'complete', 'unknown')


def test_soak_parse_throughput():
    blob = (
        "THOUGHT: need profile\n"
        "ACTION: call_tool\n"
        "TOOL: get_employee_profile\n"
        "INPUT: {\"employee_id\": \"EMP-2026-0849\"}"
    )
    t0 = time.perf_counter()
    for _ in range(5000):
        assert agent.parse_thought(blob)['type'] == 'call_tool'
    elapsed = time.perf_counter() - t0
    print(f"\n5000 parses in {elapsed:.2f}s ({5000 / elapsed:.0f}/s)")


# ── B. tool edge cases ────────────────────────────────────────────

def test_get_profile_ok():
    p = agent.get_employee_profile('EMP-2026-0849')
    assert p['name'] == 'Arjun Reddy'
    assert p['access_profile']['github'] == 'platform-team'


def test_get_profile_missing_raises():
    for eid in ('', 'not-an-id', 'EMP-2026-0000', 'EMP-2099-0001', 'कर्मचारी'):
        with pytest.raises(ValueError):
            agent.get_employee_profile(eid)


def test_get_profile_corrupt_json(tmp_path, monkeypatch):
    bad = tmp_path / 'employees.json'
    bad.write_text('{ definitely not valid json ')
    monkeypatch.setattr(agent, 'EMPLOYEES_DB', str(bad))
    with pytest.raises(json.JSONDecodeError):
        agent.get_employee_profile('EMP-1')


def test_get_profile_missing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, 'EMPLOYEES_DB', str(tmp_path / 'nope.json'))
    with pytest.raises(FileNotFoundError):
        agent.get_employee_profile('EMP-1')


def test_compliance_ok():
    r = agent.check_compliance_status('EMP-2026-0849')
    assert r['overall_status'] == 'CLEARED'


def test_compliance_unknown_returns_pending():
    r = agent.check_compliance_status('UNKNOWN-ID')
    assert r['overall_status'] == 'PENDING'
    assert r['code_of_conduct'] == 'PENDING'


def test_compliance_corrupt_json(tmp_path, monkeypatch):
    bad = tmp_path / 'compliance.json'
    bad.write_text('{ not json')
    monkeypatch.setattr(agent, 'COMPLIANCE_DB', str(bad))
    with pytest.raises(json.JSONDecodeError):
        agent.check_compliance_status('EMP-1')


def test_provision_missing_keys_defaults(capsys):
    r = agent.provision_access('EMP-X', {})
    assert r['status'] == 'SUCCESS'
    assert r['provisioned']['github'] is None
    assert r['provisioned']['slack_channels'] == []


def test_provision_not_a_dict_raises(capsys):
    with pytest.raises(AttributeError):
        agent.provision_access('EMP-X', ['not', 'a', 'dict'])


def test_provision_load_500(capsys):
    profile = {
        "github": "t", "jira": "j", "confluence": "c",
        "slack_channels": ["a", "b"],
    }
    t0 = time.perf_counter()
    for i in range(500):
        assert agent.provision_access(f"EMP-{i}", profile)['status'] == 'SUCCESS'
    elapsed = time.perf_counter() - t0
    print(f"\n500 provision_access calls in {elapsed:.2f}s ({500 / elapsed:.0f}/s)")


def test_send_notification_empty_body(capsys):
    r = agent.send_notification('a@b.c', 'email', 'subj', '')
    assert r['status'] == 'SUCCESS'


def test_send_notification_none_channel_raises(capsys):
    with pytest.raises(AttributeError):
        agent.send_notification('a@b.c', None, 's', 'b')


def test_send_notification_load_500(capsys):
    t0 = time.perf_counter()
    for i in range(500):
        assert agent.send_notification(
            f"e{i}@m.com", "email", "s", "b"
        )['status'] == 'SUCCESS'
    elapsed = time.perf_counter() - t0
    print(f"\n500 send_notification calls in {elapsed:.2f}s ({500 / elapsed:.0f}/s)")


# ── C. data schema / integrity ────────────────────────────────────

def test_employees_have_required_fields():
    with open(agent.EMPLOYEES_DB) as f:
        db = json.load(f)
    assert db, "employees db is empty"
    required = ('employee_id', 'name', 'email', 'role', 'level',
                'department')
    for eid, rec in db.items():
        assert rec['employee_id'] == eid, f"key mismatch for {eid}"
        for field in required:
            assert rec.get(field), f"{eid} missing required field: {field}"
        # manager fields must exist, but org heads legitimately have none
        assert 'manager_id' in rec, f"{eid} missing manager_id key"
        assert 'manager_name' in rec, f"{eid} missing manager_name key"


def test_compliance_statuses_valid():
    with open(agent.COMPLIANCE_DB) as f:
        db = json.load(f)
    assert db, "compliance db is empty"
    for eid, rec in db.items():
        assert rec['employee_id'] == eid
        assert rec['overall_status'] in ('PENDING', 'CLEARED')
        for k in ('code_of_conduct', 'data_handling_policy',
                  'security_guidelines', 'posh_training'):
            assert rec[k] in ('PENDING', 'CLEARED')


def test_new_employee_0849_is_cleared():
    with open(agent.COMPLIANCE_DB) as f:
        comp = json.load(f)
    with open(agent.EMPLOYEES_DB) as f:
        emp = json.load(f)
    assert 'EMP-2026-0849' in emp
    assert comp['EMP-2026-0849']['overall_status'] == 'CLEARED'
    for k in ('code_of_conduct', 'data_handling_policy',
              'security_guidelines', 'posh_training'):
        assert comp['EMP-2026-0849'][k] == 'CLEARED'


def test_manager_references_resolve():
    """Every non-empty manager_id must resolve to a record in the DB."""
    with open(agent.EMPLOYEES_DB) as f:
        db = json.load(f)
    missing = sorted({
        r['manager_id'] for r in db.values()
        if r.get('manager_id') and r['manager_id'] not in db
    })
    assert not missing, f"Managers referenced but absent: {missing}"


def test_soak_json_load_throughput():
    t0 = time.perf_counter()
    with open(agent.EMPLOYEES_DB) as f:
        for _ in range(1000):
            f.seek(0)
            json.load(f)
    elapsed = time.perf_counter() - t0
    print(f"\n1000 employees.json loads in {elapsed:.2f}s ({1000 / elapsed:.0f}/s)")


# ── D. ReAct loop with mocked LLM ────────────────────────────────

def test_loop_immediate_complete(isolated_cache, monkeypatch, capsys):
    fake = make_fake_llm([
        "THOUGHT: nothing to do\nACTION: complete\nSUMMARY: done already",
    ])
    monkeypatch.setattr(agent, 'call_llm', fake)
    result = agent.run_agent('EMP-2026-0849', 'sys prompt')
    assert result['status'] == 'COMPLETE'
    assert result['steps'] == 1
    assert result['summary'] == 'done already'


def test_loop_tool_then_complete(isolated_cache, monkeypatch, capsys):
    fake = make_fake_llm([
        "THOUGHT: fetch\nACTION: call_tool\nTOOL: get_employee_profile\n"
        "INPUT: {\"employee_id\": \"EMP-2026-0849\"}",
        "THOUGHT: ok\nACTION: complete\nSUMMARY: onboarded",
    ])
    monkeypatch.setattr(agent, 'call_llm', fake)
    result = agent.run_agent('EMP-2026-0849', 'sys prompt')
    assert result['status'] == 'COMPLETE'
    assert result['steps'] == 2
    assert result['history'][0]['tool'] == 'get_employee_profile'
    assert result['history'][0]['observation']['name'] == 'Arjun Reddy'


def test_loop_unknown_tool_recovers(isolated_cache, monkeypatch, capsys):
    fake = make_fake_llm([
        "THOUGHT: oops\nACTION: call_tool\nTOOL: bogus_tool\nINPUT: {}",
        "THOUGHT: recover\nACTION: complete\nSUMMARY: survived",
    ])
    monkeypatch.setattr(agent, 'call_llm', fake)
    result = agent.run_agent('EMP-2026-0849', 'sys prompt')
    assert result['status'] == 'COMPLETE'
    assert 'Unknown tool' in result['history'][0]['observation']['error']


def test_loop_tool_exception_escalates(isolated_cache, monkeypatch, capsys):
    # A tool given bad argument types retries MAX_TOOL_RETRIES times, then
    # escalates to the manager and stops (rule 2).
    monkeypatch.setattr(agent, 'TOOL_RETRY_BACKOFF_SECONDS', 0)
    fake = make_fake_llm([
        "THOUGHT: bad args\nACTION: call_tool\nTOOL: provision_access\n"
        "INPUT: [\"not\", \"a\", \"dict\"]",
    ])
    monkeypatch.setattr(agent, 'call_llm', fake)
    result = agent.run_agent('EMP-2026-0849', 'sys prompt')
    assert result['status'] == 'ESCALATED'
    assert 'error' in result['history'][0]['observation']


def test_loop_list_input_escalates(isolated_cache, monkeypatch, capsys):
    # INPUT given as a JSON array is passed positionally; if the tool cannot
    # handle it, the failure retries and then escalates (rule 2).
    monkeypatch.setattr(agent, 'TOOL_RETRY_BACKOFF_SECONDS', 0)
    fake = make_fake_llm([
        "THOUGHT: list\nACTION: call_tool\nTOOL: get_employee_profile\n"
        "INPUT: [\"EMP-2026-0849\"]",
    ])
    monkeypatch.setattr(agent, 'call_llm', fake)
    result = agent.run_agent('EMP-2026-0849', 'sys prompt')
    assert result['status'] == 'ESCALATED'
    assert 'error' in result['history'][0]['observation']


def test_loop_retries_then_succeeds(isolated_cache, monkeypatch, capsys):
    # A tool that fails on the first two attempts but succeeds on the third
    # must be retried (rule 2) and the run completes.
    monkeypatch.setattr(agent, 'TOOL_RETRY_BACKOFF_SECONDS', 0)
    counter = {'n': 0}
    def flaky(**kw):
        counter['n'] += 1
        if counter['n'] < 3:
            raise RuntimeError('flaky failure')
        return {"status": "OK"}
    monkeypatch.setitem(agent.TOOLS, 'flaky_tool', flaky)
    script = [
        "THOUGHT: retry\nACTION: call_tool\nTOOL: flaky_tool\nINPUT: {}",
        "THOUGHT: done\nACTION: complete\nSUMMARY: worked",
    ]
    fake = make_fake_llm(script)
    monkeypatch.setattr(agent, 'call_llm', fake)
    result = agent.run_agent('EMP-2026-0849', 'sys prompt')
    assert result['status'] == 'COMPLETE'
    assert counter['n'] == 3
    assert result['history'][0]['observation'] == {"status": "OK"}


def test_loop_escalates_after_all_retries(isolated_cache, monkeypatch, capsys):
    # A tool that always fails retries MAX_TOOL_RETRIES times, then the run
    # stops with status ESCALATED.
    monkeypatch.setattr(agent, 'TOOL_RETRY_BACKOFF_SECONDS', 0)
    counter = {'n': 0}
    def always_fail(**kw):
        counter['n'] += 1
        raise RuntimeError('permanent failure')
    monkeypatch.setitem(agent.TOOLS, 'bad_tool', always_fail)
    fake = make_fake_llm([
        "THOUGHT: try\nACTION: call_tool\nTOOL: bad_tool\nINPUT: {}",
    ])
    monkeypatch.setattr(agent, 'call_llm', fake)
    result = agent.run_agent('EMP-2026-0849', 'sys prompt')
    assert result['status'] == 'ESCALATED'
    assert result['steps'] == 1
    assert counter['n'] == agent.MAX_TOOL_RETRIES == 3
    assert 'escalat' in result['summary'].lower()


def test_escalation_notifies_actual_manager(isolated_cache, monkeypatch, capsys):
    # Escalation emails go to the employee's manager email (no PII in body).
    monkeypatch.setattr(agent, 'TOOL_RETRY_BACKOFF_SECONDS', 0)
    sent = []
    def recording_notification(recipient, channel, subject, body):
        sent.append((recipient, channel, subject, body))
        return {"status": "SUCCESS"}
    monkeypatch.setitem(agent.TOOLS, 'send_notification', recording_notification)
    def always_fail(**kw):
        raise RuntimeError('boom')
    monkeypatch.setitem(agent.TOOLS, 'bad_tool', always_fail)
    fake = make_fake_llm([
        "THOUGHT: try\nACTION: call_tool\nTOOL: bad_tool\nINPUT: {}",
    ])
    monkeypatch.setattr(agent, 'call_llm', fake)
    result = agent.run_agent('EMP-2026-0849', 'sys prompt')
    assert result['status'] == 'ESCALATED'
    assert sent, "no escalation notification sent"
    assert sent[0][0] == 'vikram.nair@meridian.com'
    body = sent[0][2] + ' ' + sent[0][3]
    assert 'EMP-2026-0849' in body
    assert 'arjun.reddy@meridian.com' not in body  # no PII (email)


def test_escalation_unknown_employee_uses_fallback(isolated_cache, monkeypatch, capsys):
    monkeypatch.setattr(agent, 'TOOL_RETRY_BACKOFF_SECONDS', 0)
    sent = []
    def recording_notification(recipient, channel, subject, body):
        sent.append(recipient)
        return {"status": "SUCCESS"}
    monkeypatch.setitem(agent.TOOLS, 'send_notification', recording_notification)
    def always_fail(**kw):
        raise RuntimeError('boom')
    monkeypatch.setitem(agent.TOOLS, 'bad_tool', always_fail)
    fake = make_fake_llm([
        "THOUGHT: try\nACTION: call_tool\nTOOL: bad_tool\nINPUT: {}",
    ])
    monkeypatch.setattr(agent, 'call_llm', fake)
    result = agent.run_agent('NO-SUCH-EMP', 'sys prompt')
    assert result['status'] == 'ESCALATED'
    assert sent == ['managers@meridian.com']


def test_loop_max_steps_reached(isolated_cache, monkeypatch, capsys):
    fake = make_fake_llm([
        "THOUGHT: again\nACTION: call_tool\nTOOL: get_employee_profile\n"
        "INPUT: {\"employee_id\": \"EMP-2026-0849\"}",
    ])
    monkeypatch.setattr(agent, 'call_llm', fake)
    result = agent.run_agent('EMP-2026-0849', 'sys prompt', max_steps=3)
    assert result['status'] == 'MAX_STEPS_REACHED'
    assert result['steps'] == 3
    assert len(result['history']) == 3


def test_loop_parse_error(isolated_cache, monkeypatch, capsys):
    fake = make_fake_llm(["ACTION: dance the tango"])
    monkeypatch.setattr(agent, 'call_llm', fake)
    result = agent.run_agent('EMP-2026-0849', 'sys prompt')
    assert result['status'] == 'PARSE_ERROR'
    assert 'dance' in result['raw']


def test_redact_pii_masks_sensitive_keys():
    data = {
        'name': 'Priya Sharma', 'email': 'priya.sharma@meridian.com',
        'recipient': 'priya.sharma@meridian.com', 'manager_name': 'Vikram Nair',
        'role': 'Software Engineer', 'level': 'L4',
        'access_profile': {'github': 'platform-team'},
        'items': ['a', 'b'],
    }
    red = agent.redact_pii(data)
    assert red['name'] == '[REDACTED]'
    assert red['email'] == '[REDACTED]'
    assert red['recipient'] == '[REDACTED]'
    assert red['manager_name'] == '[REDACTED]'
    assert red['role'] == 'Software Engineer'
    assert red['access_profile']['github'] == 'platform-team'
    assert red['items'] == ['a', 'b']
    assert data['email'] == 'priya.sharma@meridian.com'  # original untouched


def test_console_log_redacts_pii(isolated_cache, monkeypatch, capsys):
    # Rule 4: employee email/name must never appear in console logs, even
    # though the model prompt and tool results still contain them.
    fake = make_fake_llm([
        "THOUGHT: fetch\nACTION: call_tool\nTOOL: get_employee_profile\n"
        "INPUT: {\"employee_id\": \"EMP-2026-0849\"}",
        "THOUGHT: notify\nACTION: call_tool\nTOOL: send_notification\n"
        "INPUT: {\"recipient\": \"arjun.reddy@meridian.com\", \"channel\": \"email\", "
        "\"subject\": \"Welcome\", \"body\": \"Welcome aboard\"}",
        "THOUGHT: done\nACTION: complete\nSUMMARY: done",
    ])
    monkeypatch.setattr(agent, 'call_llm', fake)
    agent.run_agent('EMP-2026-0849', 'sys prompt')
    out = capsys.readouterr().out
    assert 'arjun.reddy@meridian.com' not in out
    assert 'Arjun Reddy' not in out
    assert 'priya.sharma@meridian.com' not in out
    assert '[REDACTED]' in out


# ── D.2 call_llm retry (transient Groq failures) ─────────────────

def _fake_groq(create_impl):
    """Build a fake groq.Groq whose chat.completions.create runs create_impl."""
    class FakeCompletions:
        def create(self, **kw):
            return create_impl()
    class FakeChat:
        completions = FakeCompletions()
    class FakeGroq:
        def __init__(self, **kw):
            pass
        chat = FakeChat()
    return FakeGroq


def test_call_llm_retries_then_succeeds(monkeypatch):
    monkeypatch.setattr(agent, 'LLM_RETRY_BACKOFF_SECONDS', 0)
    monkeypatch.setenv('GROQ_API_KEY', 'test-key')
    counter = {'n': 0}
    def create_impl():
        counter['n'] += 1
        if counter['n'] < 3:
            raise RuntimeError('rate limited')
        msg = types.SimpleNamespace(content='ACTION: complete')
        choice = types.SimpleNamespace(message=msg)
        return types.SimpleNamespace(choices=[choice])
    import groq
    monkeypatch.setattr(groq, 'Groq', _fake_groq(create_impl))
    assert agent.call_llm('prompt') == 'ACTION: complete'
    assert counter['n'] == 3


def test_call_llm_gives_up_after_retries(monkeypatch):
    monkeypatch.setattr(agent, 'LLM_RETRY_BACKOFF_SECONDS', 0)
    monkeypatch.setenv('GROQ_API_KEY', 'test-key')
    counter = {'n': 0}
    def create_impl():
        counter['n'] += 1
        raise RuntimeError('always down')
    import groq
    monkeypatch.setattr(groq, 'Groq', _fake_groq(create_impl))
    with pytest.raises(RuntimeError):
        agent.call_llm('prompt')
    assert counter['n'] == agent.LLM_MAX_RETRIES == 3


def test_call_llm_missing_key_raises(monkeypatch):
    monkeypatch.delenv('GROQ_API_KEY', raising=False)
    with pytest.raises(RuntimeError, match='GROQ_API_KEY'):
        agent.call_llm('prompt')


def test_loop_ask_human_non_interactive(isolated_cache, monkeypatch, capsys):
    monkeypatch.setattr('builtins.input', lambda *a, **k: (_ for _ in ()).throw(EOFError()))
    fake = make_fake_llm([
        "THOUGHT: need consent\nACTION: ask_human\nQUESTION: proceed?",
        "THOUGHT: granted\nACTION: complete\nSUMMARY: done",
    ])
    monkeypatch.setattr(agent, 'call_llm', fake)
    result = agent.run_agent('EMP-2026-0849', 'sys prompt')
    assert result['status'] == 'COMPLETE'
    assert result['history'][0]['action_type'] == 'ask_human'
    # Fail-safe: non-interactive input must NOT auto-approve access.
    assert result['history'][0]['human_input'] == 'deny'


def test_loop_cache_persists_and_resumes(isolated_cache, monkeypatch, capsys):
    script = [
        "THOUGHT: ask\nACTION: ask_human\nQUESTION: continue?",
        "THOUGHT: finish\nACTION: complete\nSUMMARY: first run",
    ]
    fake = make_fake_llm(script)
    monkeypatch.setattr(agent, 'call_llm', fake)
    first = agent.run_agent('EMP-CACHE-1', 'sys prompt')
    assert first['status'] == 'COMPLETE'

    assert os.path.exists(agent.CACHE_PATH)
    with open(agent.CACHE_PATH) as f:
        saved = json.load(f)
    assert len(saved['EMP-CACHE-1']) == 1
    assert saved['EMP-CACHE-1'][0]['action_type'] == 'ask_human'

    fake2 = make_fake_llm(script)
    monkeypatch.setattr(agent, 'call_llm', fake2)
    second = agent.run_agent('EMP-CACHE-1', 'sys prompt')
    assert second['status'] == 'COMPLETE'
    assert second['steps'] == 3  # resumed from 1 cached step


def test_loop_prompt_contains_tools_and_history(isolated_cache, monkeypatch, capsys):
    fake = make_fake_llm([
        "THOUGHT: fetch\nACTION: call_tool\nTOOL: get_employee_profile\n"
        "INPUT: {\"employee_id\": \"EMP-2026-0849\"}",
        "THOUGHT: done\nACTION: complete\nSUMMARY: x",
    ])
    monkeypatch.setattr(agent, 'call_llm', fake)
    agent.run_agent('EMP-2026-0849', 'sys prompt')
    first_prompt = fake.calls[0]
    second_prompt = fake.calls[1]
    assert 'provision_access' in first_prompt
    assert 'send_notification' in first_prompt
    assert 'OBSERVATION' in second_prompt
    assert 'Arjun Reddy' in second_prompt


# ── E. CLI ────────────────────────────────────────────────────────

def run_cli(*args, **kw):
    return subprocess.run(
        [sys.executable, os.path.join(REPO_ROOT, 'agent.py'), *args],
        capture_output=True, text=True, cwd=REPO_ROOT, timeout=120, **kw
    )


def test_cli_dry_run_exits_zero():
    proc = run_cli('--dry-run')
    assert proc.returncode == 0
    assert '[PASS] employees.json' in proc.stdout
    assert '[PASS] compliance_state.json' in proc.stdout


def test_cli_no_args_prints_help():
    proc = run_cli()
    assert proc.returncode == 0
    assert 'usage' in proc.stdout.lower()


def test_cli_bad_flag_exits_two():
    proc = run_cli('--not-a-real-flag')
    assert proc.returncode == 2


def test_cli_accepts_max_steps():
    proc = run_cli('--dry-run', '--max-steps', '5')
    assert proc.returncode == 0


def test_cli_rejects_non_int_max_steps():
    proc = run_cli('--dry-run', '--max-steps', 'abc')
    assert proc.returncode == 2


# ── F. concurrency ────────────────────────────────────────────────

def test_parallel_provision_access():
    profile = {
        "github": "t", "jira": "j", "confluence": "c",
        "slack_channels": ["a", "b"],
    }
    results = []
    errors = []
    def worker(worker_id):
        try:
            for i in range(50):
                r = agent.provision_access(f"EMP-{worker_id}-{i}", profile)
                assert r['status'] == 'SUCCESS'
                results.append(r['status'])
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    with silent_stdout():
        threads = [threading.Thread(target=worker, args=(w,)) for w in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    assert not errors
    assert len(results) == 8 * 50
    assert set(results) == {'SUCCESS'}


def test_parallel_compliance_reads():
    statuses = []
    errors = []
    def worker(worker_id):
        try:
            for _ in range(50):
                r = agent.check_compliance_status(
                    'EMP-2026-0849' if worker_id % 2 == 0 else 'MISSING'
                )
                assert r['overall_status'] in ('PENDING', 'CLEARED')
                statuses.append(r['overall_status'])
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(w,)) for w in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(statuses) == 8 * 50


def test_concurrent_cache_writes_do_not_corrupt(isolated_cache):
    """Many agents writing different employees concurrently must leave a valid
    cache containing every employee's history (no lost updates, no torn JSON)."""
    def worker(eid):
        for _ in range(20):
            agent.update_cache(eid, [{"step": eid}])

    threads = [
        threading.Thread(target=worker, args=(f"EMP-C-{i}",)) for i in range(10)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    with open(agent.CACHE_PATH) as f:
        cache = json.load(f)
    assert len(cache) == 10
    for i in range(10):
        assert cache[f"EMP-C-{i}"][0]["step"] == f"EMP-C-{i}"
