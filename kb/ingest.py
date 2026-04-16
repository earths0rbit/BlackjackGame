"""
kb/ingest.py — Ingest raw source files into the wiki.

Usage:
  python kb/ingest.py <path>              # single file or directory
  python kb/ingest.py <path> --dry-run    # preview without writing
  python kb/ingest.py <path> --force      # re-ingest even if already processed
  python kb/ingest.py <path> --title "My Custom Title"

The script reads source files from raw/, sends them to the LLM, and writes
clean wiki articles to wiki/.  The master _index.md is updated after each
article so the knowledge base stays consistent.

Supported source formats: .md .txt .rst .csv .json .yaml .html .pdf
"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

# Allow running as   python kb/ingest.py  from the repo root
sys.path.insert(0, str(Path(__file__).parent.parent))

from kb.utils import (
    KB_ROOT,
    WIKI_ROOT,
    RAW_ROOT,
    call_llm,
    copy_to_attachments,
    ensure_directory_structure,
    extract_json,
    get_client,
    is_image,
    parse_index,
    read_file,
    slugify,
    supports_caching,
    update_index_entry,
    write_wiki_article,
)

# ---------------------------------------------------------------------------
# Supported file extensions
# ---------------------------------------------------------------------------

SUPPORTED_EXTS = {
    ".md", ".txt", ".rst", ".csv", ".json", ".yaml", ".yml",
    ".html", ".htm", ".pdf",
    ".png", ".jpg", ".jpeg", ".gif", ".webp",
}

# ---------------------------------------------------------------------------
# Ingest prompt
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You are a personal knowledge base curator.
Your job is to convert raw notes, documents, and files into clean, well-structured wiki articles.

You must respond with a single JSON object — nothing else — with exactly these keys:
  "title"    : concise article title (string)
  "filename" : URL-safe slug ending in .md, e.g. "sourdough-bread.md" (string)
  "content"  : the full article in Markdown with YAML frontmatter (string)
  "summary"  : 1-2 sentences describing the article for the index (string)

The "content" field must begin with YAML frontmatter:
---
title: <title>
created: <today's date YYYY-MM-DD>
updated: <today's date YYYY-MM-DD>
source: <original source path>
tags: [<comma separated tags>]
---

Then write the body as clean, scannable Markdown:
- Use ## headings to organise sections
- Use bullet lists for steps and enumerations
- For images already embedded as ![[attachments/name.ext]], keep the Obsidian syntax
- Include a ## Summary section at the end with key takeaways

Keep the article factual and tightly scoped to what is in the source material.
Do not invent information."""


def build_ingest_prompt(
    source_content: str,
    source_path: Path,
    existing_article: str | None,
    title_override: str | None,
) -> str:
    today = date.today().isoformat()
    parts = [
        f"Today's date: {today}",
        f"Source file: {source_path}",
    ]
    if title_override:
        parts.append(f"Use this title: {title_override}")
    if existing_article:
        parts.append(
            "\nAn existing wiki article was found for this source. "
            "Update it to incorporate any new information from the source below, "
            "but preserve existing structure and content that is still accurate.\n"
            f"<existing_article>\n{existing_article}\n</existing_article>"
        )
    parts.append(f"\n<source_content>\n{source_content}\n</source_content>")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Finding existing articles by source field
# ---------------------------------------------------------------------------

def find_existing_article(source_path: Path) -> tuple[str | None, Path | None]:
    """
    Scan wiki/ for an article whose frontmatter source: field matches source_path.
    Returns (content, path) or (None, None).
    """
    rel = str(source_path)
    for md_file in WIKI_ROOT.rglob("*.md"):
        if md_file.name == "_index.md":
            continue
        text = md_file.read_text(encoding="utf-8")
        if f"source: {rel}" in text or f"source: {source_path.name}" in text:
            return text, md_file
    return None, None


# ---------------------------------------------------------------------------
# Single file ingest
# ---------------------------------------------------------------------------

def ingest_file(
    path: Path,
    dry_run: bool,
    force: bool,
    title_override: str | None,
    client,
) -> bool:
    """
    Ingest a single file.  Returns True if an article was written.
    """
    if not path.exists():
        print(f"[ingest] File not found: {path}")
        return False

    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_EXTS:
        print(f"[ingest] Skipping unsupported file type: {path.name}")
        return False

    # Handle images separately — copy to attachments, don't create a wiki page
    if is_image(path):
        if dry_run:
            print(f"[ingest] (dry-run) Would copy image to attachments: {path.name}")
        else:
            embed = copy_to_attachments(path)
            print(f"[ingest] Image copied → {embed}")
        return True

    # Check for existing article
    existing_content, existing_path = find_existing_article(path)
    if existing_content and not force:
        print(f"[ingest] Already ingested: {path.name}  (use --force to re-ingest)")
        return False

    print(f"[ingest] Reading: {path}")
    source_content = read_file(path)

    if not source_content.strip():
        print(f"[ingest] Skipping empty file: {path.name}")
        return False

    user_prompt = build_ingest_prompt(source_content, path, existing_content, title_override)

    if dry_run:
        print(f"[ingest] (dry-run) Would call LLM for: {path.name}")
        return True

    print(f"[ingest] Calling {client.__class__.__name__} ({_model_label()})...")
    messages = [{"role": "user", "content": user_prompt}]

    result = call_llm(client, messages, system=SYSTEM_PROMPT)

    usage = result["usage"]
    print(f"[ingest] Tokens — input: {usage['input']}, output: {usage['output']}")

    # Parse JSON response
    try:
        article_data = extract_json(result["text"])
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"[ingest] Failed to parse LLM response as JSON: {exc}")
        print("[ingest] Raw response:")
        print(result["text"][:500])
        return False

    filename: str = article_data.get("filename", "")
    content: str = article_data.get("content", "")
    summary: str = article_data.get("summary", "")

    if not filename or not content:
        print("[ingest] LLM response missing 'filename' or 'content' fields.")
        return False

    # Ensure .md extension
    if not filename.endswith(".md"):
        filename += ".md"

    # If updating an existing article, keep the same filename
    if existing_path:
        filename = existing_path.name

    dest = write_wiki_article(filename, content)
    article_rel = f"wiki/{filename}"
    update_index_entry(article_rel, summary)

    print(f"[ingest] Written:  {dest.relative_to(KB_ROOT)}")
    print(f"[ingest] Index updated with: {article_rel}")
    return True


def _model_label() -> str:
    from kb.utils import get_default_model
    return get_default_model()


# ---------------------------------------------------------------------------
# Directory ingest
# ---------------------------------------------------------------------------

def ingest_directory(
    path: Path,
    dry_run: bool,
    force: bool,
    client,
) -> None:
    """Walk a directory and ingest every supported file."""
    files = sorted(
        f for f in path.rglob("*")
        if f.is_file()
        and f.suffix.lower() in SUPPORTED_EXTS
        and not f.name.startswith(".")
    )
    if not files:
        print(f"[ingest] No supported files found in: {path}")
        return

    print(f"[ingest] Found {len(files)} file(s) to process.")
    ingested = 0
    for f in files:
        ok = ingest_file(f, dry_run=dry_run, force=force, title_override=None, client=client)
        if ok:
            ingested += 1

    print(f"[ingest] Done. {ingested}/{len(files)} file(s) ingested.")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Ingest raw files into the personal knowledge base wiki."
    )
    parser.add_argument("path", type=Path, help="File or directory to ingest.")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Show what would happen without writing any files.",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="Re-ingest files that already have a wiki article.",
    )
    parser.add_argument(
        "--title", metavar="TEXT",
        help="Override the article title (single file only).",
    )
    args = parser.parse_args()

    ensure_directory_structure()
    client = get_client()

    target = args.path.resolve()
    if target.is_dir():
        if args.title:
            parser.error("--title can only be used when ingesting a single file.")
        ingest_directory(target, dry_run=args.dry_run, force=args.force, client=client)
    elif target.is_file():
        ingest_file(
            target,
            dry_run=args.dry_run,
            force=args.force,
            title_override=args.title,
            client=client,
        )
    else:
        print(f"[ingest] Path not found: {target}")
        sys.exit(1)


if __name__ == "__main__":
    main()
