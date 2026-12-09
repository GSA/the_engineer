"""Local CLI; no implicit persistence or task lifecycle mutations."""
import argparse
import asyncio
import json
from pathlib import Path
import sys
from .collect import collect
from .config import load_config, parse_task
from .packet import validate_packet
from .report import render_report
from .revalidate import reread_plan, revalidate
from .seams import SEAM_KINDS, filter_seams, render_seams, resolve_repositories, scan_seams
from .storage import _path, read_private_json, write_private_json
from .upstream import ack_upstream_changes, apply_kata_notifications, check_upstream_changes, load_kata_tasks


def _read_tasks_file(path, max_bytes):
    safe = _path(path)
    with safe.open('rb') as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError('tasks input exceeded budget')
    data = json.loads(raw.decode('utf-8'))
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        items = data.get('issues') if 'issues' in data else data.get('tasks')
        if isinstance(items, list):
            return items
    raise ValueError('invalid tasks JSON')


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    commands=parser.add_subparsers(dest='command',required=True)
    collection=commands.add_parser('collect')
    collection.add_argument('--config',required=True,type=Path)
    collection.add_argument('--request',required=True,type=Path)
    collection.add_argument('--output',required=True,type=Path)
    report=commands.add_parser('report'); report.add_argument('--packet',required=True,type=Path); report.add_argument('--json',action='store_true')
    report.add_argument('--max-bytes',type=int,default=1048576)
    validation=commands.add_parser('revalidate')
    for field in ['config','packet','task','output']: validation.add_argument('--'+field,required=True,type=Path)
    plan_cmd=commands.add_parser('reread-plan')
    plan_cmd.add_argument('--packet',required=True,type=Path)
    plan_cmd.add_argument('--validation',required=True,type=Path)
    plan_cmd.add_argument('--output',required=True,type=Path)
    plan_cmd.add_argument('--config',type=Path,default=None)
    plan_cmd.add_argument('--max-bytes',type=int,default=1048576)
    upstream_cmd=commands.add_parser('upstream-check')
    upstream_cmd.add_argument('--bucket',type=Path,default=None)
    upstream_cmd.add_argument('--changes',type=Path,default=None)
    upstream_cmd.add_argument('--consumer',default='engineer')
    upstream_cmd.add_argument('--since-seq',type=int,default=None)
    upstream_cmd.add_argument('--include-trivial',action='store_true')
    upstream_cmd.add_argument('--tasks',type=Path,default=None)
    upstream_cmd.add_argument('--query-kata',action='store_true')
    upstream_cmd.add_argument('--project',default=None)
    upstream_cmd.add_argument('--packet',action='append',default=[],type=Path,dest='packets')
    upstream_cmd.add_argument('--revalidation',action='append',default=[],type=Path,dest='revalidations')
    upstream_cmd.add_argument('--locator-map',type=Path,default=None)
    upstream_cmd.add_argument('--output',type=Path,default=None)
    upstream_cmd.add_argument('--ack',action='store_true')
    upstream_cmd.add_argument('--apply-kata',action='store_true')
    upstream_cmd.add_argument('--json',action='store_true')
    upstream_cmd.add_argument('--max-bytes',type=int,default=1048576)
    seams=commands.add_parser('seams')
    seams.add_argument('--repos',nargs='*',default=[])
    seams.add_argument('--workspace-root',type=Path,default=None)
    seams.add_argument('--query',default='')
    seams.add_argument('--kind',default='',choices=['',*SEAM_KINDS])
    seams.add_argument('--format',default='compact',choices=['compact','markdown','json'])
    seams.add_argument('--max-chars',type=int,default=4000)
    args=parser.parse_args(argv)
    try:
        if args.command=='seams':
            repo_map=resolve_repositories(args.repos,args.workspace_root)
            matched=filter_seams(scan_seams(repo_map),query=args.query,kind=args.kind)
            print(render_seams(repo_map,matched,fmt=args.format,max_chars=args.max_chars))
            return 0
        if args.command=='reread-plan':
            if args.max_bytes<=0: raise ValueError('invalid budget')
            max_bytes=args.max_bytes
            max_locators=None
            if args.config is not None:
                conf=load_config(args.config)
                max_bytes=conf.limits.max_bytes
                max_locators=conf.limits.max_business_locators
            packet=read_private_json(args.packet,max_bytes)
            val=read_private_json(args.validation,max_bytes)
            plan=reread_plan(packet,val,max_locators=max_locators)
            write_private_json(args.output,plan,max_bytes)
            print('Reread plan: '+('needs-reread' if plan['needs_reread'] else 'unchanged'))
            return 0
        if args.command=='upstream-check':
            if args.max_bytes<=0: raise ValueError('invalid budget')
            tasks=None
            if args.tasks is not None:
                tasks=_read_tasks_file(args.tasks,args.max_bytes)
            elif args.query_kata:
                tasks=load_kata_tasks(project=args.project)
            pkts=[read_private_json(p,args.max_bytes) for p in args.packets]
            revals=[read_private_json(r,args.max_bytes) for r in args.revalidations]
            loc_map=read_private_json(args.locator_map,args.max_bytes) if args.locator_map is not None else None
            report_val=check_upstream_changes(
                bucket_path=args.bucket,
                changes_path=args.changes,
                consumer=args.consumer,
                since_seq=args.since_seq,
                material_only=not args.include_trivial,
                tasks=tasks,
                packets=pkts,
                revalidations=revals,
                locator_map=loc_map,
                max_bytes=args.max_bytes,
            )
            if args.apply_kata and report_val['affected_tasks']:
                apply_kata_notifications(report_val)
            if args.ack and args.bucket is not None:
                ack_upstream_changes(args.bucket,consumer=args.consumer,seq=report_val['max_seq'],max_bytes=args.max_bytes)
            if args.output is not None:
                write_private_json(args.output,report_val,args.max_bytes)
            if args.json:
                print(json.dumps(report_val,ensure_ascii=False))
            else:
                print(f"Upstream status: {report_val['status']} (tasks: {len(report_val['affected_tasks'])}, packets: {len(report_val['affected_packets'])})")
            return 0 if report_val['status']=='ready' else 2
        if args.command=='report':
            if args.max_bytes<=0: raise ValueError('invalid report budget')
            value=read_private_json(args.packet,args.max_bytes); validate_packet(value)
            print(json.dumps(value,ensure_ascii=False) if args.json else render_report(value))
        else:
            config=load_config(args.config); maximum=config.limits.max_bytes
            if args.command=='collect':
                value=asyncio.run(collect(config,read_private_json(args.request,maximum)))
            else:
                value=asyncio.run(revalidate(config,read_private_json(args.packet,maximum),parse_task(read_private_json(args.task,maximum))))
            write_private_json(args.output,value,maximum)
            print('Readiness: '+value['readiness']+'; observation is not authorization')
        return 0 if value['readiness']=='ready' else 2
    except (ValueError,OSError):
        print('Invalid context input/configuration or private output failure',file=sys.stderr)
        return 1


if __name__=='__main__': raise SystemExit(main())
