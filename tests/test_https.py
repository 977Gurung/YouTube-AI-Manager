"""v1.4: HTTPS - setup-https.sh certificates, n8n settings, Tailscale serve, and the API serving HTTPS
with a plain-HTTP port for this machine that redirects other devices."""
from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "setup-https.sh"
pytestmark = pytest.mark.skipif(not shutil.which("openssl"), reason="openssl not installed")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))                 # no packet is sent; picks the outgoing interface
            ip = s.getsockname()[0]
        return None if ip.startswith("127.") else ip
    except OSError:
        return None


@pytest.fixture
def tls_env(tmp_path):
    """setup-https.sh run against a temp folder, with fake systemctl / tailscale that only log what they were asked."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    log = tmp_path / "calls.log"
    (bin_ / "tailscale").write_text(f"""#!/bin/sh
echo "tailscale $*" >> {log}
case "$1" in
  ip) echo 100.101.102.103 ;;
  status) echo '{{"Self": {{"DNSName": "ai-server.tail1234.ts.net."}}}}' ;;
esac
""")
    (bin_ / "systemctl").write_text(f"#!/bin/sh\necho \"systemctl $*\" >> {log}\n")
    for f in bin_.iterdir():
        f.chmod(0o755)
    envf = tmp_path / "n8n.env"
    envf.write_text("N8N_USER_FOLDER=/x/data/n8n\nN8N_LISTEN_ADDRESS=0.0.0.0\nN8N_PORT=5678\nN8N_SECURE_COOKIE=false\n")
    env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "YTM_TLS_DIR": str(tmp_path / "tls"),
           "YTM_N8N_ENV": str(envf), "YTM_SYSTEMCTL": "systemctl", "YTM_TAILSCALE": "tailscale"}

    def run(*args):
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=120)
    return {"run": run, "tls": tmp_path / "tls", "env": envf, "log": log}


def san(cert: Path) -> str:
    return subprocess.run(["openssl", "x509", "-in", str(cert), "-noout", "-ext", "subjectAltName"],
                          capture_output=True, text=True).stdout


def test_setup_both_makes_trusted_certificate_n8n_https_and_tailscale(tls_env):
    r = tls_env["run"]()
    assert r.returncode == 0, r.stderr + r.stdout
    tls = tls_env["tls"]
    for f in ("ca.crt", "ca.key", "server.crt", "server.key"):
        assert (tls / f).is_file(), f
    assert oct((tls / "ca.key").stat().st_mode)[-3:] == "600" and oct((tls / "server.key").stat().st_mode)[-3:] == "600"
    ver = subprocess.run(["openssl", "verify", "-CAfile", str(tls / "ca.crt"), str(tls / "server.crt")], capture_output=True, text=True)
    assert ver.returncode == 0 and "OK" in ver.stdout
    names = san(tls / "server.crt")
    assert "IP Address:127.0.0.1" in names and "IP Address:100.101.102.103" in names
    assert "DNS:localhost" in names and "DNS:ai-server.tail1234.ts.net" in names and f"DNS:{socket.gethostname()}" in names
    if lan_ip():
        assert f"IP Address:{lan_ip()}" in names
    days = subprocess.run(["openssl", "x509", "-in", str(tls / "server.crt"), "-noout", "-checkend", str(824 * 86400)], capture_output=True)
    assert days.returncode == 0                                    # valid for ~825 days (Apple's maximum)
    env = tls_env["env"].read_text()
    assert "N8N_PROTOCOL=https" in env and f"N8N_SSL_CERT={tls}/server.crt" in env and "N8N_SECURE_COOKIE=true" in env
    assert env.count("N8N_SECURE_COOKIE=") == 1 and "N8N_PROXY_HOPS=1" in env
    calls = tls_env["log"].read_text()
    assert "tailscale serve --bg --https=443 http://127.0.0.1:8765" in calls
    assert "tailscale serve --bg --https=10000 https+insecure://127.0.0.1:5678" in calls
    assert "systemctl restart ytm-api ytm-n8n" in calls
    assert "https://ai-server.tail1234.ts.net" in r.stdout and "certutil -user -addstore Root" in r.stdout
    assert (tls / "tailscale-name").read_text().strip() == "ai-server.tail1234.ts.net"


def test_rerun_keeps_the_authority_and_renew_replaces_only_the_server_cert(tls_env):
    tls_env["run"]("--lan")
    ca1 = (tls_env["tls"] / "ca.crt").read_bytes()
    srv1 = (tls_env["tls"] / "server.crt").read_bytes()
    assert tls_env["run"]("--lan").returncode == 0
    assert (tls_env["tls"] / "ca.crt").read_bytes() == ca1               # devices keep trusting it
    assert tls_env["env"].read_text().count("N8N_PROTOCOL=") == 1        # idempotent
    assert tls_env["run"]("--renew").returncode == 0
    assert (tls_env["tls"] / "ca.crt").read_bytes() == ca1 and (tls_env["tls"] / "server.crt").read_bytes() != srv1
    assert "tailscale serve" not in tls_env["log"].read_text()           # --lan never touches Tailscale


def test_remove_goes_back_to_http(tls_env):
    tls_env["run"]()
    r = tls_env["run"]("--remove")
    assert r.returncode == 0
    tls = tls_env["tls"]
    assert not (tls / "server.crt").exists() and (tls / "ca.crt").exists() and list(tls.glob("old-*/server.crt"))
    env = tls_env["env"].read_text()
    assert "N8N_PROTOCOL" not in env and "N8N_SSL" not in env and "N8N_SECURE_COOKIE=false" in env
    calls = tls_env["log"].read_text()
    assert "tailscale serve --https=443 off" in calls and "tailscale serve --https=10000 off" in calls


def test_tailscale_only_and_unknown_option(tls_env):
    r = tls_env["run"]("--tailscale")
    assert r.returncode == 0 and not (tls_env["tls"] / "server.crt").exists()
    assert "https=443 http://127.0.0.1:8765" in tls_env["log"].read_text()
    assert "https=10000 http://127.0.0.1:5678" in tls_env["log"].read_text()   # n8n still plain http locally
    assert tls_env["run"]("--bogus").returncode == 2


# =========================================================================== the API with HTTPS on
@pytest.fixture
def https_server(tls_env, tmp_path):
    assert tls_env["run"]("--lan").returncode == 0
    tls = tls_env["tls"]
    http_port, https_port = free_port(), free_port()
    cfg = tmp_path / "config"
    cfg.mkdir()
    s = yaml.safe_load((ROOT / "config" / "settings.yaml").read_text())
    s["app"].update(host="0.0.0.0", port=http_port, data_dir=str(tmp_path / "data"))
    s["app"]["https"] = {"enabled": "auto", "port": https_port, "cert": str(tls / "server.crt"), "key": str(tls / "server.key"),
                         "ca": str(tls / "ca.crt")}
    s["llm"]["base_url"] = "http://127.0.0.1:9"
    (cfg / "settings.yaml").write_text(yaml.safe_dump(s))
    shutil.copy(ROOT / "config" / "channels.example.yaml", cfg / "channels.yaml")
    env = {**os.environ, "YTM_API_KEY": "k", "YTM_CONFIG_DIR": str(cfg)}
    p = subprocess.Popen([sys.executable, "-m", "app.server"], cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for _ in range(80):
        try:
            requests.get(f"https://127.0.0.1:{https_port}/api/health", verify=str(tls / "ca.crt"), timeout=1)
            break
        except requests.RequestException:
            time.sleep(0.25)
    yield {"http": http_port, "https": https_port, "ca": str(tls / "ca.crt"), "proc": p}
    if p.poll() is None:
        p.kill()


def test_dashboard_and_api_over_https_with_the_local_authority(https_server):
    s = https_server
    r = requests.get(f"https://127.0.0.1:{s['https']}/", verify=s["ca"], timeout=5)
    assert r.status_code == 200 and "YouTube AI Manager" in r.text                      # certificate trusted via ca.crt
    assert requests.get(f"https://localhost:{s['https']}/api/health", headers={"X-API-Key": "k"}, verify=s["ca"], timeout=5).ok
    with pytest.raises(requests.exceptions.SSLError):                              # without the authority: untrusted
        requests.get(f"https://127.0.0.1:{s['https']}/", timeout=5)


def test_plain_http_stays_for_this_machine(https_server):
    """n8n workflows, ./ytm.sh and Tailscale call http://127.0.0.1:8765 - unchanged."""
    s = https_server
    r = requests.get(f"http://127.0.0.1:{s['http']}/api/health", headers={"X-API-Key": "k"}, timeout=5, allow_redirects=False)
    assert r.status_code == 200


@pytest.mark.skipif(not lan_ip(), reason="no non-loopback address in this environment")
def test_other_devices_are_redirected_to_https_except_ca_download(https_server):
    s, ip = https_server, lan_ip()
    direct = requests.Session()
    direct.trust_env = False                                       # straight to this machine, never via a proxy
    r = direct.get(f"http://{ip}:{s['http']}/api/jobs?limit=5", timeout=5, allow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == f"https://{ip}:{s['https']}/api/jobs?limit=5"
    ca = direct.get(f"http://{ip}:{s['http']}/ca.crt", timeout=5, allow_redirects=False)
    assert ca.status_code == 200 and b"BEGIN CERTIFICATE" in ca.content and b"PRIVATE" not in ca.content
    assert direct.get(f"https://{ip}:{s['https']}/", verify=s["ca"], timeout=5).ok   # the LAN IP is in the certificate


def test_one_sigterm_stops_both_listeners_cleanly(https_server):
    p = https_server["proc"]
    p.send_signal(signal.SIGTERM)
    assert p.wait(20) == 0
    for port in (https_server["http"], https_server["https"]):
        with socket.socket() as c:
            assert c.connect_ex(("127.0.0.1", port)) != 0


def test_ca_download_404_and_http_only_without_certificate(client):  # noqa: F811
    r = client.get("/ca.crt")
    assert r.status_code == 404 and "setup-https" in r.text


from test_api_cli import client  # noqa: E402,F401 - fixture
