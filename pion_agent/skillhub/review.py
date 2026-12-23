"""Shared review details for skill market approvals."""

from collections.abc import Callable, Sequence

from pion_agent.apikeys import redact_credentials
from pion_agent.i18n import Lang, localize_error, t
from pion_agent.skillhub.audit import _display_path
from pion_agent.skillhub.manage import Plan, SkillApproval


def _display(value: str) -> str:
    return redact_credentials(_display_path(value))


def review_preview(items: Sequence[str], redact: Callable[[str], str]) -> list[str]:
    preview = [redact(item) for item in items[:3]]
    return [item if len(item) <= 160 else item[:159] + "…" for item in preview]


def review_details(
    plan: Plan, action: str, redact: Callable[[str], str] = _display, *, compact: bool = False,
) -> dict:
    source = plan.checkout.source
    details = {
        "name": plan.name,
        "operation": action,
        "source": {
            "url": redact(source.url),
            "path": redact(plan.candidate.relative),
            "ref": None if source.ref is None else redact(source.ref),
        },
        "commit": plan.checkout.commit,
        "previous_commit": plan.previous_commit,
    }
    for key, items in (("changes", plan.changes), ("local_edits", plan.overwritten_edits)):
        details[key] = review_preview(items, redact) if compact else [redact(item) for item in items]
        if compact:
            details[f"{key}_count"] = len(items)
    return details


def review_summary(plan: Plan, action: str, lang: Lang, *, compact: bool = False) -> str:
    details = review_details(plan, action)
    source = details["source"]
    joiner = "、" if lang == "zh" else ", "
    changes = joiner.join(details["changes"][:3] if compact else details["changes"])
    if compact and (len(changes) > 120 or len(plan.changes) > 3):
        changes = changes[:120] + "…"
    lines = [
        t(lang, f"skills.review_{action}", name=plan.name),
        t(lang, "skills.plan_commit", commit=details["commit"]),
        t(lang, "skills.review_changes", count=len(plan.changes), files=changes or t(lang, "skills.none")),
        t(lang, "skills.plan_source", url=source["url"]),
        t(lang, "skills.review_path", path=source["path"]),
        t(lang, "skills.review_ref", ref=source["ref"] or t(lang, "skills.review_default_ref")),
    ]
    if details["previous_commit"]:
        lines.append(t(lang, "skills.review_previous", commit=details["previous_commit"]))
    if details["local_edits"]:
        lines.append(t(lang, "skills.review_local_edits", files=joiner.join(details["local_edits"])))
    if compact:
        lines.append(t(lang, "skills.review_audit", scripts=len(plan.audit.scripts),
                       warnings=len(plan.audit.warnings)))
    else:
        lines.extend([
            t(lang, "skills.plan_files", count=len(plan.audit.files), bytes=plan.audit.total_bytes),
            t(lang, "skills.plan_scripts", scripts=joiner.join(map(_display, plan.audit.scripts))
              or t(lang, "skills.none")),
        ])
    warnings = plan.audit.warnings[:2] if compact else plan.audit.warnings
    for warning in warnings:
        message = _display(localize_error(lang, warning))
        if compact and len(message) > 120:
            message = message[:120] + "…"
        lines.append(t(lang, "skills.plan_warning", warning=message))
    return "\n".join(lines)


def review_result(approval: SkillApproval, lang: Lang) -> str:
    outcome = {"once": "approved", "deny": "denied", "timeout": "timeout",
               "cancelled": "cancelled", "undeliverable": "undeliverable"}.get(
        approval.outcome, "inactive",
    )
    return t(lang, "skills.review_result", result=t(lang, f"skills.review_{outcome}"), id=approval.id)
