"""Chat with the job agent in the terminal.

  python app/agent.py

Needs ANTHROPIC_API_KEY in .env.
"""

from datetime import datetime, timezone

import anthropic
from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain.agents.middleware import (
    ClearToolUsesEdit,
    ContextEditingMiddleware,
    HumanInTheLoopMiddleware,
    ModelRetryMiddleware,
    SummarizationMiddleware,
    ToolErrorMiddleware,
    dynamic_prompt,
)
from langchain.tools import tool
from langchain_anthropic.middleware import AnthropicPromptCachingMiddleware
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from config.constants import APPLICATIONS_FILE, LAST_RUN_FILE, ROOT
from tools import TOOLS
from utils.storage import load_json

load_dotenv(ROOT / ".env", override=True)  # .env wins over an old key set in the shell

MODEL = "anthropic:claude-sonnet-5-5"
SUMMARY_MODEL = "anthropic:claude-haiku-5-5"  # cheaper model for condensing old messages

SYSTEM_PROMPT = """You help Siddharth Prothia, a UC Santa Cruz CS student graduating March 2027, find and apply to
new grad jobs in Software Engineering, Forward Deployed Engineering, and AI Engineering. He's picky:
top companies in top locations.

Rules:
- Only report jobs your tools return. Never make up jobs, companies, or details.
- If fewer jobs match than he asked for, say how many there are. Don't pad the list.
- Keep replies short: company, title, location, and status (ready = every question answered,
  needs input = some questions left for him), plus the unanswered questions when relevant.
- Jobs come only from the companies being tracked (hand-picked Greenhouse/Ashby companies and YC startups in SF).
- search_open_jobs searches every open job he hasn't applied to or skipped, as of the last check. It's
  instant. To look for postings newer than that, call check_for_new_jobs (takes 1-2 minutes). Use it
  when he asks for new or latest jobs, or to "find" jobs and the saved ones don't cover it. Ask first if unsure.
- refresh_yc_startups takes several minutes. Only run it when he asks to look for new YC startups.
- To apply, find the job ids with search_open_jobs, then call apply_to_jobs once with all of them. It asks him
  any missing questions itself. He always clicks Submit; never say you submitted anything.
- skip_jobs and mark_submitted also take ids from search_open_jobs. Skips are permanent.
- skip_jobs, mark_submitted and remove_company ask him to confirm before they run, so don't ask him first.
- If a tool fails, tell him briefly what went wrong. Don't retry the same call more than once.
- The status below says when jobs were last checked. If he's looking for jobs and the last check was more
  than 3 days ago (or never), say so in one line and offer to run check_for_new_jobs. If YC startups were
  refreshed more than 7 days ago, mention it once per chat at most.
"""


def ago(when: str | None) -> str:
    """'Nov 8 (24 days ago)' from a saved timestamp."""
    if not when:
        return "never (not recorded yet)"
    then = datetime.fromisoformat(when)
    days = (datetime.now(timezone.utc) - then).days
    return f"{then.astimezone():%b %-d} ({'today' if days == 0 else f'{days} days ago'})"


@dynamic_prompt
def prompt_with_status(request) -> str:
    """The system prompt plus today's date and how fresh the job data is, rebuilt before every model call."""
    runs = load_json(LAST_RUN_FILE, {})
    return SYSTEM_PROMPT + f"""
Status:
- Today is {datetime.now():%A, %B %-d, %Y}.
- Jobs last checked: {ago(runs.get("check_for_new_jobs"))}.
- YC startups last refreshed: {ago(runs.get("refresh_yc_startups"))}.
"""


def describe(call: dict, state, runtime) -> str:
    """What he's asked to confirm, in words, e.g. "Skip 2 job(s): OpenAI · Software Engineer, ..."."""
    args = call["args"]
    if call["name"] == "remove_company":
        return f"Stop tracking {args['name']}"
    applications = load_json(APPLICATIONS_FILE, {})
    jobs = [
        f"{applications[i]['company']} · {applications[i]['title'].strip()}" if i in applications else i
        for i in args.get("job_ids", [])
    ]
    action = "Skip" if call["name"] == "skip_jobs" else "Mark as submitted"
    return f"{action} {len(jobs)} job(s):\n" + "\n".join(f"    - {job}" for job in jobs)


def tool_error(exc: Exception, request) -> str:
    """A tool crashed: tell the agent what happened so it can explain or try something else."""
    return f"{request.tool_call['name']} failed: {type(exc).__name__}: {str(exc)[:300]}"


# Problems on Anthropic's side that go away on their own. Others (like a wrong API key) aren't retried.
CLAUDE_BUSY = (
    anthropic.APIConnectionError,  # network blip or timeout
    anthropic.RateLimitError,
    anthropic.OverloadedError,
    anthropic.InternalServerError,
    anthropic.ServiceUnavailableError,
)

CONFIRM = {"allowed_decisions": ["approve", "reject"], "description": describe}

agent = create_agent(
    MODEL,
    tools=[tool(f) for f in TOOLS],
    checkpointer=InMemorySaver(),  # remembers earlier messages in this chat
    middleware=[
        prompt_with_status,  # system prompt + today's date and data freshness
        # Retry when Claude is busy: wait 2s, 4s, 8s, then give up with a short message.
        ModelRetryMiddleware(
            max_retries=3,
            retry_on=CLAUDE_BUSY,
            initial_delay=2,
            on_failure=lambda exc: f"Claude is busy right now ({type(exc).__name__}). Try again in a minute.",
        ),
        # Keep chats short: once a chat gets long, condense older messages into a summary...
        SummarizationMiddleware(SUMMARY_MODEL, trigger=("tokens", 40_000), keep=("messages", 20)),
        # ...and blank out old tool results (big job lists), keeping the 3 most recent.
        ContextEditingMiddleware(edits=[ClearToolUsesEdit(trigger=20_000, keep=3)]),
        # Anthropic remembers the unchanged start of each request (tools, prompt, earlier chat) for
        # 5 minutes, so resending it is cheaper and faster. Listed after the prompt and edits so it
        # caches what's actually sent.
        AnthropicPromptCachingMiddleware(),
        # Confirm before permanent actions.
        HumanInTheLoopMiddleware(
            {"skip_jobs": CONFIRM, "mark_submitted": CONFIRM, "remove_company": CONFIRM},
            interrupt_mode="per_call",
        ),
        # Recover from errors: a crashed tool becomes a message to the agent instead of ending the turn.
        ToolErrorMiddleware(tool_error),
    ],
)


counter_line = ""  # the counter on screen (e.g. "Checking job boards… 40/289"), updated in place


def show_progress(text: str, counter: bool):
    """Progress from a tool. A counter updates in place on the bottom line; other messages print above it."""
    global counter_line
    if counter:
        if counter_line and counter_line.split("…")[0] != text.split("…")[0]:
            print()  # a different counter: keep the finished one's final count on its own line
        counter_line = text
        print(f"\r\033[K{text}", end="", flush=True)  # \r goes back to the line start, \033[K clears it
    else:
        print(f"\r\033[K{text}\n{counter_line}", end="", flush=True)


def show(text: str):
    """Print a line, first finishing any counter so its final count stays on screen."""
    global counter_line
    if counter_line:
        print()
        counter_line = ""
    print(text, flush=True)


def run(message, config) -> list:
    """Send a message (or confirmation answers) and print progress live. Returns confirmations waiting on him."""
    # "updates": each step the agent takes. "custom": progress the tools report while they run.
    for mode, update in agent.stream(message, config, stream_mode=["updates", "custom"]):
        if mode == "custom":
            show_progress(f"    {update['text']}", update["counter"])
            continue
        if "__interrupt__" in update:
            return update["__interrupt__"]
        for msg in (update.get("model") or {}).get("messages", []):
            for call in msg.tool_calls:  # shown as soon as the agent decides, before the tool runs
                show(f"  → {call['name']}({', '.join(f'{k}={v!r}' for k, v in call['args'].items())})")
            if msg.text and not msg.tool_calls:
                show(f"\nAgent: {msg.text}\n")
    return []


def confirm(pending: list) -> dict:
    """Ask him yes/no for each permanent action waiting to run."""
    answers = {}
    for request in pending:
        print(f"\nConfirm: {request.value['description']}")
        ok = input("Go ahead? (y/n): ").strip().lower() == "y"
        answers[request.id] = {"type": "approve"} if ok else {"type": "reject", "message": "He said no."}
    return answers


HELP = """
Job agent: finds new grad SWE, Forward Deployed and AI Engineering jobs at the companies you track
(hand-picked Greenhouse/Ashby companies + YC startups in SF), and fills in the applications for you.
Just type what you want in plain English. Things it can do, with example messages:

  Find jobs
    search_open_jobs      "show me 10 forward deployed jobs in SF"
                          "AI engineer jobs posted this week, no remote"
                          "what's ready to apply to at OpenAI?"
                          Instant. Searches jobs saved by the last check (role, company, location,
                          date, ready / needs input, new only).
    check_for_new_jobs    "check for new jobs"
                          Goes to every job board for new postings and closes taken-down ones. 1-2 min.

  Apply
    apply_to_jobs         "apply to the first two"   "apply to the Middesk job"
                          Opens each form in a browser and fills it in. Asks you here about anything
                          your profile can't answer. You review and click Submit yourself, then type
                          y (submitted), s (skip) or q (stop).

  Keep track
    skip_jobs             "skip the Harper job"       permanent, asks you to confirm
    mark_submitted        "I applied to Vori on their site"   asks you to confirm
    list_submitted        "what have I applied to this week?"

  Companies
    list_companies        "which companies am I tracking?"
    add_company           "start tracking Notion"
    remove_company        "stop tracking Lyft"        asks you to confirm
    refresh_yc_startups   "look for new YC startups"  several minutes, about once a week

Tips: run "check for new jobs" every few days, then search. You can refer back to earlier results
("skip the second one"). Type help to see this again, q to quit.
"""


def main():
    config = {"configurable": {"thread_id": "terminal"}}
    print(HELP)
    while True:
        try:
            message = input("You: ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if message.lower() in ("q", "quit", "exit"):
            break
        if message.lower() in ("help", "?"):
            print(HELP)
            continue
        if not message:
            continue

        try:
            pending = run({"messages": [{"role": "user", "content": message}]}, config)
            while pending:
                pending = run(Command(resume=confirm(pending)), config)
        except Exception as e:
            print(f"\nError: {e}\n")


if __name__ == "__main__":
    main()
