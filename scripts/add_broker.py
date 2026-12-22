"""Adds a brokerage and prints the invitation for its first admin.

    python -m scripts.add_broker --stage local --name "Acme Freight" --email you@example.com

The admin then sends the invitation with a password of their own to
POST /v1/auth/accept-invitation. It works once and is stored nowhere in readable form.
"""

import argparse

from scripts.local import use_emulator
from scripts.stack import Stack


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--stage", choices=("local", "prod"), required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--email", required=True)
    arguments = parser.parse_args()
    if arguments.stage == "local":
        use_emulator()
    stack = Stack(arguments.stage)
    created = stack.operate(
        {"action": "create_broker", "name": arguments.name, "admin_email": arguments.email}
    )
    print("broker:    ", created["broker_id"])
    print("invitation:", created["invitation"])
    print("accept at: ", f"POST {stack.api_url}/v1/auth/accept-invitation")


if __name__ == "__main__":
    main()
