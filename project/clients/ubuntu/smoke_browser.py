"""Installed-package smoke, run only in an offline disposable X11 test desktop.
Uses a local fixture *instead of* a paired connector. Real Chromium user gesture,
activeTab, installed worker and native host. Never opens an existing profile.
"""
import http.server
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time


class Fixture(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.send_header('Content-Type', 'text/html;charset=utf-8'); self.end_headers()
        self.wfile.write(b'''<title>HNM Fixture</title><main>Hello paper</main><input type=search id=q placeholder="Search papers"><button onclick="document.querySelector('main').textContent='Found '+q.value">Find</button><input type=password value="private-example"><a href="https://example.invalid/">Outside</a>''')

    def log_message(self, *args): pass


def main():
    assert os.environ['XDG_RUNTIME_DIR'].startswith('/tmp/') and os.getuid() != 0
    root = Path(os.environ['XDG_RUNTIME_DIR']); origin_server = http.server.HTTPServer(('127.0.0.1', 0), Fixture)
    threading.Thread(target=origin_server.serve_forever, daemon=True).start()
    origin = 'http://127.0.0.1:' + str(origin_server.server_port)
    with socket.socket(socket.AF_UNIX) as sock, tempfile.TemporaryDirectory() as profile:
        sock.bind(str(root/'hnm-tab.sock')); sock.listen(1); sock.settimeout(10)
        ext='/usr/share/happynewmah/browser-extension'
        proc=subprocess.Popen([os.environ['CHROME'], '--user-data-dir='+profile,'--no-sandbox','--no-first-run','--disable-background-networking','--disable-default-apps','--disable-extensions-except='+ext,'--load-extension='+ext, origin],stdout=subprocess.DEVNULL,stderr=open(root/'browser.log','w'))
        try:
            win=subprocess.check_output(['timeout','15','xdotool','search','--sync','--onlyvisible','--name','HNM Fixture']).splitlines()[-1].decode()
            def gesture(): subprocess.run(['xdotool','windowfocus','--sync',win,'key','--clearmodifiers','alt+shift+h'],check=True)
            time.sleep(.4); gesture()
            with sock.accept()[0] as conn, conn.makefile('rwb',buffering=0) as f:
                conn.settimeout(8)
                def read(): return json.loads(f.readline(65536))
                def write(m): f.write(json.dumps(m).encode()+b'\n')
                assert read()=={'origin':origin};write({'ready':True}); seq=0
                def run(action, **params):
                    nonlocal seq
                    seq+=1;write(dict(id=seq,action='browser.'+action,params=params));reply=read();assert reply['id']==seq;return reply
                res=run('snapshot')['result']; assert 'Hello paper' in res['text'] and 'private-example' not in str(res)
                refs={e['text']:e['selector'] for e in res['elements']}
                assert run('type',selector=refs['Search papers'],text='doi-fixture')['result']['typed']
                assert run('click',selector=refs['Find'])['result']['clicked'];assert 'Found doi-fixture' in run('snapshot')['result']['text']
                assert 'error' in run('click',selector=refs['Find']);assert 'error' in run('open',url='https://example.invalid')
                assert run('open',url=origin+'/page2')['result']['opened'];time.sleep(.3)
                assert 'Hello paper' in run('snapshot')['result']['text']; gesture();assert f.readline(65536)==b''
            print('PASS: actual extension grant, native host, snapshot, fill, click, navigation, stale reference, cross-origin rejection, revoke')
        finally:
            proc.terminate();proc.wait(timeout=10)


if __name__=='__main__': main()
