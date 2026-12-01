"""Installed .deb UI smoke in a disposable, unbound Ubuntu graphical session only.
Use a fresh dbus-run-session, Xvfb with a window manager, unlocked test keyring,
and a non-root test account with HOME under /tmp. No production device is used.
"""
import os
from pathlib import Path
import runpy
import time
import tkinter as tk
from gi.repository import Gio

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop

assert os.getuid() != 0 and Path.home().resolve().is_relative_to(Path("/tmp"))
DBusGMainLoop(set_as_default=True)
name='org.kde.StatusNotifierWatcher'
bus=dbus.SessionBus()
assert not bus.name_has_owner(name), 'use a fresh D-Bus session'
slot=dbus.service.BusName(name,bus)
class Watcher(dbus.service.Object):
    called=False
    @dbus.service.method(name,in_signature='s',out_signature='')
    def RegisterStatusNotifierItem(self,item): self.called=True
    @dbus.service.method('org.freedesktop.DBus.Properties',in_signature='s',out_signature='a{sv}')
    def GetAll(self,interface): return {'IsStatusNotifierHostRegistered':dbus.Boolean(True)}
watcher=Watcher(bus,'/StatusNotifierWatcher')
Window=runpy.run_path('/usr/bin/happynewmah-device')['Window']
root=tk.Tk(); app=Window(root)
def until(f):
    deadline=time.monotonic()+8
    while not f():
        assert time.monotonic()<deadline, 'timeout: '+app.status.get()
        root.update(); time.sleep(.015)
until(lambda: app.ready and watcher.called and app.tray.connected)
# User-scoped login launch is independent of permission; never overwrite other entries.
startup=runpy.run_path('/usr/bin/happynewmah-device')['startup_path']()
assert not app.login.get(); app.login_widget.invoke(); assert startup.is_file() and '--login' in startup.read_text()
app.login_widget.invoke(); assert not startup.exists()
startup.write_text('[Desktop Entry]\nHidden=true\n'); app.login_widget.invoke(); assert startup.read_text().endswith('Hidden=true\n');startup.unlink()
close=root.protocol('WM_DELETE_WINDOW'); root.tk.call(close); root.update(); assert root.state()=='withdrawn' and app.proc.poll() is None
show,console,stop,quit=app.tray.menu.get_children(); assert [i.get_label() for i in (show,console,stop,quit)]==['显示窗口','打开控制台','关闭控制并清除启动偏好','退出']
# Register a recording HTTPS handler only in this disposable test user's application directory.
home = Path.home()
probe = home / 'record-console-uri'
probe.write_text('#!/bin/sh\nprintf "%s" "$1" > "$HOME/console-uri"\n'); probe.chmod(0o700)
apps = home / '.local/share/applications'; apps.mkdir(parents=True, exist_ok=True)
desktop = apps / 'hnm-test-console.desktop'
desktop.write_text(f'[Desktop Entry]\nType=Application\nName=Test console browser\nExec="{probe}" %u\nMimeType=x-scheme-handler/https;\n')
assert Gio.DesktopAppInfo.new_from_filename(str(desktop)).set_as_default_for_type('x-scheme-handler/https')
console.activate(); until(lambda: (home/'console-uri').is_file() and (home/'console-uri').stat().st_size > 0)
assert (home/'console-uri').read_text() == 'https://hnm.151051.xyz'
assert root.state()=='withdrawn' and app.proc.poll() is None
show.activate(); root.update(); assert root.state()=='normal'
app.hide(); app.approval({'id':1,'message':'local UI test'}); root.update(); assert root.state()=='normal' and app.dialog[1].winfo_viewable(); app.dismiss()
app.hide(); bus.release_name(name); until(lambda: root.state()=='normal' and not app.tray.connected)
app.hide(); until(lambda: root.state()=='iconic'); app.show(); quit.activate(); root.update(); assert app.proc.poll() is not None
print('PASS: registered Ubuntu panel menu, HTTPS default-handler launch, real close/restore and quit, same running connector, approval visible, watcher loss recovery and minimize fallback')
