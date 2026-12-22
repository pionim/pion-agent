import math
import sys
import time

from pion_agent.config import Config, group_toolsets_for
from pion_agent.errors import UserFacingError
from pion_agent.grants import chat_grant
from pion_agent.i18n import Lang, resolve_language, t
from pion_agent.identity import ApprovedGroup, Identity, Role


def register(commands, *, lang: Lang = "zh") -> None:
    parser = commands.add_parser("pairing", help=t(lang, "cli.pairing"))
    actions = parser.add_subparsers(dest="action", required=True, title=t(lang, 'pairing.actions'))
    listing = actions.add_parser("list", help=t(lang, 'pairing.list'))
    listing.add_argument("channel", nargs="?", metavar=t(lang, 'pairing.channel'))
    approve = actions.add_parser("approve", help=t(lang, 'pairing.approve'))
    approve.add_argument("channel", metavar=t(lang, 'pairing.channel'))
    approve.add_argument("code", metavar=t(lang, 'pairing.code'))
    approve.add_argument("--owner", action="store_true", help=t(lang, 'pairing.as_owner'))
    revoke = actions.add_parser("revoke", help=t(lang, 'pairing.revoke'))
    revoke.add_argument("channel", metavar=t(lang, 'pairing.channel'))
    revoke.add_argument("user_id", metavar="ID")
    revoke.add_argument("--group", action="store_true", help=t(lang, 'pairing.group_id'))


def _list(identity: Identity, channel: str | None, out, lang: Lang) -> None:
    pending = identity.pending(channel)
    approved = identity.approved(channel)
    pending_groups = identity.pending_groups(channel)
    approved_groups = identity.approved_groups(channel)
    if not (pending or approved or pending_groups or approved_groups):
        print(t(lang, 'pairing.empty'), file=out)
        return
    print(t(lang, 'pairing.pending'), file=out)
    now = time.time()
    for user in pending:
        minutes = max(0, math.ceil((user.expires_at - now) / 60))
        print(t(lang, 'pairing.expires', channel=user.channel, name=user.user_name, id=user.user_id, code=user.code, minutes=minutes), file=out)
    print(t(lang, 'pairing.approved'), file=out)
    for user in approved:
        role = identity.role(user.channel, user.user_id)
        title = t(lang, 'pairing.owner') if role is Role.OWNER else t(lang, 'pairing.restricted')
        print(f"{user.channel} {user.user_name} {user.user_id} {title}", file=out)
    print(t(lang, 'pairing.pending_groups'), file=out)
    for group in pending_groups:
        minutes = max(0, math.ceil((group.expires_at - now) / 60))
        print(t(lang, 'pairing.expires', channel=group.channel, name=group.title, id=group.chat_id, code=group.code, minutes=minutes), file=out)
    print(t(lang, 'pairing.approved_groups'), file=out)
    for group in approved_groups:
        print(f"{group.channel} {group.title} {group.chat_id}", file=out)


def run(args, identity: Identity, out=sys.stdout, *, config: Config | None = None) -> int:
    lang = resolve_language(config.language if config is not None else None)
    if args.action == "list":
        _list(identity, args.channel, out, lang)
    elif args.action == "approve":
        record = identity.approve(args.channel, args.code, owner=args.owner)
        if isinstance(record, ApprovedGroup):
            print(t(lang, 'pairing.group_approved', name=record.title, channel=record.channel), file=out)
            if config is not None:
                toolsets = group_toolsets_for(config, record.channel, record.chat_id)
                skills, _ = chat_grant(config, "group", record.channel, record.chat_id, Role.RESTRICTED)
                print(t(lang, 'pairing.toolsets', toolsets=("、" if lang == "zh" else ", ").join(toolsets) or t(lang, 'pairing.none')), file=out)
                summary = t(lang, 'pairing.all') if skills is None else "、".join(sorted(skills)) or t(lang, 'pairing.empty_grant')
                print(t(lang, 'pairing.skills', grant=summary), file=out)
                if skills and "skills" not in toolsets:
                    print(t(lang, 'pairing.skills_inactive'), file=out)
        else:
            suffix = t(lang, 'pairing.owner_suffix') if args.owner else "。"
            print(t(lang, 'pairing.user_approved', name=record.user_name, channel=record.channel, suffix=suffix), file=out)
    elif args.group:
        if not identity.revoke_group(args.channel, args.user_id):
            raise UserFacingError(t(lang, 'pairing.group_missing', id=args.user_id))
        print(t(lang, 'pairing.group_revoked', id=args.user_id, channel=args.channel), file=out)
    else:
        if not identity.revoke(args.channel, args.user_id):
            raise UserFacingError(t(lang, 'pairing.user_missing', id=args.user_id))
        print(t(lang, 'pairing.user_revoked', id=args.user_id, channel=args.channel), file=out)
    return 0
