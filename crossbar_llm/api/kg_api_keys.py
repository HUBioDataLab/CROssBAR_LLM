"""List and revoke self-service knowledge-graph API keys.

Run it with the same KG_API_KEY_DB_PATH as the server. In the container:

    docker exec <container> python -m crossbar_llm.api.kg_api_keys list          # active keys
    docker exec <container> python -m crossbar_llm.api.kg_api_keys list --all    # revoked ones too
    docker exec <container> python -m crossbar_llm.api.kg_api_keys revoke <key_id>

Locally, from the repository root: `uv run python -m crossbar_llm.api.kg_api_keys list`.
The same list is on the dashboard's "API keys" page.

Secrets are never stored, so they cannot be listed; a key is identified by its
id, which is also the part after `cbk_` in the key itself.
"""
import argparse
import sys

from crossbar_llm.api.core.settings import Settings
from crossbar_llm.api.services.api_key_store import ApiKeyStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="List keys.")
    listing.add_argument("--all", action="store_true", help="Include revoked keys.")
    revoke = commands.add_parser("revoke", help="Revoke a key by id.")
    revoke.add_argument("key_id")
    args = parser.parse_args(argv)

    path = Settings().kg_api_key_db_file
    if not path.exists():
        print(f"No key database at {path}.", file=sys.stderr)
        return 1
    store = ApiKeyStore(path)

    if args.command == "list":
        keys = store.list_keys(include_revoked=args.all)
        for key in keys:
            status = "active" if key.active else f"revoked {key.revoked_at:%Y-%m-%d}"
            print(f"{key.key_id}  {key.created_at:%Y-%m-%d}  {status:<18} {key.name} <{key.email}>")
            print(f"    {key.purpose}")
        print(f"{len(keys)} key(s) in {path}")
        return 0

    if store.revoke(args.key_id):
        print(f"Revoked {args.key_id}.")
        return 0
    print(f"No active key with id {args.key_id}.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
