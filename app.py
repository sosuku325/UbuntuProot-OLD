import os
import socket
import threading
import subprocess
import urllib.request
import pty
import select
import tarfile
import time
import shutil
import platform
import sys
import traceback
import signal

try:
    import paramiko
except ImportError:
    subprocess.check_call([sys.executable, "-m", "pip", "install", "paramiko"])
    import paramiko


PORT = 1111  #ここでポート変えて
TTYD_INTERNAL_PORT = 17620
SSH_USER = "root" 
SSH_PASS = "password" #パスワード
CUSTOM_USER = "sosuku" #これユーザー
MAX_CONNECTIONS = 50
PROXY_TIMEOUT = 600
PEEK_TIMEOUT = 3.0

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROOT_PATH = os.path.join(BASE_DIR, "proot")
TTYD_PATH = os.path.join(BASE_DIR, "ttyd")
ROOTFS_PATH = os.path.join(BASE_DIR, "rootfs")
KEY_FILE = os.path.join(BASE_DIR, "server.key")
CUSTOM_RC = os.path.join(BASE_DIR, ".custom_rc")
SETUP_MARKER = os.path.join(ROOTFS_PATH, ".setup_done")

ARCH = platform.machine()

# x86とarmだけ対応、それ以外は諦める
if ARCH == "x86_64":
    PROOT_URL = "https://proot.gitlab.io/proot/bin/proot"
    ROOTFS_URL = "https://cdimage.ubuntu.com/ubuntu-base/releases/22.04/release/ubuntu-base-22.04-base-amd64.tar.gz"
    TTYD_URL = "https://github.com/tsl0922/ttyd/releases/download/1.7.3/ttyd.x86_64"
elif ARCH in ("aarch64", "arm64"):
    PROOT_URL = "https://proot.gitlab.io/proot/bin/proot"
    ROOTFS_URL = "https://cdimage.ubuntu.com/ubuntu-base/releases/22.04/release/ubuntu-base-22.04-base-arm64.tar.gz"
    TTYD_URL = "https://github.com/tsl0922/ttyd/releases/download/1.7.3/ttyd.aarch64"
else:
    print(f"unsupported arch: {ARCH}")
    sys.exit(1)

active_connections = threading.Semaphore(MAX_CONNECTIONS)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}")
    sys.stdout.flush()


def download_file(url, path):
    log(f"Downloading {url}")
    for attempt in range(3):
        try:
            urllib.request.urlretrieve(url, path)
            if os.path.exists(path) and os.path.getsize(path) > 1000:
                log(f"[+] done: {path} ({os.path.getsize(path)} bytes)")
                return True
        except Exception as e:
            log(f"[!] attempt {attempt + 1} failed: {e}")
        time.sleep(3)
    log(f"[!] giving up on {url}")
    return False


def safe_extract_tar(tar_path, dest):
    abs_dest = os.path.abspath(dest)

    if tar_path.endswith(".tar.xz"):
        mode = "r:xz"
    elif tar_path.endswith(".tar.gz"):
        mode = "r:gz"
    else:
        mode = "r:*"

    with tarfile.open(tar_path, mode) as tar:
        for member in tar.getmembers():
            member_path = os.path.normpath(os.path.join(abs_dest, member.name))
            if not (member_path.startswith(abs_dest + os.sep) or member_path == abs_dest):
                raise Exception(f"path traversal attempt: {member.name}")
            # 絶対シンボリックリンクは相対に直す
            if member.issym() and member.linkname.startswith("/"):
                link_dir = os.path.dirname(member.name)
                abs_target = member.linkname.lstrip("/")
                member.linkname = os.path.relpath(abs_target, link_dir) if link_dir else abs_target
        tar.extractall(path=dest)


def run_in_proot(bash_cmd, timeout=60):
    cmd = [
        os.path.abspath(PROOT_PATH),
        "-r", os.path.abspath(ROOTFS_PATH),
        "-0", "-w", "/root",
        "-b", "/dev", "-b", "/proc", "-b", "/sys",
        "/usr/bin/env", "-i",
        "HOME=/root", "TERM=xterm-256color", "LANG=C.UTF-8",
        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "/bin/bash", "-c", bash_cmd
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout, r.stderr, r.returncode
    except subprocess.TimeoutExpired:
        return "", "TIMEOUT", -1
    except Exception as e:
        return "", str(e), -1


def setup_proot():
    if not os.path.exists(PROOT_PATH):
        if not download_file(PROOT_URL, PROOT_PATH):
            sys.exit(1)
        os.chmod(PROOT_PATH, 0o755)
    else:
        log("[+] proot already there")

    if not os.path.exists(TTYD_PATH):
        if not download_file(TTYD_URL, TTYD_PATH):
            log("[!] ttyd download failed, web terminal won't work")
        else:
            os.chmod(TTYD_PATH, 0o755)
    else:
        log("[+] ttyd already there")

    if not os.path.exists(ROOTFS_PATH):
        tar_file = os.path.join(BASE_DIR, "ubuntu.tar.gz")
        log("pulling ubuntu rootfs...")
        if not download_file(ROOTFS_URL, tar_file):
            sys.exit(1)
        log("extracting...")
        os.makedirs(ROOTFS_PATH, exist_ok=True)
        try:
            safe_extract_tar(tar_file, ROOTFS_PATH)
        except Exception as e:
            log(f"[!] extraction blew up: {e}")
            shutil.rmtree(ROOTFS_PATH, ignore_errors=True)
            sys.exit(1)

        # tarの中に余分なディレクトリが1枚挟まってる場合は潰す
        entries = os.listdir(ROOTFS_PATH)
        if len(entries) == 1 and os.path.isdir(os.path.join(ROOTFS_PATH, entries[0])):
            inner = os.path.join(ROOTFS_PATH, entries[0])
            tmp = ROOTFS_PATH + "_tmp"
            shutil.move(inner, tmp)
            shutil.rmtree(ROOTFS_PATH)
            shutil.move(tmp, ROOTFS_PATH)

        if os.path.exists(tar_file):
            os.remove(tar_file)
        log("[+] rootfs ready")
    else:
        log("[+] rootfs already there")

    resolv = os.path.join(ROOTFS_PATH, "etc", "resolv.conf")
    os.makedirs(os.path.dirname(resolv), exist_ok=True)
    with open(resolv, "w") as f:
        f.write("nameserver 8.8.8.8\nnameserver 1.1.1.1\n")

    rc = (
        f"export PS1='\\033[1;32m{CUSTOM_USER}\\033[0m@\\033[1;34mvps\\033[0m:\\033[1;36m\\w\\033[0m\\$ '\n"
        "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
        "export LANG=C.UTF-8\nexport TERM=xterm-256color\n"
        "alias ls='ls --color=auto'\nalias ll='ls -la --color=auto'\ncd ~\n"
    )
    with open(CUSTOM_RC, "w") as f:
        f.write(rc)
    with open(os.path.join(ROOTFS_PATH, ".custom_rc"), "w") as f:
        f.write(rc)

    root_home = os.path.join(ROOTFS_PATH, "root")
    os.makedirs(root_home, exist_ok=True)
    with open(os.path.join(root_home, ".bashrc"), "w") as f:
        f.write("source /.custom_rc\n")

    # ロックファイルが残ってるとaptが死ぬので消す
    for lock in [
        "var/lib/apt/lists/lock",
        "var/lib/dpkg/lock",
        "var/lib/dpkg/lock-frontend",
        "var/cache/apt/archives/lock",
    ]:
        lp = os.path.join(ROOTFS_PATH, lock)
        if os.path.exists(lp):
            try:
                os.remove(lp)
            except Exception:
                pass

    keyring_dir = os.path.join(ROOTFS_PATH, "etc", "apt", "trusted.gpg.d")
    if os.path.isdir(keyring_dir):
        for fname in os.listdir(keyring_dir):
            try:
                os.chmod(os.path.join(keyring_dir, fname), 0o644)
            except Exception:
                pass

    if not os.path.exists(SETUP_MARKER):
        log("[*] first run, importing GPG key...")
        stdout, stderr, code = run_in_proot(
            "gpg --batch --keyserver hkp://keyserver.ubuntu.com:80 --recv-keys 871920D1991BC93C 2>/dev/null && "
            "gpg --batch --export 871920D1991BC93C > /etc/apt/trusted.gpg.d/ubuntu-archive-2024.gpg 2>/dev/null; "
            "chmod 644 /etc/apt/trusted.gpg.d/*.gpg 2>/dev/null; "
            "echo GPG_OK",
            timeout=30
        )
        if "GPG_OK" in stdout:
            log("[+] GPG key imported")
        else:
            log(f"[!] GPG import issue: {stderr[:200]}")

        # proot環境ではaptの署名チェックが邪魔になることがあるので無効化
        apt_conf_dir = os.path.join(ROOTFS_PATH, "etc", "apt", "apt.conf.d")
        os.makedirs(apt_conf_dir, exist_ok=True)
        with open(os.path.join(apt_conf_dir, "99proot-settings"), "w") as f:
            f.write('Acquire::AllowInsecureRepositories "true";\n')
            f.write('Acquire::AllowDowngradeToInsecureRepositories "true";\n')
            f.write('APT::Get::AllowUnauthenticated "true";\n')

        with open(SETUP_MARKER, "w") as f:
            f.write(str(time.time()))
        log("[+] first-run setup done")
    else:
        log("[+] already set up, skipping GPG stuff")

    log("[+] env is ready")


def get_proot_cmd():
    return [
        os.path.abspath(PROOT_PATH),
        "-r", os.path.abspath(ROOTFS_PATH),
        "-0", "-w", "/root",
        "-b", "/dev", "-b", "/proc", "-b", "/sys",
        "/usr/bin/env", "-i",
        "HOME=/root", "TERM=xterm-256color", "LANG=C.UTF-8",
        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "/bin/bash", "--rcfile", "/.custom_rc"
    ]


class SSHBackend(paramiko.ServerInterface):
    def check_auth_password(self, username, password):
        if username == SSH_USER and password == SSH_PASS:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        if kind == "session":
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_shell_request(self, channel):
        return True

    def check_channel_pty_request(self, channel, term, w, h, pw, ph, modes):
        return True

    def get_allowed_auths(self, username):
        return "password"


def handle_ssh_session(client_sock, host_key):
    transport = None
    chan = None
    master_fd = None
    slave_fd = None
    proc = None

    try:
        transport = paramiko.Transport(client_sock)
        transport.local_version = "SSH-2.0-OpenSSH_8.9"
        transport.add_server_key(host_key)
        transport.start_server(server=SSHBackend())

        chan = transport.accept(30)
        if chan is None:
            return

        master_fd, slave_fd = pty.openpty()
        proc = subprocess.Popen(
            get_proot_cmd(),
            stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
            start_new_session=True, close_fds=True
        )

        # Popenに渡したらもう要らない
        try:
            os.close(slave_fd)
        except OSError:
            pass
        slave_fd = None

        stop_event = threading.Event()

        def c2p():
            try:
                while not stop_event.is_set():
                    if chan.closed:
                        break
                    d = chan.recv(4096)
                    if not d:
                        break
                    os.write(master_fd, d)
            except Exception:
                pass
            finally:
                stop_event.set()
                try:
                    proc.terminate()
                except Exception:
                    pass

        def p2c():
            try:
                while not stop_event.is_set():
                    r, _, _ = select.select([master_fd], [], [], 0.5)
                    if master_fd in r:
                        try:
                            d = os.read(master_fd, 4096)
                        except OSError:
                            break
                        if not d:
                            break
                        chan.sendall(d)
                    if proc.poll() is not None:
                        # プロセスが死んだ後も残りのデータを吐き出す
                        while True:
                            r2, _, _ = select.select([master_fd], [], [], 0.1)
                            if r2:
                                try:
                                    d = os.read(master_fd, 4096)
                                except OSError:
                                    break
                                if not d:
                                    break
                                chan.sendall(d)
                            else:
                                break
                        break
            except Exception:
                pass
            finally:
                stop_event.set()

        t1 = threading.Thread(target=c2p, daemon=True)
        t2 = threading.Thread(target=p2c, daemon=True)
        t1.start()
        t2.start()
        proc.wait()
        stop_event.set()
        t1.join(timeout=2)
        t2.join(timeout=2)

    except Exception:
        pass

    finally:
        for obj in [chan, transport]:
            if obj:
                try:
                    obj.close()
                except Exception:
                    pass
        if slave_fd is not None:
            try:
                os.close(slave_fd)
            except OSError:
                pass
        if master_fd is not None:
            try:
                os.close(master_fd)
            except Exception:
                pass
        try:
            client_sock.close()
        except Exception:
            pass
        active_connections.release()


def full_duplex_proxy(client_sock, target_port):
    target_sock = None
    try:
        target_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        target_sock.settimeout(5)
        target_sock.connect(('127.0.0.1', target_port))
        target_sock.settimeout(None)
        client_sock.settimeout(None)

        stop = threading.Event()

        def pipe(src, dst):
            try:
                while not stop.is_set():
                    d = src.recv(65536)
                    if not d:
                        break
                    dst.sendall(d)
            except Exception:
                pass
            finally:
                stop.set()
                try:
                    dst.shutdown(socket.SHUT_WR)
                except Exception:
                    pass

        t1 = threading.Thread(target=pipe, args=(client_sock, target_sock), daemon=True)
        t2 = threading.Thread(target=pipe, args=(target_sock, client_sock), daemon=True)
        t1.start()
        t2.start()
        t1.join(timeout=PROXY_TIMEOUT)
        t2.join(timeout=PROXY_TIMEOUT)

    except Exception:
        pass

    finally:
        for s in [client_sock, target_sock]:
            if s:
                try:
                    s.close()
                except Exception:
                    pass
        active_connections.release()


HTTP_METHODS = {b"GET", b"POS", b"PUT", b"DEL", b"HEA", b"OPT", b"PAT", b"CON"}


def gateway(host_key, ttyd_alive_fn):
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind(('0.0.0.0', PORT))
    except OSError as e:
        log(f"[!] can't bind port {PORT}: {e}")
        return
    server.listen(20)
    log(f"[+] gateway up on 0.0.0.0:{PORT}")

    while True:
        try:
            client_sock, addr = server.accept()
        except Exception:
            continue

        if not active_connections.acquire(blocking=False):
            log(f"[!] too many connections, dropping {addr[0]}")
            try:
                client_sock.close()
            except Exception:
                pass
            continue

        try:
            client_sock.settimeout(PEEK_TIMEOUT)
            peek = client_sock.recv(8, socket.MSG_PEEK)
            client_sock.settimeout(None)
        except socket.timeout:
            # タイムアウト = SSHクライアントがバナーを待ってる
            client_sock.settimeout(None)
            log(f"[SSH] {addr[0]}")
            threading.Thread(
                target=handle_ssh_session,
                args=(client_sock, host_key),
                daemon=True
            ).start()
            continue
        except OSError as e:
            log(f"[!] peek failed from {addr[0]}: {e}")
            active_connections.release()
            try:
                client_sock.close()
            except Exception:
                pass
            continue
        except Exception as e:
            log(f"[!] peek error from {addr[0]}: {e}")
            active_connections.release()
            try:
                client_sock.close()
            except Exception:
                pass
            continue

        if not peek:
            active_connections.release()
            try:
                client_sock.close()
            except Exception:
                pass
            continue

        if peek[:3] in HTTP_METHODS:
            if ttyd_alive_fn():
                threading.Thread(
                    target=full_duplex_proxy,
                    args=(client_sock, TTYD_INTERNAL_PORT),
                    daemon=True
                ).start()
            else:
                try:
                    client_sock.sendall(
                        b"HTTP/1.1 503 Service Unavailable\r\n"
                        b"Content-Type: text/html;charset=utf-8\r\n"
                        b"Connection: close\r\n\r\n"
                        b"<html><body><h1>Terminal Offline</h1>"
                        b"<p>The terminal service is not running.</p></body></html>"
                    )
                except Exception:
                    pass
                active_connections.release()
                try:
                    client_sock.close()
                except Exception:
                    pass

        elif peek[:4] == b"SSH-":
            log(f"[SSH] {addr[0]}")
            threading.Thread(
                target=handle_ssh_session,
                args=(client_sock, host_key),
                daemon=True
            ).start()

        else:
            # どちらか判断できない場合、テキストっぽければHTTP、そうでなければSSH扱い
            is_text = all(32 <= b < 127 or b in (9, 10, 13) for b in peek)
            if is_text and ttyd_alive_fn():
                threading.Thread(
                    target=full_duplex_proxy,
                    args=(client_sock, TTYD_INTERNAL_PORT),
                    daemon=True
                ).start()
            else:
                log(f"[SSH] {addr[0]} (fallback)")
                threading.Thread(
                    target=handle_ssh_session,
                    args=(client_sock, host_key),
                    daemon=True
                ).start()


def wait_for_port(port, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(1)
            s.connect(('127.0.0.1', port))
            s.close()
            return True
        except Exception:
            time.sleep(0.5)
    return False


def start_ttyd():
    if not os.path.exists(TTYD_PATH):
        log("[!] ttyd binary not found")
        return None

    cmd = [
        os.path.abspath(TTYD_PATH),
        "--port", str(TTYD_INTERNAL_PORT),
        "--interface", "127.0.0.1",
        "--credential", f"{SSH_USER}:{SSH_PASS}",
        "--writable",
    ] + get_proot_cmd()

    log(f"[*] starting ttyd on 127.0.0.1:{TTYD_INTERNAL_PORT}")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True
    )

    time.sleep(1)
    if proc.poll() is not None:
        log(f"[!] ttyd died immediately (code={proc.returncode})")
        return None

    if wait_for_port(TTYD_INTERNAL_PORT, timeout=15):
        log(f"[+] ttyd up on port {TTYD_INTERNAL_PORT}")
    else:
        log(f"[!] ttyd didn't open port in time (pid={proc.pid})")

    return proc


def monitor_ttyd(proc_holder):
    while True:
        time.sleep(10)
        proc = proc_holder[0]
        if proc is None:
            continue
        if proc.poll() is not None:
            log("[!] ttyd died, restarting...")
            proc_holder[0] = None
            proc_holder[0] = start_ttyd()


def bootstrap():
    log(f"[*] arch: {ARCH}")
    setup_proot()

    log("[*] sanity check proot...")
    try:
        test_cmd = [
            os.path.abspath(PROOT_PATH),
            "-r", os.path.abspath(ROOTFS_PATH),
            "-0", "-w", "/root", "-b", "/dev", "-b", "/proc", "-b", "/sys",
            "/usr/bin/env", "-i", "HOME=/root", "TERM=xterm-256color", "LANG=C.UTF-8",
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "/bin/echo", "PROOT_OK"
        ]
        r = subprocess.run(test_cmd, capture_output=True, text=True, timeout=15)
        if "PROOT_OK" in r.stdout:
            log("[+] proot works fine")
        else:
            log(f"[!] proot output unexpected: {r.stdout.strip()} | {r.stderr.strip()}")
    except Exception as e:
        log(f"[!] proot test failed: {e}")

    if not os.path.exists(KEY_FILE):
        log("[*] generating SSH host key...")
        paramiko.RSAKey.generate(2048).write_private_key_file(KEY_FILE)
    host_key = paramiko.RSAKey(filename=KEY_FILE)
    log("[+] SSH key loaded")

    ttyd_proc = start_ttyd()
    proc_holder = [ttyd_proc]

    threading.Thread(target=monitor_ttyd, args=(proc_holder,), daemon=True).start()

    log("=" * 55)
    log(f"  HOST: 115.179.85.114") #自分のIPに置き換えて下も同じで。
    log(f"  PORT: {PORT}")
    log(f"  Web:  http://115.179.85.114:{PORT}/")
    log(f"  SSH:  ssh {SSH_USER}@115.179.85.114 -p {PORT}")
    log(f"  Auth: {SSH_USER} / {SSH_PASS}")
    log("=" * 55)

    def ttyd_alive():
        p = proc_holder[0]
        return p is not None and p.poll() is None

    try:
        gateway(host_key, ttyd_alive)
    except KeyboardInterrupt:
        log("[*] shutting down")
    finally:
        p = proc_holder[0]
        if p:
            p.terminate()


if __name__ == "__main__":
    bootstrap()
