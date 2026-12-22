from datetime import UTC, datetime

from pion_agent.apikeys import ApiKeyStore
from pion_agent.config import profile_language
from pion_agent.errors import UserFacingError
from pion_agent.i18n import Lang, t
from pion_agent.paths import Home


def register(commands, *, lang: Lang = "zh") -> None:
    parser = commands.add_parser("api-keys", help=t(lang, "cli.api-keys"))
    actions = parser.add_subparsers(dest="action", required=True, title=t(lang, 'apikeys.actions'))
    create = actions.add_parser("create", help=t(lang, 'apikeys.create'))
    create.add_argument("name", metavar=t(lang, 'apikeys.name'))
    create.add_argument("--owner", action="store_true", help=t(lang, 'apikeys.owner'))
    actions.add_parser("list", help=t(lang, 'apikeys.list'))
    revoke = actions.add_parser("revoke", help=t(lang, 'apikeys.revoke'))
    revoke.add_argument("key_id", metavar="ID")


def run(args, home: Home) -> int:
    lang = profile_language(home)
    store = ApiKeyStore(home.api_keys_file)
    if args.action == "create":
        home.ensure()
        key, secret = store.create(args.name, owner=args.owner)
        print(t(lang, 'apikeys.created', id=key.id))
        print(secret)
        if key.owner:
            print(t(lang, 'apikeys.owner_warning'))
    elif args.action == "list":
        keys = store.list()
        if not keys:
            print(t(lang, 'apikeys.empty'))
        for key in keys:
            role = t(lang, 'apikeys.owner') if key.owner else t(lang, 'apikeys.restricted')
            created = datetime.fromtimestamp(key.created_at, UTC).isoformat(timespec="seconds")
            print(f"{key.id}\t{key.name}\t{role}\t{created}")
    elif store.revoke(args.key_id):
        print(t(lang, 'apikeys.revoked'))
    else:
        raise UserFacingError(t(lang, 'apikeys.missing'))
    return 0
