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
    finding passes the same TypeSafe findings gate (services.screening_gate)
    as the worker and the import: a withheld finding merges nothing, a url the
    screener finds unrelated is dropped from the whole finding (source entry
    and sources attachments included), and a gate failure stores the merge
    but is counted in stats["unscreened"]."""
    personal = services.personal_collection(user)
    stats = {"links": 0, "prompts": 0, "updated": 0, "withheld": 0, "unscreened": 0}
    now = timezone.now()
    # One screening pass for every non-structural link, outside the transaction.
    # Structural tags (github, terminal hosts via lib.tag_for) stay deterministic
    # and never hit the API; keyword/untagged links go to judgment.tag_links.
    meta = {}
    candidates = []
    for fi, finding in enumerate(skill_findings):
        for li, link in enumerate(finding.get("links") or []):
            url = lib.norm(str(link.get("url", "")))
            title = " ".join(str(link.get("title", "")).split())
            base = lib.tag_for(url, title)
            meta[(fi, li)] = (url, title, base or "page")
            if url and (base is None or base in lib.KEYWORDS):
                candidates.append((fi, li, url, title))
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
    # TypeSafe findings gate, same as the worker (services.store_findings) and
    # the import (imports._screen_plans): every finding is screened before
    # anything is stored, outside the transaction. A withheld finding merges
    # nothing; a dropped url is removed from the whole finding (source entry
    # and sources attachments included); a gate transport failure stores and
    # is counted in stats["unscreened"] so the command reports it.
    gated = {}
    dropped = {}
    withheld_fis = set()
    for fi, finding in enumerate(skill_findings):
        view = _screening_view(finding)
        before = {e["url"] for e in view["repos"]} | {e["url"] for e in view["links"]}
        view, reason = services.screening_gate(
            services.screening_material(
                {"title": view["source"], "desc": view["summary"], "text": ""}),
            view)
        if reason:
            stats["withheld"] += 1
            withheld_fis.add(fi)
            continue
        if any(w.startswith("screening unavailable")
               for w in view.get("warnings") or []):
            stats["unscreened"] += 1
        gated[fi] = view
        gone = before - ({e["url"] for e in view["repos"]}
                         | {e["url"] for e in view["links"]})
        if gone:
            dropped[fi] = gone
    with transaction.atomic():
        for fi, finding in enumerate(skill_findings):
            if fi in withheld_fis:
                continue  # gate verdict: this finding merges nothing
            view = gated.get(fi)
            kept_repos = {e["url"] for e in view["repos"]} if view else None
            kept_links = {e["url"] for e in view["links"]} if view else None
            gone = dropped.get(fi) or set()
            source = lib.norm(str(finding.get("source", "")))
            if source and _stored_url(source) in gone:
                source = None  # gate dropped this url: never store or attach it
            cats = finding.get("categories") or {}
            installs = finding.get("installs") or {}
            if source:
                entry = _merge_entry(personal, user, source)
                if entry and _merge_own(entry, user, origin, summary=finding.get("summary"),
                                        sources=[source], now=now):
                    stats["updated"] += 1
            for repo in finding.get("repos") or []:
                if (kept_repos is not None
                        and _stored_url(lib.repo_url(repo)) not in kept_repos):
                    continue  # screener dropped this entry as unrelated
                entry = _merge_entry(personal, user, lib.repo_url(repo))
                if entry and _merge_own(entry, user, origin,
                                        sources=[source] if source else [],
                                        tags=["github"], cat=cats.get(repo),
                                        install=installs.get(repo), now=now):
                    stats["links"] += 1
            for li, link in enumerate(finding.get("links") or []):
                url, title, tag = meta[(fi, li)]
                if kept_links is not None and _stored_url(url) not in kept_links:
                    continue  # screener dropped this entry as unrelated
                entry = _merge_entry(personal, user, url)
                if entry and _merge_own(entry, user, origin, title=title,
                                        sources=[source] if source else [],
                                        tags=[tag_map.get((fi, li)) or tag],
                                        now=now):
                    stats["links"] += 1
            for prompt in finding.get("prompts") or []:
                text = (prompt.get("text") or "").strip()
                if not text:
                    continue
                entry = publication.prompt_entry(personal, user, text)
                if entry and _merge_own(entry, user, origin, prompt_text=text,
                                        title=prompt.get("title", ""), cat=prompt.get("cat", ""),
                                        sources=[source] if source else [], now=now):
                    stats["prompts"] += 1
    return stats


def _stored_url(url):
    """The exact entry key storage mints for url: publication.link_key over
    the normed form. Every url the gate sees and every membership check in
    the merge loop goes through this one derivation, so the gate verdict
    always applies to the string the library stores and serves."""
    return publication.link_key(url) if url else ""


def _screening_view(finding):
    """Worker findings shape (services.screening_gate input) for one skill
    finding, with nothing cut, under the exact keys storage mints
    (_stored_url): the gate must see everything the merge can store. The
    worker and import keep the same property by capping at validation,
    before both the gate and storage. lib.norm and lib.repo_url rejects
    become "" and the merge skips them exactly like the loop below."""
    return {
        "source": _stored_url(lib.norm(str(finding.get("source", "")))),
        "summary": str(finding.get("summary", "")),
        "repos": [{"url": _stored_url(lib.repo_url(str(r)))}
                  for r in finding.get("repos") or []],
        "links": [{"url": _stored_url(lib.norm(str(link.get("url", "")))),
                   "title": str(link.get("title", ""))}
                  for link in finding.get("links") or []],
        "installs": [str(v) for v in (finding.get("installs") or {}).values()],
    }


def _merge_entry(personal, user, url):
    """Personal-collection link entry for an extracted URL, or None when the
    URL is empty or this user removed it: a merge never resurrects it."""
    if not url:
        return None
    key = publication.link_key(url)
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
