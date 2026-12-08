"""Operator console CLI: python -m a2a.console issue|revoke FILE."""
import argparse
import sys
from pathlib import Path

from . import auth, console_dir


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m a2a.console')
    sub = parser.add_subparsers(dest='command', required=True)
    issue = sub.add_parser('issue', help='write a new operator token to FILE')
    issue.add_argument('file', type=Path)
    issue.add_argument('--label', default=None)
    issue.add_argument('--dir', type=Path, default=None)
    revoke = sub.add_parser('revoke', help='revoke the operator token in FILE')
    revoke.add_argument('file', type=Path)
    revoke.add_argument('--dir', type=Path, default=None)
    args = parser.parse_args(argv)
    directory = args.dir or console_dir()
    try:
        if args.command == 'issue':
            auth.issue_operator(directory, args.file, args.label)
            print(f'issued operator token to {args.file}')
        else:
            auth.revoke_operator(directory, args.file)
            print(f'revoked operator token in {args.file}')
    except (OSError, ValueError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
