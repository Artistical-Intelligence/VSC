"""Portable MCP entrypoint. The GUI remains the normal program launcher."""
from __future__ import annotations
import argparse
from pathlib import Path
from vsc_mcp.client import ensure_running, stdio, request, export_configuration

if __name__=='__main__':
    p=argparse.ArgumentParser(description='VSC local video evidence MCP')
    p.add_argument('--stdio',action='store_true')
    p.add_argument('--serve',action='store_true')
    p.add_argument('--status',action='store_true')
    p.add_argument('--stop',action='store_true')
    p.add_argument('--export-config',type=Path)
    args=p.parse_args()
    if args.stdio:raise SystemExit(stdio())
    if args.serve:
        from vsc_mcp.service import main
        main()
    elif args.stop:print(request('/admin',{'action':'shutdown'}))
    elif args.export_config:print(export_configuration(args.export_config))
    else:
        ensure_running()
        print(request('/admin',{'action':'status'}))
