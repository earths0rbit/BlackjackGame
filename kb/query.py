"""
kb/query.py — Ask questions against the personal knowledge base.

Usage:
  python kb/query.py "What temperature do I bake the sourdough?"
  python kb/query.py "Summarise my bathroom reno notes" --save
  python kb/query.py "Check furnace filter schedule" --verbose

The script loads the master _index.md (prompt-cached when using Anthropic),
then gives the LLM a read_wiki_file tool so it can selectively pull in only
the articles it needs.  This is the token-efficient core of the system.

Also importable for use in a future Slackbot:
  from kb.query import run_query
"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from kb.utils import (
    KB_PROVIDER,
    MASTER_INDEX,
    WIKI_ROOT,
    call_llm,
    ensure_directory_structure,
    get_client,
    slugify,
    supports_caching,
    write_wiki_article,
)

# ---------------------------------------------------------------------------
# System prompt
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You are a personal knowledge base assistant.

You have access to a compact index of wiki articles and a tool to read their full contents.

Strategy:
1. Read the index carefully to identify which articles are relevant to the question.
2. Use the read_wiki_file tool to load only the articles you need — be selective.
3. Answer based on what you find. If the answer is not in the knowledge base, say so clearly.
4. At the end of your answer, cite which articles you consulted (e.g. "Sources: wiki/foo.md").

Be concise and direct. Prefer bullet points for lists of facts or steps."""

# ---------------------------------------------------------------------------
# Tool definition
# ---------------------------------------------------------------------------

READ_WIKI_FILE_TOOL = {
    "name": "read_wiki_file",
    "description": (
        "Read the full content of a wiki article. "
        "Use this when the index summary suggests an article is relevant to the question. "
        "Path should be relative to wiki/, e.g. 'sourdough-bread.md' or 'home/furnace.md'."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Relative path within wiki/, e.g. 'sourdough-bread.md'",
            }
        },
        "required": ["path"],
    },
}


# ---------------------------------------------------------------------------
# Tool execution — with path traversal guard
# ---------------------------------------------------------------------------

def handle_read_wiki_file(path_str: str) -> str:
    """Read a wiki file safely, preventing path traversal."""
    try:
        requested = Path(path_str)
        resolved = (WIKI_ROOT / requested).resolve()
        wiki_resolved = WIKI_ROOT.resolve()

        if not str(resolved).startswith(str(wiki_resolved)):
            return f"[error] Path traversal not allowed: {path_str}"

        if not resolved.exists():
            return f"[error] File not found: {path_str}"

        if resolved.is_dir():
            # List the directory contents as a helpful fallback
            files = [f.name for f in resolved.iterdir() if f.is_file()]
            return f"[directory] Contents of {path_str}:\n" + "\n".join(files)

        return resolved.read_text(encoding="utf-8")
    except Exception as exc:
        return f"[error] Could not read file: {exc}"


# ---------------------------------------------------------------------------
# Build the initial messages with optional prompt caching
# ---------------------------------------------------------------------------

def build_messages(index_content: str, question: str) -> list[dict]:
    """
    Construct the messages list.
    When using Anthropic, the index block gets cache_control so it is
    reused across multiple queries without paying full input token cost.
    """
    index_block: dict = {
        "type": "text",
        "text": f"<knowledge_index>\n{index_content}\n</knowledge_index>",
    }
    if supports_caching():
        index_block["cache_control"] = {"type": "ephemeral"}

    return [
        {
            "role": "user",
            "content": [
                index_block,
                {"type": "text", "text": f"Question: {question}"},
            ],
        }
    ]


# ---------------------------------------------------------------------------
# Agentic query loop
# ---------------------------------------------------------------------------

def run_query(
    client,
    question: str,
    verbose: bool = False,
) -> tuple[str, dict]:
    """
    Core query function — also importable for use by a Slackbot or other callers.

    Returns (answer_text, usage_totals).
    usage_totals has keys "input" and "output" summed across all LLM calls.
    """
    if not MASTER_INDEX.exists():
        return (
            "[error] No knowledge base found. Run `python kb/ingest.py` first.",
            {"input": 0, "output": 0},
        )

    index_content = MASTER_INDEX.read_text(encoding="utf-8")
    article_count = index_content.count("\n- [")

    if verbose:
        cache_note = "(will be cached)" if supports_caching() else "(no caching — Ollama)"
        print(f"[query] Index loaded: {article_count} article(s) {cache_note}")

    messages = build_messages(index_content, question)
    total_usage = {"input": 0, "output": 0}
    files_loaded: list[str] = []

    while True:
        result = call_llm(
            client,
            messages,
            tools=[READ_WIKI_FILE_TOOL],
            system=SYSTEM_PROMPT,
        )
        total_usage["input"] += result["usage"]["input"]
        total_usage["output"] += result["usage"]["output"]

        if result["stop_reason"] == "end_turn":
            return result["text"], total_usage

        # --- Handle tool calls ---
        if not result["tool_calls"]:
            # No tool calls but didn't end — return whatever text we have
            return result["text"], total_usage

        # Anthropic path: tool_calls are content blocks
        if KB_PROVIDER == "anthropic":
            assistant_turn = {"role": "assistant", "content": result["raw"].content}
            tool_results = []
            for block in result["raw"].content:
                if block.type != "tool_use":
                    continue
                if block.name == "read_wiki_file":
                    path_arg = block.input.get("path", "")
                    if verbose:
                        print(f"[query] Loading: wiki/{path_arg}")
                    files_loaded.append(path_arg)
                    file_content = handle_read_wiki_file(path_arg)
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": file_content,
                    })
            messages.append(assistant_turn)
            messages.append({"role": "user", "content": tool_results})

        # Ollama/OpenAI path: tool_calls are ChatCompletionMessageToolCall objects
        else:
            # Append assistant message with tool_calls
            assistant_msg: dict = {
                "role": "assistant",
                "content": result["text"] or None,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in result["tool_calls"]
                ],
            }
            messages.append(assistant_msg)

            for tc in result["tool_calls"]:
                if tc.function.name == "read_wiki_file":
                    try:
                        args = json.loads(tc.function.arguments)
                    except json.JSONDecodeError:
                        args = {}
                    path_arg = args.get("path", "")
                    if verbose:
                        print(f"[query] Loading: wiki/{path_arg}")
                    files_loaded.append(path_arg)
                    file_content = handle_read_wiki_file(path_arg)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": file_content,
                    })

    # unreachable, but satisfies linters
    return "", total_usage


# ---------------------------------------------------------------------------
# Save result
# ---------------------------------------------------------------------------

def save_result(question: str, answer: str) -> Path:
    """Write the Q&A result to wiki/queries/YYYY-MM-DD-<slug>.md"""
    today = date.today().isoformat()
    filename = f"queries/{today}-{slugify(question[:60])}.md"
    content = (
        f"---\n"
        f"title: \"{question[:80]}\"\n"
        f"type: query\n"
        f"date: {today}\n"
        f"---\n\n"
        f"## Question\n\n{question}\n\n"
        f"## Answer\n\n{answer}\n"
    )
    dest = write_wiki_article(filename, content)
    return dest


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Ask questions against your personal knowledge base."
    )
    parser.add_argument("question", help="Natural language question.")
    parser.add_argument(
        "--save", action="store_true",
        help="Save the answer as a wiki article in wiki/queries/.",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true",
        help="Print which files are loaded and token usage.",
    )
    args = parser.parse_args()

    ensure_directory_structure()
    client = get_client()

    answer, usage = run_query(client, args.question, verbose=args.verbose)

    print("\n" + answer)

    if args.verbose:
        print(
            f"\n[query] Total tokens — input: {usage['input']}, output: {usage['output']}"
        )

    if args.save:
        dest = save_result(args.question, answer)
        print(f"\n[query] Answer saved to: {dest.relative_to(Path.cwd())}")


if __name__ == "__main__":
    main()
