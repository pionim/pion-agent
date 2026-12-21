from datetime import UTC, datetime

from pion_agent.apikeys import ApiKeyStore
from pion_agent.errors import UserFacingError
from pion_agent.paths import Home


def register(commands) -> None:
    parser = commands.add_parser("api-keys", help="管理 OpenAI 兼容入口的访问密钥")
    actions = parser.add_subparsers(dest="action", required=True, title="操作")
    create = actions.add_parser("create", help="创建访问密钥")
    create.add_argument("name", metavar="名字")
    create.add_argument("--owner", action="store_true", help="授予主人权限")
    actions.add_parser("list", help="列出访问密钥")
    revoke = actions.add_parser("revoke", help="吊销访问密钥")
    revoke.add_argument("key_id", metavar="ID")


def run(args, home: Home) -> int:
    store = ApiKeyStore(home.api_keys_file)
    if args.action == "create":
        home.ensure()
        key, secret = store.create(args.name, owner=args.owner)
        print(f"已创建访问密钥（ID：{key.id}）。请妥善保管，明文只显示这一次：")
        print(secret)
        if key.owner:
            print("持有者可以让 Agent 在这台主机上执行命令。")
    elif args.action == "list":
        keys = store.list()
        if not keys:
            print("没有访问密钥。")
        for key in keys:
            role = "主人" if key.owner else "受限用户"
            created = datetime.fromtimestamp(key.created_at, UTC).isoformat(timespec="seconds")
            print(f"{key.id}\t{key.name}\t{role}\t{created}")
    elif store.revoke(args.key_id):
        print("已吊销访问密钥。")
    else:
        raise UserFacingError("访问密钥 ID 不存在")
    return 0
