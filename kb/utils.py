"""
Shared utilities for the personal knowledge base.

Environment variables:
  KB_PROVIDER   - "anthropic" (default) or "ollama"
  KB_MODEL      - override the default model for the selected provider
  KB_PATH       - path to the knowledge_base root (default: ./knowledge_base)
  ANTHROPIC_API_KEY - required when KB_PROVIDER=anthropic
"""

import json
import os
import re
import shutil
from datetime import date
from pathlib import Path

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

KB_PROVIDER: str = os.environ.get("KB_PROVIDER", "anthropic")
KB_MODEL: str | None = os.environ.get("KB_MODEL", None)
KB_ROOT: Path = Path(os.environ.get("KB_PATH", "./knowledge_base")).resolve()
WIKI_ROOT: Path = KB_ROOT / "wiki"
RAW_ROOT: Path = KB_ROOT / "raw"
ATTACHMENTS_DIR: Path = WIKI_ROOT / "attachments"
MASTER_INDEX: Path = WIKI_ROOT / "_index.md"

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
_TEXT_EXTS = {".md", ".txt", ".rst", ".csv", ".json", ".yaml", ".yml", ".html"}


# ---------------------------------------------------------------------------
# Client / provider helpers
# ---------------------------------------------------------------------------

def get_default_model() -> str:
    if KB_MODEL:
        return KB_MODEL
    return "claude-sonnet-4-6" if KB_PROVIDER == "anthropic" else "llama3.1:8b"


def get_client():
    """Return the appropriate SDK client based on KB_PROVIDER."""
    if KB_PROVIDER == "anthropic":
        try:
            import anthropic
        except ImportError:
            raise SystemExit("[error] anthropic package not installed. Run: pip install anthropic")
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise SystemExit("[error] ANTHROPIC_API_KEY is not set.")
        return anthropic.Anthropic(api_key=api_key)

    elif KB_PROVIDER == "ollama":
        try:
            import openai
        except ImportError:
            raise SystemExit("[error] openai package not installed. Run: pip install openai")
        return openai.OpenAI(
            base_url="http://localhost:11434/v1",
            api_key="ollama",  # required by SDK but ignored by Ollama
        )

    else:
        raise SystemExit(
            f"[error] Unknown KB_PROVIDER={KB_PROVIDER!r}. Use 'anthropic' or 'ollama'."
        )


def supports_caching() -> bool:
    """Prompt caching is only available through the Anthropic API."""
    return KB_PROVIDER == "anthropic"


# ---------------------------------------------------------------------------
# LLM call adapter
# ---------------------------------------------------------------------------

def _to_openai_tools(anthropic_tools: list[dict]) -> list[dict]:
    """Convert Anthropic tool format to OpenAI function-calling format."""
    oai = []
    for t in anthropic_tools:
        oai.append({
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("input_schema", {}),
            },
        })
    return oai


def call_llm(
    client,
    messages: list[dict],
    tools: list[dict] | None = None,
    system: str = "",
    max_tokens: int = 4096,
) -> dict:
    """
    Unified LLM call that works with both Anthropic and Ollama.

    Returns a dict with:
      text        - final text response (str)
      stop_reason - "end_turn" | "tool_use"
      tool_calls  - list of tool call objects, or None
      raw         - the raw SDK response object
      usage       - {"input": int, "output": int}
    """
    model = get_default_model()

    if KB_PROVIDER == "anthropic":
        kwargs: dict = dict(
            model=model,
            max_tokens=max_tokens,
            messages=messages,
        )
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = tools
        response = client.messages.create(**kwargs)
        tool_calls = [b for b in response.content if b.type == "tool_use"]
        text = next((b.text for b in response.content if b.type == "text"), "")
        return {
            "text": text,
            "stop_reason": response.stop_reason,
            "tool_calls": tool_calls or None,
            "raw": response,
            "usage": {
                "input": response.usage.input_tokens,
                "output": response.usage.output_tokens,
            },
        }

    elif KB_PROVIDER == "ollama":
        msgs: list[dict] = []
        if system:
            msgs.append({"role": "system", "content": system})
        msgs.extend(messages)

        kwargs = dict(model=model, messages=msgs, max_tokens=max_tokens)
        if tools:
            kwargs["tools"] = _to_openai_tools(tools)

        response = client.chat.completions.create(**kwargs)
        choice = response.choices[0]
        tool_calls = choice.message.tool_calls  # list[ChatCompletionMessageToolCall] | None
        return {
            "text": choice.message.content or "",
            "stop_reason": "tool_use" if tool_calls else "end_turn",
            "tool_calls": tool_calls,
            "raw": response,
            "usage": {
                "input": response.usage.prompt_tokens,
                "output": response.usage.completion_tokens,
            },
        }

    raise SystemExit(f"[error] Unsupported KB_PROVIDER={KB_PROVIDER!r}")


# ---------------------------------------------------------------------------
# File I/O helpers
# ---------------------------------------------------------------------------

def read_file(path: Path) -> str:
    """
    Read a source file as text.
    Supports plain text, markdown, and PDF (via pypdf if installed).
    Images are not handled here — use copy_to_attachments() for those.
    """
    suffix = path.suffix.lower()

    if suffix == ".pdf":
        try:
            from pypdf import PdfReader
            reader = PdfReader(str(path))
            return "\n\n".join(page.extract_text() or "" for page in reader.pages)
        except ImportError:
            raise SystemExit(
                "[error] pypdf not installed. Run: pip install pypdf  (needed for PDF ingestion)"
            )

    if suffix in _TEXT_EXTS or suffix == "":
        return path.read_text(encoding="utf-8", errors="replace")

    if suffix in _IMAGE_EXTS:
        # Callers that handle images should use copy_to_attachments(); we return a hint.
        return f"[image file: {path.name}]"

    # Fall back to reading as text
    return path.read_text(encoding="utf-8", errors="replace")


def is_image(path: Path) -> bool:
    return path.suffix.lower() in _IMAGE_EXTS


def copy_to_attachments(src: Path) -> str:
    """
    Copy an image file into wiki/attachments/ and return the Obsidian embed string.
    Returns e.g. '![[attachments/screenshot.png]]'
    """
    ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
    dest = ATTACHMENTS_DIR / src.name
    shutil.copy2(src, dest)
    return f"![[attachments/{src.name}]]"


def write_wiki_article(filename: str, content: str) -> Path:
    """
    Write content to wiki/<filename>, creating parent dirs as needed.
    Returns the absolute path written.
    """
    WIKI_ROOT.mkdir(parents=True, exist_ok=True)
    dest = WIKI_ROOT / filename
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding="utf-8")
    return dest


# ---------------------------------------------------------------------------
# Index management
# ---------------------------------------------------------------------------

def parse_index(index_path: Path) -> list[dict]:
    """
    Parse an _index.md into a list of {path, summary} dicts.
    Recognises lines matching:  - [some/path.md] summary text
    """
    if not index_path.exists():
        return []
    entries = []
    pattern = re.compile(r"^-\s+\[([^\]]+)\]\s+(.+)$")
    for line in index_path.read_text(encoding="utf-8").splitlines():
        m = pattern.match(line.strip())
        if m:
            entries.append({"path": m.group(1), "summary": m.group(2)})
    return entries


def update_index_entry(article_path: str, summary: str) -> None:
    """
    Insert or replace the entry for article_path in the master _index.md.
    article_path should be relative to knowledge_base/, e.g. 'wiki/my-note.md'.
    Preserves all other lines. Creates the file if it does not exist.
    """
    MASTER_INDEX.parent.mkdir(parents=True, exist_ok=True)
    if not MASTER_INDEX.exists():
        MASTER_INDEX.write_text(
            f"# Knowledge Base Index\n<!-- Last updated: {date.today()} -->\n\n",
            encoding="utf-8",
        )

    lines = MASTER_INDEX.read_text(encoding="utf-8").splitlines(keepends=True)
    new_entry = f"- [{article_path}] {summary}\n"
    pattern = re.compile(rf"^-\s+\[{re.escape(article_path)}\]")

    replaced = False
    new_lines = []
    for line in lines:
        if pattern.match(line.strip()):
            new_lines.append(new_entry)
            replaced = True
        else:
            new_lines.append(line)

    if not replaced:
        # Ensure there's a trailing newline before appending
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines[-1] += "\n"
        new_lines.append(new_entry)

    # Update the "Last updated" comment
    updated_lines = []
    date_pattern = re.compile(r"<!--\s*Last updated:.*?-->")
    for line in new_lines:
        updated_lines.append(
            date_pattern.sub(f"<!-- Last updated: {date.today()} -->", line)
        )

    MASTER_INDEX.write_text("".join(updated_lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Directory bootstrap
# ---------------------------------------------------------------------------

def ensure_directory_structure() -> None:
    """Idempotently create the knowledge_base directory tree and stub indexes."""
    for d in (RAW_ROOT, WIKI_ROOT, ATTACHMENTS_DIR):
        d.mkdir(parents=True, exist_ok=True)

    if not MASTER_INDEX.exists():
        MASTER_INDEX.write_text(
            f"# Knowledge Base Index\n<!-- Last updated: {date.today()} -->\n\n"
            "<!-- Format: - [wiki/filename.md] One or two sentence summary. -->\n"
            "<!-- This file is maintained by kb/ingest.py — do not edit manually. -->\n",
            encoding="utf-8",
        )

    # .gitkeep so the attachments dir is tracked by git
    gitkeep = ATTACHMENTS_DIR / ".gitkeep"
    if not gitkeep.exists():
        gitkeep.touch()

    print(f"[kb] Directory structure ready at: {KB_ROOT}")


# ---------------------------------------------------------------------------
# Misc
# ---------------------------------------------------------------------------

def slugify(text: str) -> str:
    """Convert arbitrary text to a safe lowercase hyphenated slug."""
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"-+", "-", text)
    return text.strip("-")


def extract_json(text: str) -> dict:
    """
    Extract the first JSON object from a string.
    Handles responses where the model wraps JSON in a markdown code block.
    """
    # Strip markdown code fence if present
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        return json.loads(fence.group(1))
    # Find first { ... } block
    brace = re.search(r"\{.*\}", text, re.DOTALL)
    if brace:
        return json.loads(brace.group(0))
    raise ValueError(f"No JSON object found in response:\n{text}")
