import sys

from pion_agent.i18n import Lang, t
from pion_agent.identity import Identity


def register(commands, *, lang: Lang = "zh") -> None:
    parser = commands.add_parser("owner", help=t(lang, "cli.owner"))
    actions = parser.add_subparsers(dest="action", required=True, title=t(lang, 'owner.actions'))
    actions.add_parser("list", help=t(lang, 'owner.list'))
    for action, help_text in (("add", t(lang, 'owner.add')), ("remove", t(lang, 'owner.remove'))):
        command = actions.add_parser(action, help=help_text)
        command.add_argument("channel", metavar=t(lang, 'owner.channel'))
        command.add_argument("user_id", metavar=t(lang, 'owner.user_id'))


def run(args, identity: Identity, out=sys.stdout, *, lang: Lang = "zh") -> int:
    if args.action == "list":
        owners = identity.owners()
        if not owners:
            print(t(lang, 'owner.empty'), file=out)
        for user in owners:
            print(f"{user.channel} {user.user_name or t(lang, 'owner.unnamed')} {user.user_id}", file=out)
    elif args.action == "add":
        identity.owner_add(args.channel, args.user_id)
        print(t(lang, 'owner.added', id=args.user_id, channel=args.channel), file=out)
    elif identity.owner_remove(args.channel, args.user_id):
        print(t(lang, 'owner.removed', id=args.user_id, channel=args.channel), file=out)
    else:
        print(t(lang, 'owner.not_owner', id=args.user_id), file=out)
    return 0
