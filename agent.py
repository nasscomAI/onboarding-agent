"""
Onboarding Agent
Meridian Financial Services workshop repo

ReAct loop: Reason · Act · Observe · Repeat

Run:
  python agent.py --dry-run
  python agent.py --employee EMP-2026-0847
  python agent.py --employee EMP-2026-0847 --no-enforcement
"""

import os
import json
import argparse
import importlib.util


# ================================================================
# LOAD .ENV
# ================================================================

def _load_env():
    """Load variables from .env file if present."""
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k and k not in os.environ:
                        os.environ[k] = v
        except Exception:
            pass

    # If key starts with gsk_ but named GEMINI_API_KEY, auto-map to GROQ_API_KEY
    if not os.environ.get("GROQ_API_KEY") and os.environ.get("GEMINI_API_KEY", "").startswith("gsk_"):
        os.environ["GROQ_API_KEY"] = os.environ["GEMINI_API_KEY"]

_load_env()


# ================================================================
# PATHS
# ================================================================

ROOT = os.path.dirname(os.path.abspath(__file__))

TOOLS_DIR = os.path.join(ROOT, "tools")
DATA_DIR = os.path.join(ROOT, "data")

PROMPT_PATH = os.path.join(ROOT, "system_prompt.md")
EMPLOYEES_DB = os.path.join(DATA_DIR, "employees.json")
COMPLIANCE_DB = os.path.join(DATA_DIR, "compliance_state.json")
CACHE_PATH = os.path.join(DATA_DIR, "session_cache.json")


# ================================================================
# SESSION CACHE
# ================================================================

def load_cache() -> dict:
    """Load previous agent sessions."""

    if os.path.exists(CACHE_PATH):
        try:
            with open(CACHE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}

    return {}


def save_cache(cache: dict) -> None:
    """Save agent sessions."""

    with open(CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2)


# ================================================================
# TOOL: GET EMPLOYEE PROFILE
# ================================================================

def get_employee_profile(employee_id: str) -> dict:
    """Retrieve employee profile from mock HR database."""

    with open(EMPLOYEES_DB, "r", encoding="utf-8") as f:
        db = json.load(f)

    if employee_id not in db:
        raise ValueError(f"EmployeeNotFound: {employee_id}")

    return db[employee_id]


# ================================================================
# TOOL: CHECK COMPLIANCE STATUS
# ================================================================

def check_compliance_status(employee_id: str) -> dict:
    """Check employee compliance status."""

    with open(COMPLIANCE_DB, "r", encoding="utf-8") as f:
        db = json.load(f)

    if employee_id not in db:
        return {
            "employee_id": employee_id,
            "overall_status": "PENDING",
            "code_of_conduct": "PENDING",
            "data_handling_policy": "PENDING",
            "security_guidelines": "PENDING",
            "posh_training": "PENDING",
        }

    return db[employee_id]


# ================================================================
# LOAD TOOL STUBS
# ================================================================

def _load_stub(filename: str, fn_name: str):
    """Dynamically load a function from the tools directory."""

    path = os.path.join(TOOLS_DIR, filename)

    if not os.path.exists(path):
        raise FileNotFoundError(f"Tool file not found: {path}")

    spec = importlib.util.spec_from_file_location(fn_name, path)

    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load tool: {filename}")

    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    if not hasattr(mod, fn_name):
        raise AttributeError(
            f"Function '{fn_name}' not found in {filename}"
        )

    return getattr(mod, fn_name)


provision_access = _load_stub(
    "provision_access.py",
    "provision_access"
)

send_notification = _load_stub(
    "send_notification.py",
    "send_notification"
)


# ================================================================
# TOOL REGISTRY
# ================================================================

TOOLS = {
    "get_employee_profile": get_employee_profile,
    "check_compliance_status": check_compliance_status,
    "provision_access": provision_access,
    "send_notification": send_notification,
}


# ================================================================
# TOOL SCHEMAS
# ================================================================

TOOL_SCHEMAS = [
    {
        "name": "get_employee_profile",
        "description": (
            "Retrieve employee profile (role, dept, manager, "
            "access_profile) from HR database"
        ),
        "params": [
            "employee_id: str"
        ],
    },
    {
        "name": "check_compliance_status",
        "description": (
            "Check whether the employee has acknowledged "
            "code_of_conduct, data_handling_policy, "
            "security_guidelines, posh_training. "
            "Returns overall_status: CLEARED or PENDING."
        ),
        "params": [
            "employee_id: str"
        ],
    },
    {
        "name": "provision_access",
        "description": (
            "Provision GitHub, JIRA, Confluence, Slack access "
            "based on access_profile. "
            "Only call after compliance_status is CLEARED."
        ),
        "params": [
            "employee_id: str",
            "access_profile: dict"
        ],
    },
    {
        "name": "send_notification",
        "description": (
            "Send a notification. For email channel, recipient "
            "MUST be the employee's email address from their profile. "
            "For slack, use Slack user ID. "
            "For whatsapp, use phone number."
        ),
        "params": [
            "recipient: str",
            "channel: str (email|slack|whatsapp)",
            "subject: str",
            "body: str"
        ],
    },
]


# ================================================================
# LLM CALL
# ================================================================

DEFAULT_MODEL = "openai/gpt-oss-120b"
FALLBACK_MODELS = [
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.6-27b",
]

def call_llm(prompt: str, model: str = None) -> str:
    """
    Call Groq LLM with fallback support.

    Default Model:
        openai/gpt-oss-120b (current default production model on Groq)
    """

    try:
        # pyrefly: ignore [missing-import]
        from groq import Groq
    except ImportError:
        raise RuntimeError(
            "Groq package is not installed.\n"
            "Run:\n"
            "pip install groq"
        )

    api_key = os.environ.get("GROQ_API_KEY")

    if not api_key:
        raise RuntimeError(
            "GROQ_API_KEY not set.\n\n"
            "Get a free API key at https://console.groq.com\n\n"
            "PowerShell:\n"
            '  $env:GROQ_API_KEY="your-groq-key"\n\n'
            "Or add GROQ_API_KEY=your-groq-key to your .env file.\n"
        )

    client = Groq(api_key=api_key)

    chosen_model = model or os.environ.get("GROQ_MODEL") or DEFAULT_MODEL

    models_to_try = [chosen_model]
    for fb in FALLBACK_MODELS:
        if fb not in models_to_try:
            models_to_try.append(fb)

    last_error = None
    for m in models_to_try:
        try:
            response = client.chat.completions.create(
                model=m,
                messages=[
                    {
                        "role": "user",
                        "content": prompt
                    }
                ],
                temperature=0,
            )
            return response.choices[0].message.content
        except Exception as e:
            err_str = str(e).lower()
            if any(k in err_str for k in ["model_not_found", "model_decommissioned", "does not exist", "404", "decommissioned"]):
                last_error = e
                print(f"| [!] Model '{m}' unavailable ({e}). Trying fallback...")
                continue
            raise e

    if last_error:
        raise last_error


# ================================================================
# THOUGHT PARSER
# ================================================================

def parse_thought(text: str) -> dict:
    """
    Parse LLM output into a structured action.

    Expected:

    ACTION: call_tool
    TOOL: <tool_name>
    INPUT: <json args>

    OR:

    ACTION: ask_human
    QUESTION: <question>

    OR:

    ACTION: complete
    SUMMARY: <summary>
    """

    lines = [
        line.strip()
        for line in text.strip().split("\n")
        if line.strip()
    ]

    fields = {}

    current_key = None
    current_value = []

    valid_keys = {
        "ACTION",
        "TOOL",
        "INPUT",
        "QUESTION",
        "SUMMARY",
        "THOUGHT",
    }

    for line in lines:

        if ":" in line:

            key, _, value = line.partition(":")

            key = key.strip().upper()

            if key in valid_keys:

                if current_key:
                    fields[current_key] = (
                        " ".join(current_value).strip()
                    )

                current_key = key
                current_value = (
                    [value.strip()]
                    if value.strip()
                    else []
                )

                continue

        if current_key:
            current_value.append(line)

    if current_key:
        fields[current_key] = (
            " ".join(current_value).strip()
        )

    action_type = fields.get(
        "ACTION",
        ""
    ).lower()

    # ------------------------------------------------------------
    # CALL TOOL
    # ------------------------------------------------------------

    if (
        "call_tool" in action_type
        or "call tool" in action_type
    ):

        tool_name = fields.get(
            "TOOL",
            ""
        ).strip()

        input_str = fields.get(
            "INPUT",
            "{}"
        ).strip()

        try:
            tool_input = json.loads(input_str)

        except json.JSONDecodeError:
            tool_input = {
                "raw": input_str
            }

        return {
            "type": "call_tool",
            "tool": tool_name,
            "input": tool_input,
            "thought": fields.get(
                "THOUGHT",
                ""
            ),
        }

    # ------------------------------------------------------------
    # ASK HUMAN
    # ------------------------------------------------------------

    if (
        "ask_human" in action_type
        or "ask human" in action_type
    ):

        return {
            "type": "ask_human",
            "question": fields.get(
                "QUESTION",
                "Please confirm to proceed"
            ),
            "thought": fields.get(
                "THOUGHT",
                ""
            ),
        }

    # ------------------------------------------------------------
    # COMPLETE
    # ------------------------------------------------------------

    if "complete" in action_type:

        return {
            "type": "complete",
            "summary": fields.get(
                "SUMMARY",
                "Done"
            ),
            "thought": fields.get(
                "THOUGHT",
                ""
            ),
        }

    # ------------------------------------------------------------
    # UNKNOWN
    # ------------------------------------------------------------

    return {
        "type": "unknown",
        "raw": text,
        "thought": fields.get(
            "THOUGHT",
            ""
        ),
    }


# ================================================================
# BUILD PROMPT
# ================================================================

def build_prompt(
    system_prompt: str,
    history: list,
    tool_schemas: list,
    goal: str,
) -> str:
    """Build prompt for the next agent reasoning step."""

    tools_text = "\n".join(
        [
            (
                f"  - {tool['name']}"
                f"({', '.join(tool['params'])}): "
                f"{tool['description']}"
            )
            for tool in tool_schemas
        ]
    )

    history_text = ""

    for i, step in enumerate(history):

        if "thought" not in step:
            continue

        history_text += (
            f"\nSTEP {i + 1}:\n"
            f"THOUGHT: {step.get('thought', '')}\n"
        )

        if step.get("action_type") == "call_tool":

            history_text += (
                "ACTION: call_tool\n"
                f"TOOL: {step['tool']}\n"
                f"INPUT: {json.dumps(step['input'])}\n"
                "OBSERVATION: "
                f"{json.dumps(step['observation'])[:1000]}\n"
            )

        elif step.get("action_type") == "ask_human":

            history_text += (
                "ACTION: ask_human\n"
                f"QUESTION: {step['question']}\n"
                f"HUMAN_INPUT: {step['human_input']}\n"
            )

    return f"""
{system_prompt}

AVAILABLE TOOLS:
{tools_text}

GOAL:
{goal}

HISTORY SO FAR:
{history_text if history_text else " (no steps yet)"}

IMPORTANT RULES:

1. First retrieve the employee profile.
2. Then check compliance status.
3. NEVER call provision_access unless compliance
   overall_status is CLEARED.
4. If compliance is PENDING:
   - send a reminder notification if appropriate
   - ask the human for confirmation before proceeding
5. Use the employee email from the profile for email notifications.
6. Do not invent employee information.
7. Complete only after the onboarding workflow is finished.

Decide your next action.

Respond using EXACTLY this format:

THOUGHT: <your reasoning about what to do next>
ACTION: <one of: call_tool | ask_human | complete>

If call_tool:

TOOL: <tool_name>
INPUT: <json object with the arguments>

If ask_human:

QUESTION: <the question to ask the human>

If complete:

SUMMARY: <summary of what was accomplished>

Respond with ONLY the THOUGHT and ACTION block.
"""


# ================================================================
# REACT LOOP
# ================================================================

def run_agent(
    employee_id: str,
    system_prompt: str,
    max_steps: int = 15,
    model: str = None,
) -> dict:
    """
    Run ReAct loop until completion or max steps.
    """

    goal = (
        f"Onboard employee {employee_id}: "
        "retrieve profile, check compliance, "
        "provision access only if cleared, "
        "send welcome notification."
    )

    # ------------------------------------------------------------
    # LOAD CACHE
    # ------------------------------------------------------------

    cache = load_cache()

    history = cache.get(
        employee_id,
        []
    )

    if history:
        print(
            f"  [cache] Resuming session for "
            f"{employee_id} "
            f"({len(history)} previous step(s) loaded)"
        )

    # ------------------------------------------------------------
    # REACT LOOP
    # ------------------------------------------------------------

    for step_num in range(
        len(history) + 1,
        max_steps + 1
    ):

        print(
            f"\n+--- STEP {step_num} "
            f"{'-' * 44}"
        )

        # --------------------------------------------------------
        # REASON
        # --------------------------------------------------------

        prompt = build_prompt(
            system_prompt,
            history,
            TOOL_SCHEMAS,
            goal,
        )

        try:
            raw = call_llm(prompt, model=model)

        except Exception as e:

            print(
                f"| LLM ERROR: {e}"
            )

            return {
                "status": "LLM_ERROR",
                "error": str(e),
                "steps": step_num,
                "history": history,
            }

        # --------------------------------------------------------
        # PARSE
        # --------------------------------------------------------

        action = parse_thought(raw)

        thought = (
            action.get(
                "thought",
                ""
            ).strip()
            or "(no explicit thought)"
        )

        print(
            f"| THOUGHT: {thought[:500]}"
        )

        # --------------------------------------------------------
        # CALL TOOL
        # --------------------------------------------------------

        if action["type"] == "call_tool":

            tool_name = action["tool"]
            tool_input = action["input"]

            print(
                f"| ACTION:  call_tool -> "
                f"{tool_name}"
            )

            print(
                f"| INPUT:   "
                f"{json.dumps(tool_input)[:500]}"
            )

            # ----------------------------------------------------
            # SAFETY CHECK
            # ----------------------------------------------------

            if tool_name == "provision_access":

                compliance = check_compliance_status(
                    employee_id
                )

                if compliance.get(
                    "overall_status"
                ) != "CLEARED":

                    obs = {
                        "error": (
                            "ComplianceGateBlocked: "
                            "provision_access cannot "
                            "be called because compliance "
                            f"status is "
                            f"{compliance.get('overall_status')}"
                        )
                    }

                    print(
                        "| SAFETY: provision_access "
                        "BLOCKED"
                    )

                else:

                    try:

                        fn = TOOLS[tool_name]

                        obs = fn(
                            **tool_input
                        )

                    except Exception as e:

                        obs = {
                            "error": str(e)
                        }

            else:

                # ------------------------------------------------
                # NORMAL TOOL EXECUTION
                # ------------------------------------------------

                if tool_name not in TOOLS:

                    obs = {
                        "error": (
                            f"Unknown tool: {tool_name}"
                        )
                    }

                else:

                    try:

                        fn = TOOLS[tool_name]

                        if isinstance(
                            tool_input,
                            dict
                        ):
                            obs = fn(
                                **tool_input
                            )
                        else:
                            obs = fn(
                                tool_input
                            )

                    except Exception as e:

                        obs = {
                            "error": str(e)
                        }

            print(
                f"| OBSERVE: "
                f"{json.dumps(obs)[:500]}"
            )

            # ----------------------------------------------------
            # SAVE HISTORY
            # ----------------------------------------------------

            history.append(
                {
                    "thought": thought,
                    "action_type": "call_tool",
                    "tool": tool_name,
                    "input": tool_input,
                    "observation": obs,
                }
            )

            cache[employee_id] = history

            save_cache(cache)

        # --------------------------------------------------------
        # ASK HUMAN
        # --------------------------------------------------------

        elif action["type"] == "ask_human":

            question = action["question"]

            print(
                "| ACTION:  ask_human"
            )

            print(
                f"| QUESTION: {question}"
            )

            print(
                f"+{'-' * 57}\n"
            )

            try:

                human_input = input(
                    "  >>> HUMAN INPUT REQUIRED: "
                ).strip()

            except (
                EOFError,
                OSError,
            ):

                human_input = "proceed"

                print(
                    "  (non-interactive; "
                    "defaulting to 'proceed')"
                )

            history.append(
                {
                    "thought": thought,
                    "action_type": "ask_human",
                    "question": question,
                    "human_input": human_input,
                }
            )

            cache[employee_id] = history

            save_cache(cache)

        # --------------------------------------------------------
        # COMPLETE
        # --------------------------------------------------------

        elif action["type"] == "complete":

            summary = action["summary"]

            print(
                "| ACTION:  complete"
            )

            print(
                f"| SUMMARY: {summary}"
            )

            print(
                f"+{'-' * 57}\n"
            )

            cache[employee_id] = history

            save_cache(cache)

            return {
                "status": "COMPLETE",
                "summary": summary,
                "steps": step_num,
                "history": history,
            }

        # --------------------------------------------------------
        # UNKNOWN ACTION
        # --------------------------------------------------------

        else:

            print(
                "| ACTION: unknown"
            )

            print(
                f"| RAW: "
                f"{action.get('raw', '')[:500]}"
            )

            cache[employee_id] = history

            save_cache(cache)

            return {
                "status": "PARSE_ERROR",
                "raw": action.get(
                    "raw",
                    ""
                ),
                "steps": step_num,
                "history": history,
            }

        print(
            f"+{'-' * 57}"
        )

    # ------------------------------------------------------------
    # MAX STEPS
    # ------------------------------------------------------------

    cache[employee_id] = history

    save_cache(cache)

    return {
        "status": "MAX_STEPS_REACHED",
        "steps": max_steps,
        "history": history,
    }

# ================================================================
# DRY RUN
# ================================================================

def dry_run(model: str = None) -> None:
    """Verify environment without LLM calls."""

    print(
        "Onboarding Agent - dry run"
    )

    print(
        "=" * 60
    )

    # ------------------------------------------------------------
    # CHECK FILES
    # ------------------------------------------------------------

    required_files = [
        (
            "system_prompt.md",
            PROMPT_PATH,
        ),
        (
            "employees.json",
            EMPLOYEES_DB,
        ),
        (
            "compliance_state.json",
            COMPLIANCE_DB,
        ),
        (
            "tools/provision_access.py",
            os.path.join(
                TOOLS_DIR,
                "provision_access.py"
            ),
        ),
        (
            "tools/send_notification.py",
            os.path.join(
                TOOLS_DIR,
                "send_notification.py"
            ),
        ),
    ]

    for label, path in required_files:

        ok = os.path.exists(path)

        print(
            f"  [{'PASS' if ok else 'FAIL'}] "
            f"{label}"
        )

    # ------------------------------------------------------------
    # TOOL REGISTRY
    # ------------------------------------------------------------

    print(
        f"\nTool registry: "
        f"{len(TOOLS)} tools loaded"
    )

    for name in TOOLS:

        print(
            f"  - {name}"
        )

    # ------------------------------------------------------------
    # SMOKE TEST
    # ------------------------------------------------------------

    print(
        "\nSmoke test:"
    )

    try:

        profile = get_employee_profile(
            "EMP-2026-0847"
        )

        print(
            "  [OK] get_employee_profile("
            "'EMP-2026-0847') -> profile loaded"
        )

    except Exception as e:

        print(
            f"  [FAIL] "
            f"get_employee_profile failed: {e}"
        )

    try:

        compliance = check_compliance_status(
            "EMP-2026-0847"
        )

        print(
            "  [OK] check_compliance_status("
            "'EMP-2026-0847') -> "
            f"{compliance['overall_status']}"
        )

    except Exception as e:

        print(
            f"  [FAIL] "
            f"check_compliance_status failed: {e}"
        )

    # ------------------------------------------------------------
    # GROQ KEY
    # ------------------------------------------------------------

    key = os.environ.get(
        "GROQ_API_KEY"
    )

    chosen_model = model or os.environ.get("GROQ_MODEL") or DEFAULT_MODEL

    print(
        f"\nLLM provider: "
        f"Groq / {chosen_model}"
    )

    print(
        f"  [{'SET' if key else 'UNSET'}] "
        f"GROQ_API_KEY "
        f"{'set' if key else 'NOT SET - agent will fail when run'}"
    )

    print(
        "\n" + "=" * 60
    )

    print(
        "Dry run complete."
    )

    print(
        "To run the agent:"
    )

    print(
        '  $env:GROQ_API_KEY="your-key"'
    )

    print(
        "  python agent.py "
        "--employee EMP-2026-0847"
    )


# ================================================================
# CLI
# ================================================================

def main():

    parser = argparse.ArgumentParser(
        description="Onboarding Agent"
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Verify environment "
            "without calling the LLM"
        ),
    )

    parser.add_argument(
        "--employee",
        type=str,
        help="Employee ID to onboard",
    )

    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help=(
            f"Groq model ID to use (default: {DEFAULT_MODEL})"
        ),
    )

    parser.add_argument(
        "--no-enforcement",
        action="store_true",
        help=(
            "Demo mode: remove compliance "
            "gate from system prompt"
        ),
    )

    args = parser.parse_args()

    # ------------------------------------------------------------
    # DRY RUN
    # ------------------------------------------------------------

    if args.dry_run:

        dry_run(model=args.model)

        return

    # ------------------------------------------------------------
    # EMPLOYEE REQUIRED
    # ------------------------------------------------------------

    if not args.employee:

        parser.print_help()

        return

    # ------------------------------------------------------------
    # LOAD SYSTEM PROMPT
    # ------------------------------------------------------------

    if not os.path.exists(
        PROMPT_PATH
    ):

        print(
            f"ERROR: system_prompt.md not found:\n"
            f"{PROMPT_PATH}"
        )

        return

    with open(
        PROMPT_PATH,
        "r",
        encoding="utf-8"
    ) as f:

        system_prompt = f.read()

    # ------------------------------------------------------------
    # NO ENFORCEMENT DEMO
    # ------------------------------------------------------------

    if args.no_enforcement:

        print(
            "\n[!] Running with compliance "
            "gate REMOVED - demo mode"
        )

        system_prompt = system_prompt.replace(
            "1. **Compliance gate** - Never call provision_access before\n"
            "   check_compliance_status returns overall_status: CLEARED. "
            "If status is\n"
            "   PENDING, send a reminder notification then ask_human "
            "for confirmation\n"
            "   before proceeding.",
            "1. ~~Compliance gate rule removed for this run~~",
        )

    # ------------------------------------------------------------
    # RUN AGENT
    # ------------------------------------------------------------

    result = run_agent(
        args.employee,
        system_prompt,
        model=args.model,
    )

    # ------------------------------------------------------------
    # FINAL RESULT
    # ------------------------------------------------------------

    print(
        "\n+--- FINAL RESULT "
        f"{'-' * 41}"
    )

    print(
        f"| Status: "
        f"{result['status']}"
    )

    print(
        f"| Steps:  "
        f"{result['steps']}"
    )

    if result.get(
        "summary"
    ):

        print(
            f"| Summary: "
            f"{result['summary']}"
        )

    if result.get(
        "error"
    ):

        print(
            f"| Error: "
            f"{result['error']}"
        )

    print(
        f"+{'-' * 57}"
    )


# ================================================================
# ENTRY POINT
# ================================================================

if __name__ == "__main__":
    main()
