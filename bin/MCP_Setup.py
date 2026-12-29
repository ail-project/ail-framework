#!/usr/bin/env python3
# -*-coding:UTF-8 -*
"""
Command line setup of the MCP server, shared by all the AIL installers (native, LXD, CentOS, Ansible, Docker).

    MCP_Setup.py configure [--public-url URL] [--flask-host HOST] [--flask-port PORT] [--tls on|off] [--allowed-origin ORIGIN]
        Write core.cfg, works without the databases. Defaults are read from AIL_PUBLIC_URL, AIL_FLASK_HOST, AIL_FLASK_PORT, AIL_FLASK_TLS.
    MCP_Setup.py enable|disable
    MCP_Setup.py scopes [--allow write,delete,admin] [--write on|off] [--delete on|off] [--admin on|off]
        --allow turns the listed scopes on and the others off (default: AIL_MCP_SCOPES)
    MCP_Setup.py settings [--dcr on|off] [--cimd on|off] [--tokens on|off]
    MCP_Setup.py status [--json]
        The last four commands need the databases to be running.
"""

import argparse
import configparser
import json
import os
import ssl
import sys
import urllib.request
from urllib.error import URLError

sys.path.append(os.environ['AIL_BIN'])


def get_core_cfg_path():
    return os.path.join(os.environ['AIL_HOME'], 'configs', 'core.cfg')


def on_off(value):
    value = value.lower()
    if value in ('on', 'true', '1', 'yes'):
        return True
    if value in ('off', 'false', '0', 'no'):
        return False
    raise argparse.ArgumentTypeError(f'expected on or off, got {value}')


def env_or(value, name):
    return value if value is not None else os.environ.get(name) or None


def configure(args):
    path = get_core_cfg_path()
    if not os.path.isfile(path):
        sample = os.path.join(os.environ['AIL_HOME'], 'configs', 'core.cfg.sample')
        with open(sample) as f_sample, open(path, 'w') as f_cfg:
            f_cfg.write(f_sample.read())
    cfg = configparser.ConfigParser()
    cfg.read(path)
    for section in ('Flask', 'MCP', 'Notifications'):
        if not cfg.has_section(section):
            cfg.add_section(section)

    flask_host = env_or(args.flask_host, 'AIL_FLASK_HOST')
    flask_port = env_or(args.flask_port, 'AIL_FLASK_PORT')
    tls = args.tls if args.tls is not None else (on_off(os.environ['AIL_FLASK_TLS']) if os.environ.get('AIL_FLASK_TLS') else None)
    public_url = env_or(args.public_url, 'AIL_PUBLIC_URL')

    if flask_host:
        cfg.set('Flask', 'host', flask_host)
    if flask_port:
        cfg.set('Flask', 'port', str(int(flask_port)))
    if tls is not None:
        cfg.set('Flask', 'tls', str(tls))
    if public_url:
        public_url = public_url.rstrip('/')
        if not public_url.startswith(('https://', 'http://')):
            sys.exit(f'Invalid public URL (scheme required): {public_url}')
        if public_url.startswith('http://'):
            print('Warning: MCP clients require a HTTPS public URL (except for localhost tests)', file=sys.stderr)
        cfg.set('MCP', 'public_url', public_url)
        cfg.set('Notifications', 'ail_domain', public_url)
    if args.allowed_origin:
        origins = [origin.strip() for origin in cfg.get('MCP', 'allowed_origins', fallback='').split(',') if origin.strip()]
        for origin in args.allowed_origin:
            if origin.rstrip('/') not in origins:
                origins.append(origin.rstrip('/'))
        cfg.set('MCP', 'allowed_origins', ','.join(origins))

    with open(path, 'w') as f:
        cfg.write(f)
    print(f'core.cfg updated: {path}')


def get_mcp_config():
    from lib.mcp import config
    return config


def set_settings(args, names):
    mcp_config = get_mcp_config()
    for name, option in names.items():
        value = getattr(args, option)
        if value is not None:
            mcp_config.set_setting(name, value)
            print(f'{name} = {"on" if value else "off"}')


def probe(url):
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(url, timeout=10, context=context) as response:
            return response.status
    except URLError as e:
        return str(getattr(e, 'reason', e))
    except Exception as e:
        return str(e)


def status(args):
    mcp_config = get_mcp_config()
    urls = mcp_config.get_endpoint_urls()
    settings = mcp_config.get_settings()
    from lib.mcp import oauth
    data = {
        'enabled': mcp_config.is_enabled(),
        'public_url': mcp_config.PUBLIC_URL,
        'https': mcp_config.PUBLIC_URL.startswith('https://'),
        'settings': settings,
        'allowed_scopes': mcp_config.get_allowed_scopes(),
        'urls': urls,
        'clients': len(oauth.get_clients()),
        'grants': oauth.get_nb_grants(),
    }
    if data['enabled']:
        data['protected_resource_metadata_status'] = probe(urls['protected_resource_metadata'])
    if args.json:
        print(json.dumps(data, indent=2))
        return
    print(f'MCP enabled:     {data["enabled"]}')
    print(f'Public URL:      {data["public_url"]}{"" if data["https"] else "   (not HTTPS: remote MCP clients will refuse it)"}')
    print(f'MCP endpoint:    {urls["resource"]}')
    print(f'Issuer:          {urls["issuer"]}')
    print(f'Allowed scopes:  {" ".join(data["allowed_scopes"])}')
    print(f'DCR / CIMD / access tokens: {settings["dcr_enabled"]} / {settings["cimd_enabled"]} / {settings["allow_pat"]}')
    print(f'Clients / grants: {data["clients"]} / {data["grants"]}')
    if 'protected_resource_metadata_status' in data:
        print(f'Metadata probe:  {urls["protected_resource_metadata"]} -> {data["protected_resource_metadata_status"]} (200 expected; an error means the public URL is not reachable from this host)')


def main():
    parser = argparse.ArgumentParser(description='AIL MCP setup')
    sub = parser.add_subparsers(dest='command', required=True)

    p = sub.add_parser('configure', help='write core.cfg (no database needed)')
    p.add_argument('--public-url')
    p.add_argument('--flask-host')
    p.add_argument('--flask-port', type=int)
    p.add_argument('--tls', type=on_off)
    p.add_argument('--allowed-origin', action='append')

    sub.add_parser('enable', help='enable MCP')
    sub.add_parser('disable', help='disable MCP')

    p = sub.add_parser('scopes', help='allow or deny scopes (read is always allowed)')
    p.add_argument('--allow', help='comma separated list: write,delete,admin')
    p.add_argument('--write', type=on_off)
    p.add_argument('--delete', type=on_off)
    p.add_argument('--admin', type=on_off)

    p = sub.add_parser('settings', help='authentication options')
    p.add_argument('--dcr', type=on_off)
    p.add_argument('--cimd', type=on_off)
    p.add_argument('--tokens', type=on_off)

    p = sub.add_parser('status', help='show the MCP state and endpoints')
    p.add_argument('--json', action='store_true')

    args = parser.parse_args()
    if args.command == 'configure':
        configure(args)
    elif args.command == 'enable':
        set_settings(argparse.Namespace(enabled=True), {'enabled': 'enabled'})
    elif args.command == 'disable':
        set_settings(argparse.Namespace(enabled=False), {'enabled': 'enabled'})
    elif args.command == 'scopes':
        allow = args.allow if args.allow is not None else os.environ.get('AIL_MCP_SCOPES')
        if allow is not None:
            allowed = {scope.strip().replace('ail:', '') for scope in allow.split(',') if scope.strip()}
            unknown = allowed - {'read', 'write', 'delete', 'admin'}
            if unknown:
                sys.exit(f'Unknown scopes: {", ".join(sorted(unknown))}')
            args.write, args.delete, args.admin = 'write' in allowed, 'delete' in allowed, 'admin' in allowed
        set_settings(args, {'allow_write': 'write', 'allow_delete': 'delete', 'allow_admin': 'admin'})
    elif args.command == 'settings':
        set_settings(args, {'dcr_enabled': 'dcr', 'cimd_enabled': 'cimd', 'allow_pat': 'tokens'})
    elif args.command == 'status':
        status(args)


if __name__ == '__main__':
    main()
