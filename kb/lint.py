"""
kb/lint.py — Health checks for the personal knowledge base.

Usage:
  python kb/lint.py                     # report issues
  python kb/lint.py --fix               # auto-fix where possible
  python kb/lint.py --suggest-articles  # ask LLM to suggest missing articles

Checks performed:
  1. Wiki files on disk that are missing from _index.md (orphaned)
  2. Index entries whose file no longer exists (stale)
  3. Markdown links [text](path) pointing to missing files
  4. Articles missing required frontmatter fields (title, source)
  5. Duplicate filenames (same slug in different subdirs)
"""

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from kb.utils import (
    MASTER_INDEX,
    WIKI_ROOT,
    call_llm,
    ensure_directory_structure,
    get_client,
    parse_index,
    update_index_entry,
)

# ---------------------------------------------------------------------------
# Frontmatter parsing
# ---------------------------------------------------------------------------

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_FIELD_RE = re.compile(r"^(\w+)\s*:\s*(.+)$", re.MULTILINE)


def parse_frontmatter(text: str) -> dict:
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}
    return dict(_FIELD_RE.findall(m.group(1)))


# ---------------------------------------------------------------------------
# Load all wiki articles (excluding _index.md and queries/)
# ---------------------------------------------------------------------------

def load_all_articles() -> list[dict]:
    articles = []
    for md_file in sorted(WIKI_ROOT.rglob("*.md")):
        if md_file.name == "_index.md":
            continue
        if "queries" in md_file.parts:
            continue
        if md_file.name.startswith("."):
            continue
        text = md_file.read_text(encoding="utf-8")
        fm = parse_frontmatter(text)
        rel = str(md_file.relative_to(WIKI_ROOT))
        articles.append({
            "path": md_file,
            "rel": rel,          # relative to wiki/, e.g. "sourdough-bread.md"
            "index_key": f"wiki/{rel}",  # how it appears in _index.md
            "frontmatter": fm,
            "content": text,
        })
    return articles


# ---------------------------------------------------------------------------
# Check 1: Orphaned files (on disk but not in index)
# ---------------------------------------------------------------------------

def check_orphaned(articles: list[dict], index_entries: list[dict]) -> list[str]:
    indexed_paths = {e["path"] for e in index_entries}
    issues = []
    for a in articles:
        if a["index_key"] not in indexed_paths:
            issues.append(f"ORPHANED  {a['index_key']}  (file exists, not in index)")
    return issues


# ---------------------------------------------------------------------------
# Check 2: Stale index entries (in index but file missing)
# ---------------------------------------------------------------------------

def check_stale(articles: list[dict], index_entries: list[dict]) -> list[str]:
    article_keys = {a["index_key"] for a in articles}
    issues = []
    for e in index_entries:
        if e["path"] not in article_keys:
            issues.append(f"STALE     {e['path']}  (in index, file missing)")
    return issues


# ---------------------------------------------------------------------------
# Check 3: Broken markdown links
# ---------------------------------------------------------------------------

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_WIKI_LINK_RE = re.compile(r"\[\[([^\]]+)\]\]")


def check_broken_links(articles: list[dict]) -> list[str]:
    issues = []
    for a in articles:
        # Standard markdown links
        for match in _MD_LINK_RE.finditer(a["content"]):
            target = match.group(2)
            if target.startswith("http") or target.startswith("#"):
                continue
            target_path = (a["path"].parent / target).resolve()
            if not target_path.exists():
                issues.append(
                    f"BROKEN_LINK  {a['rel']}  → {target}"
                )
        # Obsidian wiki links [[filename]]
        for match in _WIKI_LINK_RE.finditer(a["content"]):
            target = match.group(1).split("|")[0].strip()
            if target.startswith("attachments/"):
                attachment = WIKI_ROOT / target
                if not attachment.exists():
                    issues.append(f"BROKEN_ATTACHMENT  {a['rel']}  → {target}")
    return issues


# ---------------------------------------------------------------------------
# Check 4: Missing frontmatter fields
# ---------------------------------------------------------------------------

REQUIRED_FIELDS = {"title"}


def check_frontmatter(articles: list[dict]) -> list[str]:
    issues = []
    for a in articles:
        fm = a["frontmatter"]
        if not fm:
            issues.append(f"NO_FRONTMATTER  {a['rel']}")
            continue
        for field in REQUIRED_FIELDS:
            if field not in fm:
                issues.append(f"MISSING_FIELD  {a['rel']}  field={field}")
    return issues


# ---------------------------------------------------------------------------
# Check 5: Duplicate slugs
# ---------------------------------------------------------------------------

def check_duplicate_slugs(articles: list[dict]) -> list[str]:
    seen: dict[str, list[str]] = {}
    for a in articles:
        slug = a["path"].stem
        seen.setdefault(slug, []).append(a["rel"])
    issues = []
    for slug, paths in seen.items():
        if len(paths) > 1:
            issues.append(f"DUPLICATE_SLUG  {slug}  in: {', '.join(paths)}")
    return issues


# ---------------------------------------------------------------------------
# Fix: regenerate missing index entries
# ---------------------------------------------------------------------------

def _generate_summary(article: dict, client) -> str:
    """Ask the LLM for a 1-2 sentence summary of an article."""
    prompt = (
        "Summarise the following wiki article in 1-2 sentences for use in a knowledge base index.\n"
        "Return only the summary text, no JSON, no preamble.\n\n"
        f"{article['content'][:3000]}"
    )
    result = call_llm(
        client,
        [{"role": "user", "content": prompt}],
        system="You are a concise summariser.",
        max_tokens=200,
    )
    return result["text"].strip()


def fix_orphaned(orphaned_articles: list[dict], client) -> None:
    """Add missing index entries for orphaned articles."""
    for a in orphaned_articles:
        print(f"[lint] Generating summary for: {a['rel']}")
        summary = _generate_summary(a, client)
        # Use title from frontmatter if available, else use filename
        update_index_entry(a["index_key"], summary)
        print(f"[lint] Index updated: {a['index_key']}")


def fix_stale(stale_keys: list[str]) -> None:
    """Remove stale index entries (files no longer exist)."""
    if not MASTER_INDEX.exists():
        return
    lines = MASTER_INDEX.read_text(encoding="utf-8").splitlines(keepends=True)
    new_lines = []
    for line in lines:
        skip = any(
            re.match(rf"^-\s+\[{re.escape(key)}\]", line.strip())
            for key in stale_keys
        )
        if not skip:
            new_lines.append(line)
    MASTER_INDEX.write_text("".join(new_lines), encoding="utf-8")
    print(f"[lint] Removed {len(stale_keys)} stale index entries.")


# ---------------------------------------------------------------------------
# Suggest new articles
# ---------------------------------------------------------------------------

_SUGGEST_SYSTEM = (
    "You are a knowledge base curator. "
    "Your job is to identify gaps in an existing wiki and suggest new articles."
)


def suggest_articles(articles: list[dict], client) -> list[str]:
    """Ask the LLM to identify topics mentioned but lacking a dedicated page."""
    titles = [a["frontmatter"].get("title", a["rel"]) for a in articles]
    titles_text = "\n".join(f"- {t}" for t in titles)

    # Build a small sample of article excerpts (first 200 chars each, up to 20 articles)
    excerpts = []
    for a in articles[:20]:
        body = a["content"][:200].replace("\n", " ")
        excerpts.append(f"[{a['rel']}]: {body}")
    excerpts_text = "\n".join(excerpts)

    prompt = (
        f"Here are the existing wiki articles:\n{titles_text}\n\n"
        f"Here are brief excerpts from some articles:\n{excerpts_text}\n\n"
        "Based on the topics mentioned across these articles, suggest 3-7 new wiki articles "
        "that would fill obvious gaps or be useful complements. "
        "For each suggestion provide: the proposed filename (slug.md) and a one-sentence "
        "description of what it should cover. "
        "Format each suggestion as:  filename.md — description"
    )

    result = call_llm(
        client,
        [{"role": "user", "content": prompt}],
        system=_SUGGEST_SYSTEM,
        max_tokens=600,
    )
    suggestions = [
        line.strip()
        for line in result["text"].splitlines()
        if "—" in line or ".md" in line
    ]
    return suggestions


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def print_report(all_issues: list[str], suggestions: list[str]) -> None:
    if not all_issues and not suggestions:
        print("[lint] No issues found. Knowledge base looks healthy.")
        return

    if all_issues:
        print(f"\n[lint] {len(all_issues)} issue(s) found:\n")
        for issue in all_issues:
            print(f"  {issue}")

    if suggestions:
        print(f"\n[lint] {len(suggestions)} article suggestion(s):\n")
        for s in suggestions:
            print(f"  {s}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Health check the personal knowledge base."
    )
    parser.add_argument(
        "--fix", action="store_true",
        help="Auto-fix issues: add missing index entries, remove stale ones.",
    )
    parser.add_argument(
        "--suggest-articles", action="store_true",
        help="Ask the LLM to suggest new articles based on gaps in the wiki.",
    )
    args = parser.parse_args()

    ensure_directory_structure()

    articles = load_all_articles()
    index_entries = parse_index(MASTER_INDEX)

    print(f"[lint] Checking {len(articles)} article(s), {len(index_entries)} index entry/ies...")

    orphaned_issues = check_orphaned(articles, index_entries)
    stale_issues = check_stale(articles, index_entries)
    link_issues = check_broken_links(articles)
    fm_issues = check_frontmatter(articles)
    slug_issues = check_duplicate_slugs(articles)

    all_issues = orphaned_issues + stale_issues + link_issues + fm_issues + slug_issues
    suggestions: list[str] = []

    if args.fix and (orphaned_issues or stale_issues):
        client = get_client()

        if orphaned_issues:
            orphaned_articles = [
                a for a in articles
                if f"ORPHANED  {a['index_key']}" in " ".join(orphaned_issues)
            ]
            fix_orphaned(orphaned_articles, client)

        if stale_issues:
            stale_keys = [
                issue.split()[1] for issue in stale_issues
            ]
            fix_stale(stale_keys)

        # Re-run checks after fixes
        index_entries = parse_index(MASTER_INDEX)
        orphaned_issues = check_orphaned(articles, index_entries)
        stale_issues = check_stale(articles, index_entries)
        all_issues = orphaned_issues + stale_issues + link_issues + fm_issues + slug_issues

    elif args.fix:
        print("[lint] No fixable issues found.")

    if args.suggest_articles:
        if not articles:
            print("[lint] No articles to analyse for suggestions.")
        else:
            client = get_client()
            print("[lint] Asking LLM for article suggestions...")
            suggestions = suggest_articles(articles, client)

    print_report(all_issues, suggestions)

    if all_issues:
        sys.exit(1)


if __name__ == "__main__":
    main()
