# AIL-framework-ansible
This Ansible role deploys AIL on Debian/Ubuntu or RHEL family hosts with the same building blocks as the other installers
(`installing_deps.sh`, `bin/MCP_Setup.py`, `other_installers/proxy`, `other_installers/systemd`): the AIL user, the build of Redis, Kvrocks, YARA, tlsh and
pgpdump, the virtualenv, the default user, an optional Caddy HTTPS reverse proxy, the `ail.service` systemd unit and the MCP server (AI agents).

## Usage
- Install Ansible on the machine that runs the playbook; the target host needs SSH access with root (or `become`) and Python.
- Create a folder called `inventories`, and in this folder an inventory called `develop`:

```
[ail]
<Your server IP(s) separated by newlines>

[ail:vars]
ansible_ssh_private_key_file=<Path to your private SSH key for the server(s)>
```
- Adjust the variables in `group_vars/ail.yml` or pass them with `-e`:

| Variable | Default | Description |
|---|---|---|
| `ail_user` | `ail` | System user running AIL |
| `ail_repo`, `ail_version` | upstream, `master` | Repository and branch/tag to deploy |
| `ail_without_ocr` | `false` | Skip easyocr / qreader and PyTorch (several GB) |
| `ail_install_proxy`, `ail_domain` | `false`, `""` | Install Caddy (HTTPS) for `ail_domain`; it becomes the public URL |
| `ail_acme_email`, `ail_internal_tls` | `""`, `false` | Let's Encrypt contact / Caddy internal CA (lab) |
| `ail_public_url` | `""` | Public URL when AIL is behind your own proxy |
| `ail_flask_host` | `127.0.0.1` | Address of the AIL web interface (`0.0.0.0` to reach it directly on port 7000) |
| `ail_install_service` | `true` | Install and start `ail.service` |
| `ail_enable_mcp`, `ail_mcp_scopes` | `false`, `write` | Enable MCP, scopes granted besides read (`write,delete,admin`) |

- Run `deploy.sh` (or `ansible-playbook deploy.yml -i inventories/develop -e ail_install_proxy=true -e ail_domain=ail.example.com -e ail_enable_mcp=true`).
  The first run builds the native components and takes a long time.
- The initial administrator credentials and the MCP endpoint are printed at the end (`DEFAULT_PASSWORD`).

## Starting/Stopping AIL

`systemctl {start,stop,status} ail` (Caddy: `systemctl status caddy`). Check MCP with
`sudo -u ail bash -c "cd ~/ail-framework && . AILENV/bin/activate && python3 bin/MCP_Setup.py status"`.

## Testing

`Dockerfile.testing` runs `deployLocal.yml` in a clean Ubuntu container (without systemd, so `ail_install_service=false`):

```bash
docker build --rm -f Dockerfile.testing -t ail-testing --build-arg EXTRA_VARS="ail_without_ocr=true ail_repo=<fork> ail_version=<branch>" .
```
