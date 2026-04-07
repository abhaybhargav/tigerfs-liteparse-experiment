import asyncio
import json
import logging
import os
import time
import uuid
import shutil
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, UploadFile, File, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from liteparse import LiteParse

from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    UserMessage,
    TextBlock,
    ToolUseBlock,
    ToolResultBlock,
    ThinkingBlock,
)
from dotenv import load_dotenv

logger = logging.getLogger("docsum.agent")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")

load_dotenv()

UPLOAD_DIR = Path("uploads")
UPLOAD_DIR.mkdir(exist_ok=True)

FILES_MOUNT_PATH = os.environ.get("TIGERFS_FILES_MOUNT", "/tmp/tigerfs_files")
DATA_MOUNT_PATH = os.environ.get("TIGERFS_DATA_MOUNT", "/tmp/tigerfs_docs")
PROJECT_DIR = Path(__file__).resolve().parent

jobs: dict[str, dict] = {}
chat_sessions: dict[str, dict] = {}
data_explorer_sessions: dict[str, dict] = {}
MEMORY_DIR = PROJECT_DIR / "memory"
MEMORY_DIR.mkdir(exist_ok=True)

DATA_TABLES = ["users", "products", "orders", "payments"]


@asynccontextmanager
async def lifespan(application: FastAPI):
    ensure_tigerfs_app()
    yield


app = FastAPI(title="DocSum — Document Summarizer with TigerFS", lifespan=lifespan)
templates = Jinja2Templates(directory="templates")


def ensure_tigerfs_app():
    """Create the TigerFS markdown app 'docs' if it doesn't exist yet."""
    docs_dir = Path(FILES_MOUNT_PATH) / "docs"
    if not docs_dir.exists():
        build_path = Path(FILES_MOUNT_PATH) / ".build" / "docs"
        with open(build_path, "w") as f:
            f.write("markdown")


def parse_document(file_path: Path) -> str:
    """Parse a document to text using LiteParse."""
    parser = LiteParse()
    result = parser.parse(str(file_path), ocr_enabled=False)
    return result.text


def store_in_tigerfs(filename: str, content: str) -> Path:
    """Write parsed markdown into the TigerFS file-first docs directory."""
    stem = Path(filename).stem
    md_filename = f"{stem}.md"
    target = Path(FILES_MOUNT_PATH) / "docs" / md_filename
    with open(target, "w") as f:
        f.write(f"---\ntitle: {stem}\nsource: {filename}\n---\n\n{content}")
    return target


def _log_and_track(job: dict, kind: str, detail: str):
    """Log to console and append to the job's step log for the UI."""
    logger.info(f"    [{kind}] {detail}")
    job["steps"].append({"kind": kind, "detail": detail, "ts": time.time()})


def _process_content_block(block, job: dict):
    """Log a single content block and track it in the job."""
    if isinstance(block, TextBlock):
        preview = block.text[:300].replace("\n", " ")
        _log_and_track(job, "Text", preview + ("..." if len(block.text) > 300 else ""))
    elif isinstance(block, ToolUseBlock):
        input_str = json.dumps(block.input, default=str)[:200]
        _log_and_track(job, "ToolUse", f"{block.name} — {input_str}")
    elif isinstance(block, ToolResultBlock):
        content_preview = str(block.content)[:200].replace("\n", " ") if block.content else "(empty)"
        prefix = "ToolResult ERROR" if block.is_error else "ToolResult"
        _log_and_track(job, prefix, content_preview)
    elif isinstance(block, ThinkingBlock):
        text = block.thinking[:200].replace("\n", " ") if hasattr(block, "thinking") and block.thinking else ""
        _log_and_track(job, "Thinking", text)
    else:
        _log_and_track(job, type(block).__name__, str(block)[:200])


async def _run_agent_task(job_id: str, doc_path: str):
    """Background coroutine: runs the agent and writes progress into jobs[job_id]."""
    job = jobs[job_id]
    prompt = (
        f"Read the file at {doc_path} using the TigerFS skill. "
        f"Then produce a concise, structured summary of the document's contents. "
        f"Include: a one-paragraph overview, the key topics or sections, "
        f"and any notable entities (people, organizations, dates, etc.). "
        f"Return ONLY the summary text, no preamble."
    )

    options = ClaudeAgentOptions(
        cwd=str(PROJECT_DIR),
        setting_sources=["project"],
        allowed_tools=["Skill", "Read", "Glob", "Grep"],
        permission_mode="bypassPermissions",
        max_turns=10,
    )

    logger.info("=" * 60)
    logger.info(f"[Job {job_id}] Starting agent — doc: {doc_path}")
    logger.info("=" * 60)

    turn = 0
    try:
        async with ClaudeSDKClient(options=options) as client:
            await client.query(prompt)

            async for message in client.receive_response():
                if isinstance(message, AssistantMessage):
                    turn += 1
                    job["turn"] = turn
                    logger.info(f"--- Turn {turn} (model={message.model}, stop={message.stop_reason}) ---")
                    for block in message.content:
                        _process_content_block(block, job)

                elif isinstance(message, UserMessage):
                    logger.info("--- User/ToolResult ---")
                    for block in message.content:
                        _process_content_block(block, job)

                elif isinstance(message, SystemMessage):
                    logger.info("--- System Message ---")

                elif isinstance(message, ResultMessage):
                    cost = message.cost_usd if hasattr(message, "cost_usd") else None
                    logger.info(f"--- Result (cost=${cost}) ---")
                    job["result"] = message.result or ""
                    job["cost_usd"] = cost

        job["status"] = "done"
    except Exception as e:
        logger.exception(f"[Job {job_id}] Agent failed")
        job["status"] = "error"
        job["error"] = str(e)

    logger.info(f"[Job {job_id}] Finished — status={job['status']}, summary_len={len(job.get('result', ''))}")


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    docs_dir = Path(FILES_MOUNT_PATH) / "docs"
    documents = []
    if docs_dir.exists():
        for f in sorted(docs_dir.glob("*.md")):
            documents.append(f.name)
    return templates.TemplateResponse(request, "index.html", {"documents": documents})


@app.post("/upload")
async def upload(request: Request, file: UploadFile = File(...)):
    file_id = uuid.uuid4().hex[:8]
    ext = Path(file.filename).suffix
    saved_name = f"{file_id}{ext}"
    saved_path = UPLOAD_DIR / saved_name

    with open(saved_path, "wb") as f:
        shutil.copyfileobj(file.file, f)

    parsed_text = parse_document(saved_path)
    tigerfs_path = store_in_tigerfs(file.filename, parsed_text)

    return templates.TemplateResponse(request, "uploaded.html", {
        "original_name": file.filename,
        "tigerfs_path": str(tigerfs_path),
        "preview": parsed_text[:2000],
        "doc_name": tigerfs_path.name,
    })


@app.get("/summarize/{doc_name}", response_class=HTMLResponse)
async def summarize(request: Request, doc_name: str):
    doc_path = str(Path(FILES_MOUNT_PATH) / "docs" / doc_name)
    job_id = uuid.uuid4().hex[:10]
    jobs[job_id] = {
        "status": "running",
        "doc_name": doc_name,
        "steps": [],
        "turn": 0,
        "result": None,
        "error": None,
        "cost_usd": None,
        "started": time.time(),
    }
    asyncio.create_task(_run_agent_task(job_id, doc_path))
    return templates.TemplateResponse(request, "progress.html", {
        "doc_name": doc_name,
        "job_id": job_id,
    })


@app.get("/job/{job_id}/status")
async def job_status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    recent_steps = [
        {"kind": s["kind"], "detail": s["detail"][:200]}
        for s in job["steps"][-15:]
    ]
    return JSONResponse({
        "status": job["status"],
        "turn": job["turn"],
        "steps": recent_steps,
        "elapsed": round(time.time() - job["started"], 1),
    })


@app.get("/job/{job_id}/result", response_class=HTMLResponse)
async def job_result(request: Request, job_id: str):
    job = jobs.get(job_id)
    if not job:
        return templates.TemplateResponse(request, "summary.html", {
            "doc_name": "Unknown",
            "summary": "Job not found.",
        })
    summary = job.get("result") or job.get("error") or "Agent did not return a summary."
    return templates.TemplateResponse(request, "summary.html", {
        "doc_name": job["doc_name"],
        "summary": summary,
    })


@app.get("/view/{doc_name}", response_class=HTMLResponse)
async def view_doc(request: Request, doc_name: str):
    doc_path = Path(FILES_MOUNT_PATH) / "docs" / doc_name
    content = ""
    if doc_path.exists():
        content = doc_path.read_text()
    return templates.TemplateResponse(request, "view.html", {
        "doc_name": doc_name,
        "content": content,
    })


# ---------------------------------------------------------------------------
# Chat with your document
# ---------------------------------------------------------------------------

def _get_or_create_chat(doc_name: str) -> dict:
    if doc_name not in chat_sessions:
        chat_sessions[doc_name] = {
            "messages": [],
            "agent_status": "idle",
            "agent_steps": [],
        }
    return chat_sessions[doc_name]


def _memory_file_for(doc_name: str) -> str:
    safe = doc_name.replace("/", "_").replace("..", "_")
    return str(MEMORY_DIR / f"{safe}.memory.jsonl")


async def _run_chat_agent(doc_name: str, user_message: str):
    """Run a chat turn: reads the document via TigerFS, uses memory MCP for context."""
    session = _get_or_create_chat(doc_name)
    session["agent_status"] = "running"
    session["agent_steps"] = []

    doc_path = str(Path(FILES_MOUNT_PATH) / "docs" / doc_name)
    memory_file = _memory_file_for(doc_name)

    history_block = ""
    recent = session["messages"][-20:]
    if recent:
        lines = []
        for m in recent:
            role = "User" if m["role"] == "user" else "Assistant"
            lines.append(f"{role}: {m['text']}")
        history_block = "Recent conversation:\n" + "\n".join(lines) + "\n\n"

    prompt = (
        f"{history_block}"
        f"The user is chatting about the document at {doc_path}. "
        f"Use the TigerFS skill to read the document if needed. "
        f"Use the memory MCP tools (create_entities, add_observations, search_nodes, read_graph) "
        f"to store and recall key facts, entities, and topics from the document and conversation. "
        f"At the start of each turn, search your memory for relevant context before answering.\n\n"
        f"User message: {user_message}"
    )

    options = ClaudeAgentOptions(
        cwd=str(PROJECT_DIR),
        setting_sources=["project"],
        allowed_tools=[
            "Skill", "Read", "Glob", "Grep",
            "mcp__memory__create_entities",
            "mcp__memory__create_relations",
            "mcp__memory__add_observations",
            "mcp__memory__delete_entities",
            "mcp__memory__delete_observations",
            "mcp__memory__delete_relations",
            "mcp__memory__read_graph",
            "mcp__memory__search_nodes",
            "mcp__memory__open_nodes",
        ],
        permission_mode="bypassPermissions",
        max_turns=15,
        mcp_servers={
            "memory": {
                "type": "stdio",
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-memory"],
                "env": {"MEMORY_FILE_PATH": memory_file},
            }
        },
    )

    logger.info(f"[Chat {doc_name}] User: {user_message[:100]}")

    assistant_text = ""
    job_proxy = {"steps": session["agent_steps"], "turn": 0}

    try:
        async with ClaudeSDKClient(options=options) as client:
            await client.query(prompt)

            async for message in client.receive_response():
                if isinstance(message, AssistantMessage):
                    job_proxy["turn"] += 1
                    logger.info(f"[Chat {doc_name}] --- Turn {job_proxy['turn']} ---")
                    for block in message.content:
                        _process_content_block(block, job_proxy)
                        if isinstance(block, TextBlock):
                            assistant_text += block.text

                elif isinstance(message, UserMessage):
                    for block in message.content:
                        _process_content_block(block, job_proxy)

                elif isinstance(message, ResultMessage):
                    if message.result and not assistant_text:
                        assistant_text = message.result

    except Exception as e:
        logger.exception(f"[Chat {doc_name}] Agent error")
        assistant_text = f"Error: {e}"

    if not assistant_text:
        assistant_text = "(The agent did not produce a text response.)"

    session["messages"].append({"role": "assistant", "text": assistant_text})
    session["agent_status"] = "idle"
    logger.info(f"[Chat {doc_name}] Assistant: {assistant_text[:120]}...")


@app.get("/chat/{doc_name}", response_class=HTMLResponse)
async def chat_page(request: Request, doc_name: str):
    _get_or_create_chat(doc_name)
    return templates.TemplateResponse(request, "chat.html", {"doc_name": doc_name})


@app.post("/chat/{doc_name}/send")
async def chat_send(request: Request, doc_name: str):
    body = await request.json()
    user_msg = body.get("message", "").strip()
    if not user_msg:
        return JSONResponse({"error": "empty message"}, status_code=400)

    session = _get_or_create_chat(doc_name)
    if session["agent_status"] == "running":
        return JSONResponse({"error": "agent is still responding"}, status_code=409)

    session["messages"].append({"role": "user", "text": user_msg})
    asyncio.create_task(_run_chat_agent(doc_name, user_msg))
    return JSONResponse({"ok": True})


@app.get("/chat/{doc_name}/messages")
async def chat_messages(doc_name: str):
    session = _get_or_create_chat(doc_name)
    recent_steps = [
        {"kind": s["kind"], "detail": s["detail"][:200]}
        for s in session["agent_steps"][-10:]
    ]
    return JSONResponse({
        "messages": session["messages"],
        "agent_status": session["agent_status"],
        "steps": recent_steps,
    })


# ---------------------------------------------------------------------------
# Data Explorer — query users, orders, products, payments via TigerFS
# ---------------------------------------------------------------------------

def _get_or_create_data_session(session_id: str) -> dict:
    if session_id not in data_explorer_sessions:
        data_explorer_sessions[session_id] = {
            "messages": [],
            "agent_status": "idle",
            "agent_steps": [],
        }
    return data_explorer_sessions[session_id]


def _build_data_explorer_prompt(user_message: str, session: dict) -> str:
    history_block = ""
    recent = session["messages"][-20:]
    if recent:
        lines = []
        for m in recent:
            role = "User" if m["role"] == "user" else "Assistant"
            lines.append(f"{role}: {m['text']}")
        history_block = "Recent conversation:\n" + "\n".join(lines) + "\n\n"

    return (
        f"{history_block}"
        f"You are a data analyst assistant. You answer questions by querying a live "
        f"PostgreSQL database mounted via TigerFS at {DATA_MOUNT_PATH}.\n\n"
        f"Available tables: {', '.join(DATA_TABLES)}.\n\n"
        f"HOW TO QUERY (TigerFS data-first mode — every path is a real file you can Read):\n"
        f"  Row count:        Read \"{DATA_MOUNT_PATH}/<table>/.info/count\"\n"
        f"  Schema:           Read \"{DATA_MOUNT_PATH}/<table>/.info/schema\"\n"
        f"  Single row:       Read \"{DATA_MOUNT_PATH}/<table>/<id>.json\"\n"
        f"  Single column:    Read \"{DATA_MOUNT_PATH}/<table>/<id>/<column>.txt\"\n"
        f"  Bulk export:      Read \"{DATA_MOUNT_PATH}/<table>/.export/json\"  (also csv, tsv)\n"
        f"  With headers:     Read \"{DATA_MOUNT_PATH}/<table>/.export/.with-headers/csv\"\n"
        f"  Index lookup:     Read \"{DATA_MOUNT_PATH}/<table>/.by/<column>/<value>/.export/json\"\n"
        f"  Filter:           Read \"{DATA_MOUNT_PATH}/<table>/.filter/<column>/<value>/.export/json\"\n"
        f"  Sort + limit:     Read \"{DATA_MOUNT_PATH}/<table>/.order/<column>/.last/<N>/.export/json\"\n"
        f"  Column select:    Read \"{DATA_MOUNT_PATH}/<table>/.columns/<c1>,<c2>/.export/json\"\n"
        f"  Random sample:    Read \"{DATA_MOUNT_PATH}/<table>/.sample/<N>/.export/json\"\n"
        f"  Chained example:  Read \"{DATA_MOUNT_PATH}/orders/.by/status/completed/.order/total/.last/5/.columns/id,total,user_id/.export/json\"\n\n"
        f"RULES:\n"
        f"- Always check .info/count before exporting large tables.\n"
        f"- Use .by/ or .filter/ to push filtering into the database.\n"
        f"- Chain pipeline segments freely — they compile to one SQL query.\n"
        f"- For joins (e.g. user name for an order), query each table separately and correlate in your answer.\n"
        f"- Present results clearly with markdown tables when appropriate.\n"
        f"- If the user asks something not answerable from these tables, say so.\n\n"
        f"User question: {user_message}"
    )


async def _run_data_explorer_agent(session_id: str, user_message: str):
    session = _get_or_create_data_session(session_id)
    session["agent_status"] = "running"
    session["agent_steps"] = []

    prompt = _build_data_explorer_prompt(user_message, session)

    options = ClaudeAgentOptions(
        cwd=str(PROJECT_DIR),
        setting_sources=["project"],
        allowed_tools=["Skill", "Read", "Glob", "Grep"],
        permission_mode="bypassPermissions",
        max_turns=15,
    )

    logger.info(f"[DataExplorer {session_id}] User: {user_message[:100]}")

    assistant_text = ""
    job_proxy = {"steps": session["agent_steps"], "turn": 0}

    try:
        async with ClaudeSDKClient(options=options) as client:
            await client.query(prompt)

            async for message in client.receive_response():
                if isinstance(message, AssistantMessage):
                    job_proxy["turn"] += 1
                    logger.info(f"[DataExplorer] --- Turn {job_proxy['turn']} ---")
                    for block in message.content:
                        _process_content_block(block, job_proxy)
                        if isinstance(block, TextBlock):
                            assistant_text += block.text

                elif isinstance(message, UserMessage):
                    for block in message.content:
                        _process_content_block(block, job_proxy)

                elif isinstance(message, ResultMessage):
                    if message.result and not assistant_text:
                        assistant_text = message.result

    except Exception as e:
        logger.exception(f"[DataExplorer {session_id}] Agent error")
        assistant_text = f"Error: {e}"

    if not assistant_text:
        assistant_text = "(The agent did not produce a response.)"

    session["messages"].append({"role": "assistant", "text": assistant_text})
    session["agent_status"] = "idle"
    logger.info(f"[DataExplorer {session_id}] Assistant: {assistant_text[:120]}...")


@app.get("/data-explorer", response_class=HTMLResponse)
async def data_explorer_page(request: Request):
    tables_info = {}
    for table in DATA_TABLES:
        count_path = Path(DATA_MOUNT_PATH) / table / ".info" / "count"
        try:
            tables_info[table] = int(count_path.read_text().strip())
        except Exception:
            tables_info[table] = "?"
    return templates.TemplateResponse(request, "data_explorer.html", {
        "tables": tables_info,
        "session_id": uuid.uuid4().hex[:12],
    })


@app.post("/data-explorer/{session_id}/send")
async def data_explorer_send(request: Request, session_id: str):
    body = await request.json()
    user_msg = body.get("message", "").strip()
    if not user_msg:
        return JSONResponse({"error": "empty message"}, status_code=400)

    session = _get_or_create_data_session(session_id)
    if session["agent_status"] == "running":
        return JSONResponse({"error": "agent is still responding"}, status_code=409)

    session["messages"].append({"role": "user", "text": user_msg})
    asyncio.create_task(_run_data_explorer_agent(session_id, user_msg))
    return JSONResponse({"ok": True})


@app.get("/data-explorer/{session_id}/messages")
async def data_explorer_messages(session_id: str):
    session = _get_or_create_data_session(session_id)
    recent_steps = [
        {"kind": s["kind"], "detail": s["detail"][:200]}
        for s in session["agent_steps"][-10:]
    ]
    return JSONResponse({
        "messages": session["messages"],
        "agent_status": session["agent_status"],
        "steps": recent_steps,
    })


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
