import sys

from pion_agent.identity import Identity


def register(commands) -> None:
    parser = commands.add_parser("owner", help="管理主人身份")
    actions = parser.add_subparsers(dest="action", required=True, title="操作")
    actions.add_parser("list", help="列出主人")
    for action, help_text in (("add", "指定主人"), ("remove", "移除主人身份")):
        command = actions.add_parser(action, help=help_text)
        command.add_argument("channel", metavar="渠道")
        command.add_argument("user_id", metavar="用户ID")


def run(args, identity: Identity, out=sys.stdout) -> int:
    if args.action == "list":
        owners = identity.owners()
        if not owners:
            print("还没有指定主人。本机终端里的对话始终是主人。", file=out)
        for user in owners:
            print(f"{user.channel} {user.user_name or '（无用户名）'} {user.user_id}", file=out)
    elif args.action == "add":
        identity.owner_add(args.channel, args.user_id)
        print(f"已把 {args.user_id}（{args.channel}）指定为主人。", file=out)
    elif identity.owner_remove(args.channel, args.user_id):
        print(f"已移除 {args.user_id}（{args.channel}）的主人身份。", file=out)
    else:
        print(f"{args.user_id} 不是主人。", file=out)
    return 0
