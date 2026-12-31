"""Extracted-merge flow: merge_findings merges skill findings (the SKILL.md
schema: categories/installs are objects keyed by repo) into the Personal
collection for add_extracted."""
from django.db import transaction
from django.utils import timezone

from clipshelf import judgment, lib, models, publication, services


# ------------------------------------------------------- extracted-merge flow

def merge_findings(user, skill_findings, origin="extracted"):
    """Merge skill findings (the SKILL.md schema: categories/installs are
    objects keyed by repo) into the user's Personal collection with legacy
    add_extracted semantics (longer text wins, tags/sources union). Every
    finding is first copied with final entry keys (_gate_view) and screened
    by the same TypeSafe gate as the worker and the import; a withheld
    finding merges nothing, and the tag step and the merge loop read only
    the copies the gate returned. stats["gate"] carries the gate texts."""
    personal = services.personal_collection(user)
    stats = {"links": 0, "prompts": 0, "updated": 0, "gate": []}
    now = timezone.now()
    # The gate and everything after it read the same copies, so a screening
    # verdict always applies to exactly what is stored.
    kept = []
    for finding in skill_findings:
        view = _gate_view(finding)
        source = view["source"]
        view, reason = services.screening_gate(
            services.screening_material(
                {"title": source, "desc": view["summary"], "text": ""}),
            view)
        if reason:
            stats["gate"].append(_gate_text(source, reason))
            continue
        stats["gate"].extend(_gate_text(source, warning)
                             for warning in view.get("warnings") or [])
        kept.append(view)
    # One tag steer for every non-structural link of the kept findings,
    # outside the transaction. Structural tags (github, terminal hosts via
    # lib.tag_for) stay deterministic and never hit the API; keyword/untagged
    # links go to judgment.tag_links.
    meta = {}
    candidates = []
    for fi, finding in enumerate(kept):
        for li, link in enumerate(finding["links"]):
            title = " ".join(link["title"].split())
            base = lib.tag_for(link["url"], title)
            meta[(fi, li)] = (link["url"], title, base or "page")
            if link["url"] and (base is None or base in lib.KEYWORDS):
                candidates.append((fi, li, link["url"], title))
    tag_map = {}
    key = services.screening_key() if candidates else None
    if candidates and judgment.available(key):
        try:
            results = judgment.tag_links(
                [{"url": u, "title": t} for _, _, u, t in candidates], api_key=key)
        except judgment.JudgmentError:
            results = None  # fail-open: keep today's lib.tag_for behavior
        if results:
            tag_map = {(fi, li): (r["tag"] if r["keep"] >= judgment.REVIEW_STEER
                                  else "page")
                       for (fi, li, _, _), r in zip(candidates, results)}
    with transaction.atomic():
        for fi, finding in enumerate(kept):
            source = finding["source"]
            if source:
                entry = _merge_entry(personal, user, source)
                if entry and _merge_own(entry, user, origin,
                                        summary=finding["summary"],
                                        sources=[source], now=now):
                    stats["updated"] += 1
            for repo in finding["repos"]:
                entry = _merge_entry(personal, user, repo["url"])
                if entry and _merge_own(entry, user, origin,
                                        sources=[source] if source else [],
                                        tags=["github"], cat=repo["cat"],
                                        install=repo["install"], now=now):
                    stats["links"] += 1
            for li, link in enumerate(finding["links"]):
                url, title, tag = meta[(fi, li)]
                entry = _merge_entry(personal, user, url)
                if entry and _merge_own(entry, user, origin, title=title,
                                        sources=[source] if source else [],
                                        tags=[tag_map.get((fi, li)) or tag],
                                        now=now):
                    stats["links"] += 1
            for prompt in finding["prompts"]:
                text = (prompt.get("text") or "").strip()
                if not text:
                    continue
                entry = publication.prompt_entry(personal, user, text)
                if entry and _merge_own(entry, user, origin, prompt_text=text,
                                        title=prompt.get("title", ""),
                                        cat=prompt.get("cat", ""),
                                        sources=[source] if source else [], now=now):
                    stats["prompts"] += 1
    return stats


def _stored_url(url):
    """The exact entry key storage mints for url: publication.link_key over
    the normed form, "" when the url is rejected. The gate view and the
    merge loop share this one derivation."""
    return publication.link_key(url) if url else ""


def _gate_view(finding):
    """The finding copied with final entry keys (_stored_url): the gate and
    the merge loop both read this copy, so a screening verdict always
    applies to exactly what is stored. Installs keep every value of the
    installs object; prompts stay in, like the worker's findings."""
    cats = finding.get("categories") or {}
    installs = finding.get("installs") or {}
    return {
        "source": _stored_url(lib.norm(str(finding.get("source", "")))),
        "summary": str(finding.get("summary", "")),
        "repos": [{"url": _stored_url(lib.repo_url(str(r))),
                   "cat": cats.get(r, ""),
                   "install": installs.get(r) or ""}
                  for r in finding.get("repos") or []],
        "links": [{"url": _stored_url(lib.norm(str(link.get("url", "")))),
                   "title": str(link.get("title", ""))}
                  for link in finding.get("links") or []],
        "installs": [str(v) for v in installs.values()],
        "prompts": list(finding.get("prompts") or []),
    }


def _gate_text(source, text):
    """One stats["gate"] line: the finding's source in front of the text,
    with control codes stripped (lib.strip_controls, like every terminal
    report): the source is untrusted finding text, and an escape that
    survives lib.norm must never reach the operator's terminal."""
    source = lib.strip_controls(source)
    text = lib.strip_controls(text)
    return f"{source}: {text}" if source else text


def _merge_entry(personal, user, key):
    """Personal-collection link entry for a final key from a gate view (used
    as it is, never normalized again), or None when the key is empty or this
    user removed it: a merge never resurrects it."""
    if not key:
        return None
    if publication.tombstoned(personal.id, user.id, *publication.link_keys(key)):
        return None
    entry, _ = publication.link_entry(personal, key)
    return entry


def _merge_own(entry, user, origin, now, title="", summary=None, prompt_text=None,
               sources=None, tags=None, cat=None, install=None):
    """Create/update this user's contribution with legacy merge semantics.
    Returns True when a contribution was created or materially changed."""
    contribution, created = models.Contribution.objects.get_or_create(
        entry=entry, user=user, origin=origin,
        defaults={"data": {"title": "", "desc": "", "sources": [], "tags": []}})
    data = dict(contribution.data or {})
    changed = created
    if prompt_text and not data.get("text"):
        data["text"] = prompt_text
        changed = True
    if title and len(title) > len(data.get("title", "")):
        data["title"] = title
        changed = True
    if summary and len(summary) > len(data.get("desc", "")):
        data["desc"] = summary
        changed = True
    merged_sources = sorted(set(data.get("sources") or []) | {s for s in (sources or []) if s})
    merged_tags = sorted(set(data.get("tags") or []) | {t for t in (tags or []) if t})
    if merged_sources != data.get("sources"):
        data["sources"] = merged_sources
        changed = True
    if merged_tags != data.get("tags"):
        data["tags"] = merged_tags
        changed = True
    if cat and not data.get("cat"):
        data["cat"] = cat
        changed = True
    if install and not data.get("install"):
        data["install"] = install
        changed = True
    if changed:
        data["interpreted"] = now.isoformat()
        contribution.data = data
        contribution.save(update_fields=["data"])
    return changed
