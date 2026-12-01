#!/usr/bin/python3 -I
"""One locally opened, non-persistent GNOME portal session. Only inherited pipes; no listener."""
import base64
import json
import os
import sys
import uuid

import dbus
from dbus.mainloop.glib import DBusGMainLoop
import gi
gi.require_version('Gst', '1.0')
from gi.repository import GLib, Gst

BUS = 'org.freedesktop.portal.Desktop'
PREFIX = 'org.freedesktop.portal.'
PATH = '/org/freedesktop/portal/desktop'


def respond(**obj):
    print(json.dumps(obj), flush=True)


class Desktop:
    def __init__(self):
        DBusGMainLoop(set_as_default=True)
        self.bus = dbus.SessionBus()
        self.obj = self.bus.get_object(BUS, PATH)
        self.rd = dbus.Interface(self.obj, PREFIX + 'RemoteDesktop')
        self.sc = dbus.Interface(self.obj, PREFIX + 'ScreenCast')
        self.loop = GLib.MainLoop()
        self.pixels = None

    def request(self, method, *args, **opts):
        token = 'hnm' + uuid.uuid4().hex
        path = PATH + '/request/' + self.bus.get_unique_name()[1:].replace('.', '_') + '/' + token
        loop = GLib.MainLoop(); result = []
        def received(code, data):
            result.append((int(code), data)); loop.quit()
        match = self.bus.add_signal_receiver(received, 'Response', PREFIX + 'Request', BUS, path)
        timer = GLib.timeout_add_seconds(90, lambda: (loop.quit(), True)[1])
        try:
            handle = method(*args, dbus.Dictionary(dict(opts, handle_token=token), signature='sv'))
            if str(handle) != path: raise ValueError('unexpected portal request')
            if not result: loop.run()
            if not result or result[0][0]: raise ValueError('portal denied or timed out')
            return result[0][1]
        finally:
            GLib.source_remove(timer); match.remove()

    def start(self):
        result = self.request(self.rd.CreateSession, session_handle_token='hnm' + uuid.uuid4().hex)
        self.session = dbus.ObjectPath(result['session_handle'])
        # Session closure must invalidate our pipes even during another modal portal request.
        self.bus.add_signal_receiver(lambda *_: os._exit(0), 'Closed', PREFIX+'Session', BUS, str(self.session))
        self.request(self.rd.SelectDevices, self.session, types=dbus.UInt32(3))
        self.request(self.sc.SelectSources, self.session, types=dbus.UInt32(1), multiple=dbus.Boolean(False))
        result = self.request(self.rd.Start, self.session, '')
        streams = result.get('streams', [])
        if int(result.get('devices', 0)) & 3 != 3 or len(streams) != 1: raise ValueError('incomplete grant')
        node, props = streams[0]; self.node = dbus.UInt32(node)
        self.logical = tuple(int(n) for n in props.get('logical_size', props.get('size', ())))
        Gst.init(None)
        respond(ready=True)
        GLib.io_add_watch(0, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self.read)
        self.loop.run()

    def screenshot(self):
        fd = self.sc.OpenPipeWireRemote(self.session, dbus.Dictionary({}, signature='sv')).take()
        pipe = None
        try:
            pipe = Gst.parse_launch(f'pipewiresrc fd={int(fd)} path={int(self.node)} ! videoconvert ! video/x-raw,format=RGB ! pngenc ! appsink name=frame max-buffers=1 drop=true sync=false')
            pipe.set_state(Gst.State.PLAYING)
            sample = pipe.get_by_name('frame').emit('try-pull-sample', 4 * Gst.SECOND)
            if not sample: raise ValueError('no frame')
            buf = sample.get_buffer()
            if not 24 <= buf.get_size() <= 12*1024*1024: raise ValueError('frame size')
            raw = buf.extract_dup(0, buf.get_size())
            if raw[:8] != b'\x89PNG\r\n\x1a\n': raise ValueError('not png')
            self.pixels = tuple(int.from_bytes(raw[i:i+4], 'big') for i in (16,20))
            return base64.b64encode(raw).decode('ascii')
        finally:
            if pipe: pipe.set_state(Gst.State.NULL)
            os.close(fd)

    def read(self, _, cond):
        if cond & (GLib.IO_HUP|GLib.IO_ERR): self.loop.quit(); return False
        line = sys.stdin.buffer.readline(65537)
        if not line or len(line)>65536: self.loop.quit(); return False
        try:
            cmd = json.loads(line); action = cmd['action']; p = cmd['params']; empty = dbus.Dictionary({},signature='sv')
            if action=='desktop.screenshot': respond(ok=True, png=self.screenshot()); return True
            if action in ('desktop.move','desktop.click'):
                if not self.pixels or len(self.logical)!=2 or min(self.logical)<=0: raise ValueError('take screenshot first')
                x,y=p['x'],p['y']; w,h=self.pixels
                if not (type(x) is int and type(y) is int and 0<=x<w and 0<=y<h): raise ValueError('coordinates')
                self.rd.NotifyPointerMotionAbsolute(self.session,empty,self.node,x*self.logical[0]/w,y*self.logical[1]/h)
                if action=='desktop.click':
                    for state in (1,0): self.rd.NotifyPointerButton(self.session,empty,dbus.Int32(272),dbus.UInt32(state))
            elif action=='desktop.type':
                text=p['text']
                if not isinstance(text,str) or not 0<len(text)<=256 or not text.isprintable(): raise ValueError('printable text only')
                for c in text:
                    n=ord(c); key=dbus.Int32(n if n<256 else 0x01000000|n)
                    for state in (1,0): self.rd.NotifyKeyboardKeysym(self.session,empty,key,dbus.UInt32(state))
            else: raise ValueError('unsupported')
            respond(ok=True)
        except Exception: respond(ok=False)
        return True

if __name__=='__main__':
    try: Desktop().start()
    except Exception: sys.exit(1)
