"""Existing loopback listener plus a private, host-mounted Unix bridge socket."""
import os
from pathlib import Path
import socket
import stat


def routing_sockets(host, port):
    from .models import bridge_key
    from .domain import DomainError
    try: bridge_key()
    except DomainError: return None
    directory=Path('/home/lion/.config/happynewmah')
    path=directory/'model-routing.sock'
    info=directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode & 0o022:
        raise ValueError('Unsafe model bridge directory')
    tcp=socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET,socket.SOCK_STREAM)
    unix=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
    device = None
    try:
        tcp.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        tcp.bind((host,port)) # A duplicate process cannot unlink the active bridge.
        try:
            previous=path.lstat()
            if not stat.S_ISSOCK(previous.st_mode) or previous.st_uid!=os.geteuid():
                raise ValueError('Unsafe model bridge socket')
            path.unlink()
        except FileNotFoundError: pass
        unix.bind(str(path));os.chmod(path,0o600)
        tcp.listen(128);unix.listen(128)
        listeners = [tcp, unix]
        if os.getenv('HM_DEVICE_INGRESS_ENABLED') == 'true':
            # The LAN preview intentionally rejects native requests and strips
            # Upgrade. Expose only a group-restricted UDS to the device Nginx.
            from .db import ROOT
            directory = ROOT / '.device-ingress'
            info = directory.lstat()
            if (directory.is_symlink() or not stat.S_ISDIR(info.st_mode)
                    or info.st_uid != os.geteuid() or info.st_gid != 33
                    or stat.S_IMODE(info.st_mode) != 0o2750):
                raise ValueError('Unsafe device ingress directory')
            target = directory / 'device.sock'
            try:
                previous = target.lstat()
                if not stat.S_ISSOCK(previous.st_mode) or previous.st_uid != os.geteuid():
                    raise ValueError('Unsafe device ingress socket')
                target.unlink()
            except FileNotFoundError:
                pass
            device = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            device.bind(str(target)); os.chmod(target, 0o660)
            device.listen(128)
            listeners.append(device)
        return listeners
    except BaseException:
        tcp.close();unix.close()
        if device is not None: device.close()
        raise
