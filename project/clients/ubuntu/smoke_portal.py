"""Disposable dbus-run-session only. Fake compositor, real installed helper and GStreamer PNG.
No real screen, permission grants or keyboard events are used by this test.
"""
import asyncio, base64, json, os, sys, threading
from pathlib import Path
import dbus, dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

assert os.getuid()!=0 and Path.home().resolve().is_relative_to('/tmp')
DBusGMainLoop(set_as_default=True)
bus=dbus.SessionBus(); name='org.freedesktop.portal.Desktop'; prefix='org.freedesktop.portal.'
assert not bus.name_has_owner(name), 'requires an isolated session bus'
slot=dbus.service.BusName(name,bus); base='/org/freedesktop/portal/desktop'; calls=[]; requests=[]
class Request(dbus.service.Object):
    @dbus.service.signal(prefix+'Request',signature='ua{sv}')
    def Response(self,code,data): pass
class Session(dbus.service.Object):
    @dbus.service.signal(prefix+'Session',signature='a{sv}')
    def Closed(self,data): pass
session=Session(bus,base+'/session/test/grant')
class Mock(dbus.service.Object):
    denied=False
    def request(self,opt,sender,data):
        path=base+'/request/'+sender[1:].replace('.','_')+'/'+opt['handle_token']; r=Request(bus,path); requests.append(r)
        GLib.timeout_add(20, lambda: (r.Response(1 if self.denied else 0,data),False)[1]);return path
    @dbus.service.method(prefix+'RemoteDesktop',in_signature='a{sv}',out_signature='o',sender_keyword='sender')
    def CreateSession(self,opt,sender=None): return self.request(opt,sender,{'session_handle':session.__dbus_object_path__})
    @dbus.service.method(prefix+'RemoteDesktop',in_signature='oa{sv}',out_signature='o',sender_keyword='sender')
    def SelectDevices(self,s,opt,sender=None): assert int(opt['types'])==3;return self.request(opt,sender,{})
    @dbus.service.method(prefix+'ScreenCast',in_signature='oa{sv}',out_signature='o',sender_keyword='sender')
    def SelectSources(self,s,opt,sender=None): assert int(opt['types'])==1;return self.request(opt,sender,{})
    @dbus.service.method(prefix+'RemoteDesktop',in_signature='osa{sv}',out_signature='o',sender_keyword='sender')
    def Start(self,s,parent,opt,sender=None):return self.request(opt,sender,{'devices':dbus.UInt32(3),'streams':dbus.Array([(dbus.UInt32(1),{'size':dbus.Struct((80,60),signature='ii')})],signature='(ua{sv})')})
    @dbus.service.method(prefix+'ScreenCast',in_signature='oa{sv}',out_signature='h')
    def OpenPipeWireRemote(self,s,opt):
        with open('/dev/null','rb') as f:return dbus.types.UnixFd(f)
    @dbus.service.method(prefix+'RemoteDesktop',in_signature='oa{sv}udd',out_signature='')
    def NotifyPointerMotionAbsolute(self,s,opt,node,x,y):calls.append(('move',x,y))
    @dbus.service.method(prefix+'RemoteDesktop',in_signature='oa{sv}iu',out_signature='')
    def NotifyPointerButton(self,s,opt,key,state):calls.append(('click',key,state))
    @dbus.service.method(prefix+'RemoteDesktop',in_signature='oa{sv}iu',out_signature='')
    def NotifyKeyboardKeysym(self,s,opt,key,state):calls.append(('key',key,state))
portal=Mock(bus,base)
# Swap the unavailable compositor's source for a known synthetic frame in this test process only.
runner='''import runpy,gi;gi.require_version('Gst','1.0');from gi.repository import Gst;orig=Gst.parse_launch;Gst.parse_launch=lambda s:orig("videotestsrc num-buffers=1 ! video/x-raw,width=160,height=120 !"+s.split("!",1)[1]);runpy.run_path('/usr/lib/happynewmah-device/portal.py',run_name='__main__')'''
async def test():
    async def launch():return await asyncio.create_subprocess_exec(sys.executable,'-I','-c',runner,stdin=-1,stdout=-1)
    p=await launch()
    async def recv(): return json.loads(await asyncio.wait_for(p.stdout.readline(),8))
    async def send(action,**params):p.stdin.write(json.dumps(dict(action=action,params=params)).encode()+b'\n');await p.stdin.drain();return await recv()
    assert (await recv())['ready'];assert not (await send('desktop.click',x=2,y=5))['ok']
    assert base64.b64decode((await send('desktop.screenshot'))['png']).startswith(b'\x89PNG')
    assert (await send('desktop.click',x=20,y=40))['ok'];assert (await send('desktop.type',text='A'))['ok']
    assert not (await send('desktop.click',x=200,y=100))['ok'];assert not (await send('desktop.type',text='a\n'))['ok']
    assert calls==[('move',10,20),('click',272,1),('click',272,0),('key',65,1),('key',65,0)],calls
    session.Closed({});assert await asyncio.wait_for(p.wait(),3)==0
    portal.denied=True;p=await launch();assert await asyncio.wait_for(p.wait(),5)!=0
    print('PASS: portal handshake, synthetic screenshot PNG, scaled coordinates, key events, rejected input, revocation and denial')
loop=GLib.MainLoop();threading.Thread(target=loop.run,daemon=True).start();asyncio.run(test())
