import math
import sys
import time

from pion_agent.config import Config, group_toolsets_for
from pion_agent.errors import UserFacingError
from pion_agent.grants import chat_grant
from pion_agent.identity import ApprovedGroup, Identity, Role


def register(commands) -> None:
    parser = commands.add_parser("pairing", help="管理用户与群的配对")
    actions = parser.add_subparsers(dest="action", required=True, title="操作")
    listing = actions.add_parser("list", help="列出待批准和已批准的用户与群")
    listing.add_argument("channel", nargs="?", metavar="渠道")
    approve = actions.add_parser("approve", help="批准配对码")
    approve.add_argument("channel", metavar="渠道")
    approve.add_argument("code", metavar="配对码")
    approve.add_argument("--owner", action="store_true", help="同时指定为主人")
    revoke = actions.add_parser("revoke", help="撤销用户或群的批准")
    revoke.add_argument("channel", metavar="渠道")
    revoke.add_argument("user_id", metavar="ID")
    revoke.add_argument("--group", action="store_true", help="按群 ID 撤销群批准")


def _list(identity: Identity, channel: str | None, out) -> None:
    pending = identity.pending(channel)
    approved = identity.approved(channel)
    pending_groups = identity.pending_groups(channel)
    approved_groups = identity.approved_groups(channel)
    if not (pending or approved or pending_groups or approved_groups):
        print("没有待批准的配对，也没有已批准的用户。", file=out)
        return
    print("待批准", file=out)
    now = time.time()
    for user in pending:
        minutes = max(0, math.ceil((user.expires_at - now) / 60))
        print(f"{user.channel} {user.user_name} {user.user_id} {user.code} 剩余 {minutes} 分钟", file=out)
    print("已批准", file=out)
    for user in approved:
        role = identity.role(user.channel, user.user_id)
        title = "主人" if role is Role.OWNER else "受限用户"
        print(f"{user.channel} {user.user_name} {user.user_id} {title}", file=out)
    print("待批准的群", file=out)
    for group in pending_groups:
        minutes = max(0, math.ceil((group.expires_at - now) / 60))
        print(f"{group.channel} {group.title} {group.chat_id} {group.code} 剩余 {minutes} 分钟", file=out)
    print("已批准的群", file=out)
    for group in approved_groups:
        print(f"{group.channel} {group.title} {group.chat_id}", file=out)


def run(args, identity: Identity, out=sys.stdout, *, config: Config | None = None) -> int:
    if args.action == "list":
        _list(identity, args.channel, out)
    elif args.action == "approve":
        record = identity.approve(args.channel, args.code, owner=args.owner)
        if isinstance(record, ApprovedGroup):
            print(f"已批准群 {record.title}（{record.channel}）。", file=out)
            if config is not None:
                toolsets = group_toolsets_for(config, record.channel, record.chat_id)
                skills, _ = chat_grant(config, "group", record.channel, record.chat_id, Role.RESTRICTED)
                print(f"群工具集：{'、'.join(toolsets) or '无'}", file=out)
                summary = "全部" if skills is None else "、".join(sorted(skills)) or "空清单"
                print(f"技能：{summary}", file=out)
                if skills and "skills" not in toolsets:
                    print("未启用 skills 工具集，清单不会生效。", file=out)
        else:
            suffix = "，并指定为主人。" if args.owner else "。"
            print(f"已批准 {record.user_name}（{record.channel}）{suffix}", file=out)
    elif args.group:
        if not identity.revoke_group(args.channel, args.user_id):
            raise UserFacingError(f"没有找到已批准的群：{args.user_id}")
        print(f"已撤销群 {args.user_id}（{args.channel}）。", file=out)
    else:
        if not identity.revoke(args.channel, args.user_id):
            raise UserFacingError(f"没有找到已批准的用户：{args.user_id}")
        print(f"已撤销 {args.user_id}（{args.channel}）。", file=out)
    return 0
