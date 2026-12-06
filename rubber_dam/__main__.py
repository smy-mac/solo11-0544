import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import simulation
from .model import Rejected, dump, load
from .storage import connect


def parser():
    cli = argparse.ArgumentParser(description='双袋河阶离线演练')
    cli.add_argument('--db', help='SQLite 文件路径，demo 除外')
    commands = cli.add_subparsers(dest='command', required=True)
    commands.add_parser('init').add_argument('json', help='期初 JSON 文件，- 表示标准输入')
    commands.add_parser('demo')
    commands.add_parser('step').add_argument('json', help='请求 JSON 文件，- 表示标准输入')
    commands.add_parser('show').add_argument('scene')
    audit = commands.add_parser('audit')
    audit.add_argument('scene')
    audit.add_argument('--version', type=int)
    for name in ('air', 'river', 'anchors'):
        domain = commands.add_parser(name).add_subparsers(dest='action', required=True)
        domain.add_parser('step').add_argument('json', help='请求 JSON 文件，- 表示标准输入')
        domain.add_parser('show').add_argument('scene')
    bypass = commands.add_parser('bypass').add_subparsers(dest='action', required=True)
    bypass.add_parser('open').add_argument('json', help='旁排单 JSON 文件，- 表示标准输入')
    bypass.add_parser('show').add_argument('scene')
    return cli


def main(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    if args.command != 'demo' and args.db is None:
        cli.error('--db is required')
    try:
        if args.command == 'demo':
            from .exercises import demo
            result = demo()
        else:
            domain = args.command if hasattr(args, 'action') else None
            action = args.action if domain else args.command
            obj = None
            if action in ('init', 'step', 'open'):
                obj = load(sys.stdin.read() if args.json == '-' else Path(args.json).read_text(encoding='utf-8'))
            with connect(args.db) as db:
                if action == 'init':
                    result = simulation.start(db, obj)
                elif action == 'step':
                    result = simulation.step(db, obj, domain or 'joint')
                elif action == 'open':
                    result = simulation.open_bypass(db, obj)
                elif action == 'show':
                    result = simulation.bypass_status(db, args.scene) if domain == 'bypass' \
                        else simulation.show(db, args.scene, domain)
                else:
                    result = simulation.audit(db, args.scene, args.version)
        print(dump(result))
        return 1 if result.get('ok') is False else 0
    except (Rejected, json.JSONDecodeError, OSError, sqlite3.Error, ValueError) as exc:
        print(dump(dict(error=getattr(exc, 'code', 'INVALID_JSON' if isinstance(exc, ValueError) else 'IO_ERROR'),
                        detail=getattr(exc, 'detail', str(exc)))), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
