"""Utilidades de desarrollo.

python -m asp.devtools token --sub u-ana --customer C-001
python -m asp.devtools token --sub sup-maria --role support_reviewer
"""

from __future__ import annotations

import argparse

from asp.common.auth import issue_dev_jwt
from asp.common.config import get_settings


def main() -> None:
    parser = argparse.ArgumentParser(prog="asp.devtools")
    sub = parser.add_subparsers(dest="cmd", required=True)
    tok = sub.add_parser("token", help="emite un JWT de desarrollo")
    tok.add_argument("--sub", required=True)
    tok.add_argument("--customer")
    tok.add_argument("--role", action="append", default=[])
    tok.add_argument("--ttl", type=int, default=3600)
    args = parser.parse_args()
    if args.cmd == "token":
        print(issue_dev_jwt(get_settings(), args.sub, args.customer, args.role, args.ttl))


if __name__ == "__main__":
    main()
