"""CLI entry point and interactive REPL — mirrors cli.ts."""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
from pathlib import Path
from urllib.parse import urlparse

from dotenv import find_dotenv, load_dotenv

from .agent import Agent
from .run_control import RunLimits, TokenPrices, console_input
from .ui import (
    print_welcome,
    print_user_prompt,
    print_error,
    print_info,
    print_plan_for_approval,
    print_plan_approval_options,
    print_goodbye,
    print_interrupted,
    print_memory_entries,
    print_skill_entries,
    print_warning,
)
from .session import SessionError, canonical_project, list_sessions, load_session, get_latest_session_id
from .memory import list_memories
from .skills import (
    create_skill,
    discover_skills,
    evolve_skill,
    execute_skill,
    get_skill_by_name,
    record_feedback,
    skill_stats,
)
from .online_skill_eval import format_online_skill_eval_async


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="mini-claude",
        description="Bear Code — a minimal coding agent",
        add_help=False,
    )
    parser.add_argument("prompt", nargs="*", help="One-shot prompt")
    parser.add_argument("--yolo", "-y", action="store_true", help="Skip all confirmation prompts")
    parser.add_argument("--plan", action="store_true", help="Plan mode: read-only")
    parser.add_argument("--accept-edits", action="store_true", help="Auto-approve file edits")
    parser.add_argument("--dont-ask", action="store_true", help="Auto-deny confirmations (for CI)")
    parser.add_argument("--thinking", action="store_true", help="Enable extended thinking")
    parser.add_argument("--model", "-m", default=None, help="Model to use")
    parser.add_argument("--api-base", default=None, help="OpenAI-compatible API base URL")
    resume = parser.add_mutually_exclusive_group()
    resume.add_argument("--resume", action="store_true", help="Resume latest updated session in this project")
    resume.add_argument("--resume-id", default=None, help="Resume a specific session in this project")
    parser.add_argument("--list-sessions", action="store_true", help="List this project's recoverable sessions")
    parser.add_argument("--project", default=None, help="Project directory to work in")
    parser.add_argument("--max-cost", type=float, default=None, help="Session USD threshold; configured prices required")
    parser.add_argument("--max-calls", type=int, default=None, help="Session model request limit including auxiliary calls/retries")
    parser.add_argument("--max-tokens", type=int, default=None, help="Session token threshold")
    parser.add_argument("--request-timeout", type=float, default=120, help="Whole model request timeout in seconds")
    parser.add_argument("--tool-timeout", type=float, default=60, help="Tool/confirmation timeout in seconds")
    parser.add_argument("--task-timeout", type=float, default=600, help="Foreground task timeout in seconds")
    for name in ("input", "output", "cache-read", "cache-write"):
        parser.add_argument(f"--{name}-price", type=float, default=None, help=f"Configured {name} price in USD/million tokens")
    parser.add_argument("--max-turns", type=int, default=None, help="Max agentic turns")
    parser.add_argument("--help", "-h", action="store_true", help="Show help")
    return parser.parse_args()


def _resolve_permission_mode(args: argparse.Namespace) -> str:
    if args.yolo:
        return "bypassPermissions"
    if args.plan:
        return "plan"
    if args.accept_edits:
        return "acceptEdits"
    if args.dont_ask:
        return "dontAsk"
    return "default"


def _clean_env(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def _load_env_file() -> None:
    env_path = find_dotenv(usecwd=True)
    if env_path:
        load_dotenv(env_path, override=False)
    else:
        load_dotenv(override=False)


def _is_anthropic_compatible_base_url(base_url: str | None) -> bool:
    if not base_url:
        return False
    parsed = urlparse(base_url)
    path = (parsed.path or "").lower().rstrip("/")
    return path.endswith("/anthropic") or "/anthropic/" in path


def _resolve_api_config(cli_api_base: str | None) -> tuple[str | None, str | None, bool]:
    generic_api_key = _clean_env(os.environ.get("APIKEY")) or _clean_env(os.environ.get("MINI_CLAUDE_API_KEY"))
    openai_api_key = _clean_env(os.environ.get("OPENAI_API_KEY"))
    anthropic_api_key = _clean_env(os.environ.get("ANTHROPIC_API_KEY"))

    generic_api_base = _clean_env(os.environ.get("API")) or _clean_env(os.environ.get("MINI_CLAUDE_API_BASE"))
    openai_api_base = _clean_env(os.environ.get("OPENAI_BASE_URL"))
    anthropic_api_base = _clean_env(os.environ.get("ANTHROPIC_BASE_URL"))

    resolved_api_base = _clean_env(cli_api_base) or generic_api_base or openai_api_base or anthropic_api_base

    if resolved_api_base:
        if _is_anthropic_compatible_base_url(resolved_api_base):
            return resolved_api_base, generic_api_key or anthropic_api_key or openai_api_key, False
        return resolved_api_base, generic_api_key or openai_api_key or anthropic_api_key, True

    if anthropic_api_key or anthropic_api_base:
        return anthropic_api_base, generic_api_key or anthropic_api_key or openai_api_key, False

    if openai_api_key or openai_api_base:
        return openai_api_base, generic_api_key or openai_api_key or anthropic_api_key, True

    if generic_api_key:
        return None, generic_api_key, False

    return None, None, False


async def run_repl(agent: Agent) -> None:
    previous = signal.getsignal(signal.SIGINT)
    try:
        await _run_repl(agent)
    finally:
        signal.signal(signal.SIGINT, previous)
        await agent.aclose()


def interrupt_running(agent):
    if agent.is_processing or any(not task.done() for task in agent._background_skill_tasks):
        agent.abort()
        return True
    return False


async def _run_repl(agent: Agent) -> None:
    """Interactive REPL loop."""

    async def confirm_fn(message: str) -> bool:
        try:
            answer = await console_input("  Allow? (y/n): ")
            return answer.lower().startswith("y")
        except EOFError:
            return False

    agent.set_confirm_fn(confirm_fn)

    async def plan_approval_fn(plan_content: str) -> dict:
        print_plan_for_approval(plan_content)
        print_plan_approval_options()
        while True:
            try:
                choice = (await console_input("  Enter choice (1-4): ")).strip()
            except EOFError:
                return {"choice": "manual-execute"}
            if choice == "1":
                return {"choice": "clear-and-execute"}
            elif choice == "2":
                return {"choice": "execute"}
            elif choice == "3":
                return {"choice": "manual-execute"}
            elif choice == "4":
                try:
                    feedback = (await console_input("  Feedback (what to change): ")).strip()
                except EOFError:
                    feedback = ""
                return {"choice": "keep-planning", "feedback": feedback or None}
            else:
                print_warning("Invalid choice. Enter 1, 2, 3, or 4.")

    agent.set_plan_approval_fn(plan_approval_fn)

    sigint_count = 0

    def handle_sigint(sig, frame):
        nonlocal sigint_count
        if interrupt_running(agent):
            print_interrupted()
            sigint_count = 0
            print_user_prompt()
        else:
            sigint_count += 1
            if sigint_count >= 2:
                print_goodbye()
                sys.exit(0)
            print_warning("Press Ctrl+C again to exit.")
            print_user_prompt()

    signal.signal(signal.SIGINT, handle_sigint)
    print_welcome()

    while True:
        print_user_prompt()
        try:
            line = await console_input()
        except (EOFError, KeyboardInterrupt):
            print_goodbye()
            break

        inp = line.strip()
        sigint_count = 0

        if not inp:
            continue
        if inp in ("exit", "quit"):
            print_goodbye()
            break

        # REPL commands
        if inp == "/clear":
            agent.clear_history()
            continue
        if inp == "/plan":
            agent.toggle_plan_mode()
            continue
        if inp in ("/cost", "/usage"):
            agent.show_cost()
            continue
        if inp == "/compact":
            try:
                await agent.run_operation(agent.compact())
            except Exception as e:
                print_error(str(e))
            continue
        if inp == "/memory":
            memories = list_memories()
            if not memories:
                print_info("No memories saved yet.")
            else:
                print_memory_entries(memories)
            continue
        if inp == "/skills":
            skills = discover_skills()
            if not skills:
                print_info("No skills found. Add skills to .bear/skills/<name>/SKILL.md")
            else:
                print_skill_entries(skills)
            continue
        if inp == "/skill-stats":
            print_info(skill_stats())
            continue
        if inp == "/skill-eval":
            side_query = agent._build_side_query(max_tokens=2400, kind="historical_eval")
            report = await agent.run_operation(format_online_skill_eval_async(side_query=side_query))
            if report:
                print_info(report)
            continue
        if inp.startswith("/extract_now"):
            hint = inp[len("/extract_now") :].strip()
            result = await agent.run_operation(agent.extract_now(hint)) or {"ok": False, "error": "Operation stopped"}
            if result.get("ok"):
                print_info("Ran online skill extraction for the current pending window.")
            else:
                print_error(str(result.get("error") or result))
            continue
        if inp.startswith("/skill-feedback "):
            _, rest = inp.split(" ", 1)
            parts = rest.strip().split(" ", 2)
            if len(parts) < 2:
                print_error("Usage: /skill-feedback <skill-name> <rating> [note]")
                continue
            note = parts[2] if len(parts) > 2 else ""
            record_feedback(parts[0], parts[1], note)
            print_info(f"Recorded feedback for skill: {parts[0]}")
            continue
        if inp.startswith("/skill-evolve "):
            _, rest = inp.split(" ", 1)
            parts = rest.strip().split(" ", 1)
            if len(parts) < 2:
                print_error("Usage: /skill-evolve <skill-name> <durable lesson>")
                continue
            result = evolve_skill(parts[0], parts[1], rationale="Manual REPL evolution", target="active")
            if result.get("ok"):
                print_info(f"Evolution candidate saved (not active): {result.get('skill')} | {result.get('candidate_id')} | {result.get('file')}")
            else:
                print_error(str(result.get("error") or result))
            continue
        if inp.startswith("/skill-create "):
            _, rest = inp.split(" ", 1)
            parts = [part.strip() for part in rest.split("|", 3)]
            if len(parts) < 4 or not all(parts[:4]):
                print_error("Usage: /skill-create <name> | <description> | <when-to-use> | <instructions>")
                continue
            result = create_skill(
                name=parts[0],
                description=parts[1],
                when_to_use=parts[2],
                instructions=parts[3],
                target="project",
                context="inline",
                user_invocable=False,
                evidence="Manual REPL skill creation",
            )
            if result.get("ok"):
                print_info(f"New Skill candidate saved (not active): {result.get('skill')} | {result.get('candidate_id')} | {result.get('file')}")
            else:
                print_error(str(result.get("error") or result))
            continue

        # Skill invocation: /<skill-name> [args]
        if inp.startswith("/"):
            space_idx = inp.find(" ")
            cmd_name = inp[1:space_idx] if space_idx > 0 else inp[1:]
            cmd_args = inp[space_idx + 1:] if space_idx > 0 else ""
            skill = get_skill_by_name(cmd_name)
            if skill and skill.user_invocable:
                print_info(f"Invoking skill: {skill.name}")
                try:
                    if skill.context == "fork":
                        await agent.chat(f'Use the skill tool to invoke "{skill.name}" with args: {cmd_args or "(none)"}')
                    else:
                        result = execute_skill(skill.name, cmd_args)
                        if not result:
                            print_error(f"Unknown skill: {skill.name}")
                            continue
                        await agent.chat(result["prompt"])
                except Exception as e:
                    if "abort" not in str(e).lower():
                        print_error(str(e))
                continue

        # Normal chat
        try:
            await agent.chat(inp)
        except Exception as e:
            if "abort" not in str(e).lower():
                print_error(str(e))
    # run_repl's finally cancels pending background work when the user exits.


async def run_one_shot(agent: Agent, prompt: str) -> None:
    if agent.permission_mode == "plan":
        async def plan_only_approval_fn(plan_content: str) -> dict:
            print_plan_for_approval(plan_content)
            return {"choice": "plan-only"}

        agent.set_plan_approval_fn(plan_only_approval_fn)

    try:
        await agent.chat(prompt)
        await agent.drain_background_skill_tasks()
    finally:
        await agent.aclose()
        agent.show_cost()
    if agent.last_run and agent.last_run["status"] != "completed":
        raise RuntimeError(f"Run stopped: {agent.last_run['reason']}")


def main() -> None:
    """CLI 程序入口：准备运行配置，创建 Agent，并按参数选择一次性执行或交互模式。"""
    # 解析命令行参数，例如 --plan、--resume、--model，以及可选的一次性 prompt。
    args = parse_args()

    if args.help:
        # 自定义帮助文本，展示 Bear Code 支持的启动参数和 REPL 内置命令。
        print("""
Usage: bear-code [options] [prompt]

Options:
  --yolo, -y          Skip all confirmation prompts (bypassPermissions mode)
  --plan              Plan mode: read-only, describe changes without executing
  --accept-edits      Auto-approve file edits, still confirm dangerous shell
  --dont-ask          Auto-deny anything needing confirmation (for CI)
  --thinking          Enable extended thinking (Anthropic only)
  --model, -m         Model to use (default: deepseek-chat, or MODEL env)
  --api-base URL      Override API base URL from CLI or .env
  --project DIR       Work in this directory (selected before loading sessions)
  --resume            Resume this project's most recently updated session
  --resume-id ID      Resume a specific session belonging to this project
  --list-sessions     List this project's sessions; no API key required
  --max-cost USD      Stop when estimated cost exceeds this amount
  --max-turns N       Stop after N agentic turns
  --help, -h          Show this help

REPL commands:
  /clear              Clear conversation history
  /plan               Toggle plan mode (read-only <-> normal)
  /cost               Show token usage and cost
  /compact            Manually compact conversation
  /memory             List saved memories
  /skills             List available skills
  /skill-stats        Show skill usage and evolution stats
  /skill-eval         Historical Skill diagnostics; not proof of improvement
  /extract_now        Extract the current pending online skill window: /extract_now [hint]
  /skill-feedback     Record feedback: /skill-feedback <skill> <rating> [note]
  /skill-evolve       Stage an update candidate: /skill-evolve <skill> <lesson>
  /skill-create       Stage a new candidate: /skill-create <name> | <description> | <when-to-use> | <instructions>
  /<skill-name>       Invoke a skill (e.g. /commit "fix types")

Examples:
  mini-claude "fix the bug in src/app.ts"
  mini-claude --yolo "run all tests and fix failures"
  mini-claude --plan "how would you refactor this?"
  mini-claude --max-cost 0.50 --max-turns 20 "implement feature X"
  MODEL=deepseek-chat APIKEY=sk-xxx API=https://api.deepseek.com/anthropic mini-claude "hello"
  MODEL=gpt-4o OPENAI_API_KEY=sk-xxx OPENAI_BASE_URL=https://aihubmix.com/v1 mini-claude "hello"
  mini-claude --resume
  mini-claude  # starts interactive REPL

Run controls (seconds; no guessed model pricing):
  --task-timeout 600 --request-timeout 120 --tool-timeout 60
  --max-calls N --max-tokens N --max-cost USD
  --input-price USD_PER_MILLION --output-price USD_PER_MILLION
  --cache-read-price USD_PER_MILLION --cache-write-price USD_PER_MILLION
  Ctrl+C stops active work; /cost or /usage shows session accounting.

Paired Skill benchmark (run from the project directory):
  python -m agents.skill_benchmark --help
  # freeze -> plan -> run, with independent cases and a fixed baseline
  python -m agents.skill_release --help
  # stage/list -> validate -> publish; history/rollback manage active versions
""")
        sys.exit(0)

    if args.project:
        project = Path(args.project).expanduser().resolve()
        if not project.is_dir():
            print_error(f"Project directory does not exist: {project}")
            sys.exit(1)
        os.chdir(project)
    if args.list_sessions:
        print_info(f"Project: {canonical_project()}")
        sessions = list_sessions()
        if not sessions:
            print_info("No recoverable sessions in this project.")
        for meta in sessions:
            print_info(f"{meta['id']} | {meta.get('updatedTime') or meta['startTime']} | "
                       f"{meta.get('model', 'unknown')} | {meta.get('messageCount', '?')} messages")
        return
    _load_env_file()

    restored = None
    if args.resume or args.resume_id:
        try:
            session_id = args.resume_id or get_latest_session_id()
            restored = load_session(session_id) if session_id else None
            if restored is None:
                raise SessionError("No matching session in this project. Use --list-sessions or check --project; start without --resume for a new session.")
        except SessionError as exc:
            print_error(str(exc))
            sys.exit(1)

    # 将命令行布尔开关统一转换成 Agent 内部使用的权限模式。
    permission_mode = _resolve_permission_mode(args)
    # 模型优先使用命令行参数，其次读取 .env 中的 MODEL，最后回落到默认模型。
    model = args.model or os.environ.get("MODEL") or "deepseek-chat"
    resolved_api_base, resolved_api_key, resolved_use_openai = _resolve_api_config(args.api_base)

    # 没有可用 API key 时无法调用模型，直接提示配置方式并退出。
    if not resolved_api_key:
        print_error(
            "API key is required.\n"
            "  Set APIKEY (+ optional API) in .env for generic config,\n"
            "  or use ANTHROPIC_API_KEY / ANTHROPIC_BASE_URL,\n"
            "  or use OPENAI_API_KEY / OPENAI_BASE_URL."
        )
        sys.exit(1)

    try:
        limits = RunLimits(request_timeout=args.request_timeout, tool_timeout=args.tool_timeout,
                           task_timeout=args.task_timeout, max_calls=args.max_calls, max_tokens=args.max_tokens)
        prices = TokenPrices(input=args.input_price, output=args.output_price,
                             cache_read=args.cache_read_price, cache_write=args.cache_write_price)
        if args.max_turns is not None and args.max_turns < 1:
            raise ValueError("--max-turns must be positive")
        from .run_control import UsageLedger
        UsageLedger(limits, prices, args.max_cost)  # fail before any model request
    except ValueError as exc:
        print_error(str(exc))
        sys.exit(1)

    # 创建主 Agent。OpenAI-compatible 和 Anthropic 原生接口使用不同的 base URL 参数名传入。
    agent = Agent(
        permission_mode=permission_mode,
        model=model,
        thinking=args.thinking,
        max_cost_usd=args.max_cost,
        max_turns=args.max_turns,
        run_limits=limits,
        token_prices=prices,
        api_base=resolved_api_base if resolved_use_openai else None,
        anthropic_base_url=resolved_api_base if not resolved_use_openai else None,
        api_key=resolved_api_key,
    )

    if restored is not None:
        try:
            agent.restore_session(restored, permission_mode_override=any(
                (args.yolo, args.plan, args.accept_edits, args.dont_ask)))
        except SessionError as exc:
            print_error(str(exc))
            sys.exit(1)

    # 如果命令行后面带了普通文本参数，就拼成一次性 prompt；否则进入交互式 REPL。
    prompt = " ".join(args.prompt) if args.prompt else None

    if prompt:
        # One-shot mode
        # 一次性模式：执行完用户 prompt 后进程结束。
        try:
            asyncio.run(run_one_shot(agent, prompt))
        except Exception as e:
            print_error(str(e))
            sys.exit(1)
    else:
        # Interactive REPL
        # 交互模式：启动循环读取用户输入，直到用户退出。
        asyncio.run(run_repl(agent))


if __name__ == "__main__":
    main()
