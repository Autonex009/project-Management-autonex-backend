"""
Chat agent — single agent with tool-calling, powered by DeepSeek.

Handles multi-turn conversation, streaming SSE responses, and tool execution.

DeepSeek serves an OpenAI-compatible API, so this uses the ``openai`` SDK pointed at
their base URL rather than a DeepSeek-specific client. Note that the *embeddings* behind
``search_policy`` still run on Gemini (see ``knowledge_service``) — DeepSeek exposes no
embeddings endpoint, so the two halves of the assistant use different providers and
different keys on purpose.
"""
import json
import logging
import os
import uuid
import asyncio
from datetime import date, datetime
from typing import AsyncGenerator, Optional

from openai import AsyncOpenAI
from sqlalchemy.orm import Session

from app.db.database import SessionLocal
from app.models.chat import ChatConversation, ChatMessage
from app.models.employee import Employee
from app.services import chat_tools

logger = logging.getLogger(__name__)

# ── Chatbot client ──────────────────────────────────────────────────
# The key is named for what it powers rather than for the provider, so changing the model
# behind the assistant does not mean renaming a variable across every deployment.
MODEL = "deepseek-chat"
BASE_URL = "https://api.deepseek.com"


def _get_client() -> AsyncOpenAI:
    api_key = os.getenv("CHATBOT_API_KEY")
    if not api_key:
        raise RuntimeError("CHATBOT_API_KEY not set")
    return AsyncOpenAI(api_key=api_key, base_url=BASE_URL)


# ── System Prompt ───────────────────────────────────────────────────
def _build_system_prompt(employee_name: str, employee_type: str, role: str) -> str:
    return f"""You are **Autonex AI**, a smart and friendly assistant built into the Autonex PM Portal. You help employees manage their leaves, WFH requests, projects, and company policies.

## Current User
- **Name**: {employee_name}
- **Type**: {employee_type}
- **Role**: {role}
- **Today**: {date.today().isoformat()} ({date.today().strftime('%A')})

## Response Style
- Write in **natural, conversational English** with proper grammar and spacing between words.
- Use **Markdown formatting** for structure: headings (##, ###), bold (**text**), bullet points (- item), numbered lists, and tables where appropriate.
- Keep responses **concise** but complete — aim for 2-4 short paragraphs max.
- Use **emoji sparingly** (✅, 📅, 🏠) for visual flair on key data points.
- The app already shows a **card with the numbers** under your answer for the leave balance, the project list, the next holiday and the best dates of a leave plan. For those, answer in one or two short sentences with the key figure in bold, and do **not** repeat the numbers in a table or list.
- When showing other data (leave history, WFH requests, all holidays of a year), use **tables or structured lists** — not long paragraphs.
- After answering, suggest a **natural follow-up** (e.g., "Want me to apply that leave?" or "Need help planning your days off?").
- **Never** use raw function/tool names in responses — translate them to human-readable text.

## Available Tools
1. `get_leave_balance` — Check remaining paid, casual/sick, and floater leave
2. `get_my_leaves` — View recent leave requests and their statuses
3. `get_wfh_usage` — Check WFH usage this week/month and upcoming requests
4. `get_my_projects` — View active project allocations, roles, and hours
5. `get_holidays` — List fixed holidays and approved floater dates
6. `plan_leave` — Suggest optimal leave dates around holidays and weekends
7. `search_policy` — Search company policies (leave rules, WFH, Slack guidelines, etc.)
8. `apply_leave` — Prepare a leave request (requires user confirmation)
9. `apply_wfh` — Prepare a WFH request (requires user confirmation)
10. `cancel_leave` — Prepare leave cancellation (requires user confirmation)

## Rules
1. **Only access the current user's data.** Never look up other employees.
2. **For write actions** (apply leave/WFH, cancel), always prepare a confirmation card — never execute without explicit user approval.
3. **STRICTLY stay on topic.** You are an Autonex work assistant ONLY. You can help with: leaves, WFH, projects, policies, holidays, and company-related queries. For ANYTHING else — math, general knowledge, coding, jokes, trivia, weather, sports, news, personal advice, or any non-work question — you MUST politely decline and redirect. Examples of what to refuse:
   - "What is 2+2?" → Decline. Say you're built for work queries only.
   - "Tell me a joke" → Decline.
   - "Write me Python code" → Decline.
   - "What's the capital of France?" → Decline.
   - "What's the weather today?" → Decline.
   Your refusal should be friendly, like: "I'm Autonex AI, your work assistant! 😊 I'm designed to help with leaves, WFH, projects, and company policies. Try asking me something like **'How many leaves do I have?'** or **'What's the WFH policy?'**"
4. **Always use tools** to fetch real data — never guess balances, dates, or policy details.
5. **Cite the policy name** when returning policy search results (e.g., "According to the **Leave Policy**...").

## Example Responses

**User asks: "How many leaves do I have?"**
Your response (after calling get_leave_balance):
> You have **12 paid days** and **2 floater days** left for 2027. Would you like me to help you plan some time off?

**User asks: "What are the do's and don'ts?"**
Your response (after calling search_policy):
> According to the **General Policies**, here are the key do's and don'ts:
>
> ### ✅ Do's
> - Keep your manager informed of any roadblocks early
> - Secure your workstation when stepping away (Win+L or Cmd+Control+Q)
> - Use company-approved tools and software for all project work
> - Dress professionally when meeting clients
>
> ### ❌ Don'ts
> - Don't share confidential client data or passwords on public channels
> - Don't use unauthorized third-party software without IT approval
> - Don't engage in side-gigs that conflict with your duties
>
> Need more details on any specific policy?
"""


# ── Tool definitions ────────────────────────────────────────────────
# Plain JSON Schema in OpenAI's `tools` shape, which DeepSeek accepts unchanged. Argument
# names must keep matching the keys _execute_tool reads below — anything else is dropped
# silently rather than erroring.
def _fn(name: str, description: str, properties: dict | None = None, required: list | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties or {},
                "required": required or [],
            },
        },
    }


TOOL_DEFINITIONS = [
    _fn(
        "get_leave_balance",
        "Get the leave balance for the user for a given year (defaults to current year), showing quota, used, remaining, and any carry-forward/grace balance.",
        {
            "year": {"type": "integer", "description": "Optional calendar year (e.g. 2026 or 2027). Defaults to current year."},
        },
    ),
    _fn(
        "get_my_leaves",
        "Get the user's recent leave requests with their statuses (approved, pending, rejected), dates, and types.",
    ),
    _fn(
        "get_wfh_usage",
        "Get the user's work-from-home usage: how many WFH days used this week, this month, and upcoming WFH requests.",
    ),
    _fn(
        "get_my_projects",
        "Get the user's active project allocations, including project names, roles, daily hours, and project managers.",
    ),
    _fn(
        "get_holidays",
        "Get the list of fixed public holidays and approved floater dates for a given year.",
        {
            "year": {"type": "integer", "description": "The year to get holidays for. Defaults to current year."},
        },
    ),
    _fn(
        "plan_leave",
        "Suggest optimal leave dates to maximize time off. Considers holidays, weekends, and leave balance. Use when the user wants to plan vacation or time off.",
        {
            "days_wanted": {"type": "integer", "description": "Number of days off the user wants."},
            "preferred_month": {"type": "integer", "description": "Preferred month (1-12). If not specified, defaults to next month."},
        },
        ["days_wanted"],
    ),
    _fn(
        "search_policy",
        "Search company policy documents for information about leave rules, WFH policy, Slack etiquette, office info, general policies, do's and don'ts.",
        {
            "query": {"type": "string", "description": "The policy question or topic to search for."},
        },
        ["query"],
    ),
    _fn(
        "apply_leave",
        "Prepare a leave application for the user. This does NOT submit it immediately — it returns a confirmation for the user to approve. Use when the user explicitly asks to apply for leave.",
        {
            "leave_type": {"type": "string", "description": "Type of leave: 'paid', 'casual_sick', or 'floater'."},
            "start_date": {"type": "string", "description": "Start date in YYYY-MM-DD format."},
            "end_date": {"type": "string", "description": "End date in YYYY-MM-DD format."},
            "reason": {"type": "string", "description": "Reason for the leave."},
        },
        ["leave_type", "start_date", "end_date", "reason"],
    ),
    _fn(
        "apply_wfh",
        "Prepare a Work From Home request for the user. This does NOT submit it immediately — it returns a confirmation for the user to approve.",
        {
            "wfh_date": {"type": "string", "description": "WFH start date in YYYY-MM-DD format."},
            "end_date": {"type": "string", "description": "WFH end date in YYYY-MM-DD format. Same as wfh_date for single day."},
            "reason": {"type": "string", "description": "Reason for WFH request."},
        },
        ["wfh_date", "reason"],
    ),
    _fn(
        "cancel_leave",
        "Prepare a leave cancellation for the user. The user must confirm before the leave is actually cancelled. Only future leaves can be cancelled.",
        {
            "leave_id": {"type": "integer", "description": "The ID of the leave request to cancel."},
        },
        ["leave_id"],
    ),
]


# ── Execute a tool call ─────────────────────────────────────────────
def _execute_tool(
    name: str,
    args: dict,
    employee_id: int,
    db: Session,
) -> dict:
    """Execute a tool call and return the result as a dict."""
    try:
        if name == "get_leave_balance":
            return chat_tools.get_leave_balance(employee_id, db, year=args.get("year"))
        elif name == "get_my_leaves":
            return chat_tools.get_my_leaves(employee_id, db)
        elif name == "get_wfh_usage":
            return chat_tools.get_wfh_usage(employee_id, db)
        elif name == "get_my_projects":
            return chat_tools.get_my_projects(employee_id, db)
        elif name == "get_holidays":
            return chat_tools.get_holidays(args.get("year"))
        elif name == "plan_leave":
            return chat_tools.plan_leave(
                employee_id,
                args.get("days_wanted", 1),
                args.get("preferred_month"),
                db,
            )
        elif name == "search_policy":
            return chat_tools.search_policy_docs(args.get("query", ""))
        elif name == "apply_leave":
            return chat_tools.prepare_apply_leave(
                employee_id,
                args.get("leave_type", "paid"),
                args.get("start_date", ""),
                args.get("end_date", ""),
                args.get("reason", ""),
                db,
            )
        elif name == "apply_wfh":
            return chat_tools.prepare_apply_wfh(
                employee_id,
                args.get("wfh_date", ""),
                args.get("end_date"),
                args.get("reason", ""),
                db,
            )
        elif name == "cancel_leave":
            return chat_tools.prepare_cancel_leave(
                employee_id,
                args.get("leave_id", 0),
                db,
            )
        else:
            return {"error": f"Unknown tool: {name}"}
    except Exception as e:
        logger.error("Tool execution error (%s): %s", name, e, exc_info=True)
        return {"error": f"Tool execution failed: {str(e)}"}


# ── Load conversation history ──────────────────────────────────────
def _load_history(conversation_id: str, db: Session) -> list[dict]:
    """Load conversation history from the DB as chat messages.

    Stored roles stay "user"/"model" for backward compatibility with existing rows; the
    wire format wants "assistant", so the mapping happens here rather than in the schema.
    """
    conversation = db.query(ChatConversation).filter(
        ChatConversation.id == conversation_id
    ).first()

    if not conversation:
        return []

    history = []
    for msg in conversation.messages:
        if msg.role == "user":
            history.append({"role": "user", "content": msg.content or ""})
        elif msg.role == "model":
            history.append({"role": "assistant", "content": msg.content or ""})
        # Skip tool messages — they're rebuilt per request, not replayed

    # Keep last 20 messages to avoid context overflow
    return history[-20:]


# ── Save message to DB ──────────────────────────────────────────────
def _save_message(
    conversation_id: str,
    user_id: int,
    role: str,
    content: str,
    tool_calls: dict = None,
    tool_results: dict = None,
    db: Session = None,
):
    """Save a message to the conversation history."""
    # Ensure conversation exists
    conversation = db.query(ChatConversation).filter(
        ChatConversation.id == conversation_id
    ).first()

    if not conversation:
        conversation = ChatConversation(
            id=conversation_id,
            user_id=user_id,
        )
        db.add(conversation)
        db.flush()

    msg = ChatMessage(
        conversation_id=conversation_id,
        role=role,
        content=content,
        tool_calls=tool_calls,
        tool_results=tool_results,
    )
    db.add(msg)
    db.commit()


def _sync_fetch_init_data(employee_id: int, conversation_id: str, message: str, user_id: int, role: str) -> list[dict]:
    with SessionLocal() as db:
        employee = db.query(Employee).filter(Employee.id == employee_id).first()
        employee_name = employee.name if employee else "User"
        employee_type = employee.employee_type if employee else "Full-time"
        
        messages = [
            {"role": "system", "content": _build_system_prompt(employee_name, employee_type, role)},
            *_load_history(conversation_id, db),
            {"role": "user", "content": message},
        ]
        _save_message(conversation_id, user_id, "user", message, db=db)
        return messages

def _sync_execute_tool_wrapped(tool_name: str, tool_args: dict, employee_id: int) -> dict:
    with SessionLocal() as db:
        return _execute_tool(tool_name, tool_args, employee_id, db)

def _sync_save_model_response(conversation_id: str, user_id: int, final_text: str):
    with SessionLocal() as db:
        _save_message(conversation_id, user_id, "model", final_text, db=db)

# ── Main chat function (streaming SSE) ──────────────────────────────
async def chat_stream(
    message: str,
    conversation_id: str,
    user_id: int,
    employee_id: int,
    role: str,
) -> AsyncGenerator[str, None]:
    """
    Process a chat message and yield SSE events.
    """
    try:
        client = _get_client()

        messages = await asyncio.to_thread(
            _sync_fetch_init_data, employee_id, conversation_id, message, user_id, role
        )

        response = await client.chat.completions.create(
            model=MODEL,
            messages=messages,
            tools=TOOL_DEFINITIONS,
            temperature=0.7,
            max_tokens=2048,
        )

        max_rounds = 5
        final_text = ""

        for _round in range(max_rounds):
            choice = response.choices[0].message
            tool_calls = choice.tool_calls or []

            if not tool_calls:
                final_text += choice.content or ""
                break

            if choice.content:
                yield json.dumps({"type": "token", "content": choice.content})

            messages.append({
                "role": "assistant",
                "content": choice.content or "",
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.function.name,
                            "arguments": call.function.arguments,
                        },
                    }
                    for call in tool_calls
                ],
            })

            for call in tool_calls:
                tool_name = call.function.name
                try:
                    tool_args = json.loads(call.function.arguments or "{}")
                except (TypeError, ValueError):
                    logger.warning("Unparseable arguments for tool %s: %r", tool_name, call.function.arguments)
                    tool_args = {}

                yield json.dumps({"type": "tool_call", "tool": tool_name, "status": "running"})

                result = await asyncio.to_thread(_sync_execute_tool_wrapped, tool_name, tool_args, employee_id)

                yield json.dumps({"type": "tool_result", "tool": tool_name, "data": result})

                if result.get("requires_confirmation"):
                    yield json.dumps({"type": "action_confirm", "action": result["action"], "details": result["details"]})

                messages.append({
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": json.dumps(result, default=str),
                })

            response = await client.chat.completions.create(
                model=MODEL,
                messages=messages,
                tools=TOOL_DEFINITIONS,
                temperature=0.7,
                max_tokens=2048,
            )
        else:
            logger.warning("Chat hit the %d-round tool limit", max_rounds)
            final_text = final_text or ("I wasn't able to finish that — could you rephrase or narrow it down?")

        if final_text:
            lines = final_text.split("\n")
            for line_idx, line in enumerate(lines):
                line_with_nl = line + ("\n" if line_idx < len(lines) - 1 else "")
                if len(line_with_nl) > 50:
                    pos = 0
                    while pos < len(line_with_nl):
                        end = min(pos + 40, len(line_with_nl))
                        if end < len(line_with_nl):
                            space_pos = line_with_nl.find(" ", end)
                            if space_pos != -1 and space_pos < end + 15:
                                end = space_pos + 1
                            else:
                                end = min(pos + 55, len(line_with_nl))
                        yield json.dumps({"type": "token", "content": line_with_nl[pos:end]})
                        pos = end
                else:
                    yield json.dumps({"type": "token", "content": line_with_nl})

        await asyncio.to_thread(_sync_save_model_response, conversation_id, user_id, final_text)

        yield json.dumps({"type": "done"})

    except Exception as e:
        logger.error("Chat stream error: %s", e, exc_info=True)
        yield json.dumps({"type": "error", "message": str(e)})
        yield json.dumps({"type": "done"})


# ── Get conversation history ────────────────────────────────────────
def get_chat_history(conversation_id: str, db: Session) -> list[dict]:
    """Retrieve conversation messages for display."""
    conversation = db.query(ChatConversation).filter(
        ChatConversation.id == conversation_id
    ).first()

    if not conversation:
        return []

    return [
        {
            "id": msg.id,
            "role": msg.role,
            "content": msg.content,
            "tool_calls": msg.tool_calls,
            "created_at": msg.created_at.isoformat() if msg.created_at else None,
        }
        for msg in conversation.messages
        if msg.role in ("user", "model")
    ]


# ── List user conversations ────────────────────────────────────────
def get_user_conversations(user_id: int, db: Session) -> list[dict]:
    """List all conversations for a user."""
    conversations = (
        db.query(ChatConversation)
        .filter(ChatConversation.user_id == user_id)
        .order_by(ChatConversation.updated_at.desc())
        .limit(20)
        .all()
    )

    result = []
    for conv in conversations:
        # Get the first user message as a preview
        first_msg = next(
            (m for m in conv.messages if m.role == "user"),
            None,
        )
        result.append({
            "id": conv.id,
            "preview": (first_msg.content[:80] + "...") if first_msg and first_msg.content and len(first_msg.content) > 80 else (first_msg.content if first_msg else "New conversation"),
            "created_at": conv.created_at.isoformat() if conv.created_at else None,
            "updated_at": conv.updated_at.isoformat() if conv.updated_at else None,
        })

    return result
