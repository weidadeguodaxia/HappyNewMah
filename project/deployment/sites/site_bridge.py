#!/usr/bin/env python3
"""Fixed netns child: drop root, connect loopback, copy bounded binary chunks.

The gateway invokes this root-owned file after nsenter has entered a previously
validated and pinned tenant network namespace. No tenant paths are executed.
"""
import os
import selectors
import socket
import sys
import time

RESERVED = {4174,18889,37000,33251}


def main():
    port=int(sys.argv[1])
    if not 1024<=port<=65535 or port in RESERVED: return 2
    if os.geteuid()==0:
        os.setgroups([]); os.setgid(65534); os.setuid(65534)
    sock=socket.create_connection(('127.0.0.1',port),timeout=3)
    # Blocking writes apply kernel backpressure; each chunk is bounded. Parent
    # enforces a connection idle timeout and kills a stuck child on revocation.
    sock.setblocking(True)
    with selectors.DefaultSelector() as selector:
        selector.register(0,selectors.EVENT_READ,'stdin')
        selector.register(sock,selectors.EVENT_READ,'socket')
        last=time.monotonic()
        while selector.get_map():
            if time.monotonic()-last>600: break
            events=selector.select(1)
            for key,_ in events:
                if key.data=='stdin':
                    data=os.read(0,65536)
                    if data: sock.sendall(data); last=time.monotonic()
                    else:
                        selector.unregister(0)
                        sock.shutdown(socket.SHUT_WR)
                else:
                    data=sock.recv(65536)
                    if not data:
                        selector.unregister(sock); return 0
                    view=memoryview(data)
                    while view:
                        written=os.write(1,view); view=view[written:]
                    last=time.monotonic()
    sock.close()
    return 0


if __name__=='__main__':
    try: raise SystemExit(main())
    except (OSError,ValueError,IndexError): raise SystemExit(1)
