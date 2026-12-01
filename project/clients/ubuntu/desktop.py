#!/usr/bin/python3 -I
"""Tk front end. Credentials never pass through the window or its IPC."""
import json
import os
import sys
from pathlib import Path
import queue
import subprocess
import threading
import tkinter as tk
from tkinter import ttk, messagebox


MODES = ('关闭电脑控制', '标准控制', '普通操作免确认', '无人值守')
STARTUP = '[Desktop Entry]\nType=Application\nName=HappyNewMah Device Connector\nExec=/usr/bin/happynewmah-device --login\nTryExec=/usr/bin/happynewmah-device\nTerminal=false\n'

def startup_path():
    cfg = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    return (cfg if cfg.is_absolute() else Path.home() / '.config') / 'autostart/happynewmah-device.desktop'

def startup_owned(path):
    try:
        return not path.is_symlink() and path.is_file() and path.stat().st_size < 2048 and path.read_bytes() == STARTUP.encode()
    except OSError:
        return False

class PanelMenu:
    """Drive the Ubuntu AppIndicator from Tk's UI thread, without a second main loop."""
    def __init__(self, show, open_console, stop, quit_app):
        import gi
        gi.require_version('Gtk', '3.0')
        gi.require_version('AyatanaAppIndicator3', '0.1')
        from gi.repository import AyatanaAppIndicator3 as Indicator, GLib, Gtk
        if not Gtk.init_check()[0]:
            raise RuntimeError('no GTK display')
        self.context = GLib.MainContext.default()
        self.indicator = Indicator.Indicator.new('happynewmah-device', 'computer', Indicator.IndicatorCategory.APPLICATION_STATUS)
        self.indicator.set_title('HappyNewMah 电脑连接器')
        self.menu = Gtk.Menu()
        for title, callback in [('显示窗口', show), ('打开控制台', open_console), ('关闭控制并清除启动偏好', stop), ('退出', quit_app)]:
            item = Gtk.MenuItem.new_with_label(title)
            item.connect('activate', lambda _, action=callback: action())
            self.menu.append(item)
        self.menu.show_all()
        self.indicator.set_menu(self.menu)
        self.indicator.set_status(Indicator.IndicatorStatus.ACTIVE)

    def pump(self):
        for _ in range(16):
            if not self.context.iteration(False):
                break

    @property
    def connected(self):
        return self.indicator.get_property('connected')


class Window:
    def __init__(self, root):
        self.root = root
        root.title('HappyNewMah · 电脑连接器')
        frame = ttk.Frame(root, padding=14)
        frame.pack(fill='both', expand=True)
        self.status = tk.StringVar(value='正在打开桌面密钥环…')
        self.owner = tk.StringVar(value='尚未绑定')
        self.share = tk.StringVar()
        ttk.Label(frame, textvariable=self.owner).pack(anchor='w')
        ttk.Label(frame, text='在网页「我的电脑」生成一次性绑定码：').pack(anchor='w', pady=(10, 0))
        row = ttk.Frame(frame); row.pack(fill='x')
        self.code = ttk.Entry(row, width=24); self.code.pack(side='left', expand=True, fill='x')
        self.pair = ttk.Button(row, text='绑定电脑', command=lambda: self.action('pair')); self.pair.pack(side='left')
        self.code.bind('<Return>', lambda _: self.action('pair'))
        self.mode = tk.StringVar(value=MODES[0]); self.confirmed = 0; self.remember = tk.BooleanVar()
        self.pending_mode = False
        ttk.Label(frame, text='电脑控制模式').pack(anchor='w', pady=(12,2))
        self.switch = ttk.Combobox(frame, textvariable=self.mode, values=MODES, state='readonly'); self.switch.pack(fill='x')
        self.switch.bind('<<ComboboxSelected>>', lambda _: self.choose(MODES.index(self.mode.get())))
        self.memory = ttk.Checkbutton(frame,text='记住无人值守偏好，下次启动自动恢复',variable=self.remember,command=self.change_memory)
        self.hint = ttk.Label(frame, text='未记住时，下次启动退回普通操作免确认。')
        self.memory.pack(anchor='w'); self.hint.pack(anchor='w')
        self.login = tk.BooleanVar(value=startup_owned(startup_path()))
        self.login_widget = ttk.Checkbutton(frame,text='登录 Ubuntu 后启动到顶栏',variable=self.login,command=self.set_startup); self.login_widget.pack(anchor='w'); self.update_mode(0,False)
        ttk.Button(frame,text='如何授权当前网页（Chrome）',command=lambda: messagebox.showinfo('网页控制', '在 Google Chrome 的 chrome://extensions 启用开发者模式，选择「加载已解压的扩展程序」，目录为：\n/usr/share/happynewmah/browser-extension\n\n开启连接器控制模式，在目标网页点击 HappyNewMah 扩展图标。ON 表示授权成功，再点一次撤销。点击和填写均需本机确认。',parent=self.root)).pack(anchor='w')
        self.desktop = tk.StringVar(value='桌面未授权'); ttk.Label(frame,textvariable=self.desktop).pack(anchor='w')
        row = ttk.Frame(frame);row.pack(fill='x'); self.grant = ttk.Button(row,text='授权本次桌面',command=lambda:self.send(op='grantDesktop')); self.grant.pack(side='left')
        ttk.Button(row,text='停止共享桌面',command=lambda:self.send(op='stopDesktop')).pack(side='left')
        ttk.Label(frame, textvariable=self.share, wraplength=360).pack(anchor='w', pady=4)
        self.unbind = ttk.Button(frame, text='解除绑定', command=lambda: self.action('unbind')); self.unbind.pack(anchor='w')
        ttk.Separator(frame).pack(fill='x', pady=8)
        ttk.Label(frame, textvariable=self.status, wraplength=360).pack(anchor='w')
        self.ready = self.bound = self.busy = False
        self.dialog = None
        self.refresh()
        self.proc = subprocess.Popen(['/usr/lib/happynewmah-device/connector'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     text=True, encoding='utf-8', bufsize=1)
        self.events = queue.SimpleQueue()
        threading.Thread(target=self.read, daemon=True).start()
        self.closing = False
        ttk.Label(frame, text='关闭窗口会保持连接；从顶栏图标显示窗口或退出。').pack(anchor='w')
        ttk.Button(frame, text='退出', command=self.close).pack(anchor='e')
        try:
            self.tray = PanelMenu(self.show, self.open_console, lambda: self.choose(0), lambda: root.after_idle(self.close))
        except (ImportError, ValueError, RuntimeError):
            self.tray = None  # No indicator support: keep an ordinary taskbar window.
        root.protocol('WM_DELETE_WINDOW', self.hide)
        self.poll_id=root.after(60, self.poll)
        self.login_launch = sys.argv[1:] == ['--login']

    def open_console(self):
        from gi.repository import Gio, GLib
        try:
            if Gio.AppInfo.launch_default_for_uri('https://hnm.151051.xyz', None):
                return
        except GLib.Error:
            pass
        self.show()
        messagebox.showerror('打开控制台', '无法打开控制台，请检查默认浏览器设置。', parent=self.root)

    def show(self):
        self.root.deiconify(); self.root.lift(); self.root.focus_force()
        if self.dialog:
            self.dialog[1].lift()

    def hide(self):
        if self.tray and self.tray.connected:
            self.root.withdraw()
        else:
            self.root.iconify()

    def set_startup(self):
        p = startup_path()
        try:
            if self.login.get():
                p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with p.open('x', encoding='utf-8') as f: f.write(STARTUP)
            elif startup_owned(p): p.unlink()
            else: raise OSError()
        except OSError:
            self.status.set('不能更改登录启动项；不会覆盖同名的其他配置。')
        self.login.set(startup_owned(p))

    def update_mode(self, n, remembered):
        self.confirmed=n; self.mode.set(MODES[n]); self.remember.set(remembered)
        if n==3:
            self.memory.pack(before=self.login_widget,anchor='w'); self.hint.pack(before=self.login_widget,anchor='w')
        else:
            self.memory.pack_forget(); self.hint.pack_forget()

    def choose(self, n):
        if not self.ready or not self.bound or self.busy or (self.pending_mode and n!=0): return
        if n and n==self.confirmed: return
        if n==3 and n!=self.confirmed and not messagebox.askyesno('启用无人值守','助手可在已同步的权限内免确认读取共享文件、读取已授权网页或运行只读磁盘诊断。不会放行无法核验的网页操作或桌面输入。继续？',default='no',parent=self.root):
            self.mode.set(MODES[self.confirmed]); return
        self.pending_mode=True; self.refresh(); self.send(op='mode',mode=n,remember=False)

    def change_memory(self):
        if self.confirmed!=3: return
        if self.remember.get() and not messagebox.askyesno('记住无人值守','以后启动将直接恢复无人值守，不再询问；此选择仅对本次设备绑定有效。',default='no',parent=self.root):
            self.remember.set(False); return
        self.pending_mode=True; self.refresh(); self.send(op='mode',mode=3,remember=self.remember.get())

    def refresh(self):
        self.switch.configure(state='readonly' if self.ready and self.bound and not self.busy and not self.pending_mode else 'disabled')
        for widget, active in ((self.code, not self.bound), (self.pair, not self.bound), (self.memory,self.bound and not self.pending_mode), (self.grant,self.bound and self.confirmed!=0),(self.unbind, self.bound)):
            widget.configure(state='normal' if self.ready and active and not self.busy else 'disabled')

    def send(self, **message):
        try:
            self.proc.stdin.write(json.dumps(message) + '\n'); self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            self.ready = False; self.refresh()

    def action(self, op):
        if self.busy or not self.ready or (op == 'pair') == self.bound:
            return
        code = self.code.get().strip()
        if op == 'unbind' and not messagebox.askyesno('解除绑定', '撤销这台电脑的连接授权？', default='no', parent=self.root):
            return
        if op == 'pair' and not code:
            self.status.set('请先填写绑定码。'); return
        self.code.delete(0, 'end'); self.busy = True; self.refresh()
        self.status.set('正在处理…'); self.send(op=op, code=code)

    def read(self):
        try:
            for line in self.proc.stdout:
                self.events.put(json.loads(line))
        finally:
            self.events.put({'type': 'stopped', 'value': ''})

    def approval(self, data):
        self.dismiss()
        self.show()  # A transient approval cannot be seen while its parent is withdrawn.
        dialog = tk.Toplevel(self.root); dialog.title('确认本次操作'); dialog.transient(self.root)
        self.dialog = (data['id'], dialog)
        text = tk.Text(dialog, width=54, height=12, wrap='char'); text.pack(fill='both', expand=True)
        text.insert('1.0', data['message']); text.configure(state='disabled')
        def answer(allow):
            self.dismiss()
            if allow and any(v in data['message'] for v in ('"desktop.click"','"desktop.type"')):
                self.hide(); self.root.after(2000,lambda:self.send(op='answer',id=data['id'],allow=True))
            else: self.send(op='answer', id=data['id'], allow=allow)
        if any(v in data['message'] for v in ('"desktop.click"','"desktop.type"')):
            ttk.Label(dialog,text='同意后窗口将隐藏，请在两秒内切回目标窗口。').pack()
        buttons = ttk.Frame(dialog); buttons.pack(fill='x')
        deny = ttk.Button(buttons, text='拒绝', command=lambda: answer(False)); deny.pack(side='left'); deny.focus_set()
        ttk.Button(buttons, text='仅允许本次', command=lambda: answer(True)).pack(side='right')
        dialog.protocol('WM_DELETE_WINDOW', lambda: answer(False))

    def dismiss(self):
        if self.dialog:
            self.dialog[1].destroy(); self.dialog = None

    def poll(self):
        if self.tray:
            self.tray.pump()
            if self.root.state() == 'withdrawn' and not self.tray.connected:
                self.show()
        while not self.events.empty():
            event = self.events.get(); kind, value = event['type'], event['value']
            if kind == 'ready':
                self.ready = True; self.share.set('共享目录：' + value); self.status.set('等待连接')
                if self.login_launch: self.hide(); self.login_launch=False
            elif kind == 'binding':
                self.bound = bool(value); self.owner.set('已绑定：' + value if value else '尚未绑定')
                if not self.bound: self.update_mode(0,False)
            elif kind=='mode':
                self.pending_mode=False; self.update_mode(value['mode'],value['remember'])
            elif kind=='desktop': self.desktop.set(value)
            elif kind in ('status', 'fatal'): self.status.set(value)
            elif kind == 'idle': self.busy = False
            elif kind == 'confirm': self.approval(value)
            elif kind == 'dismiss' and self.dialog and self.dialog[0] == value: self.dismiss()
            elif kind == 'stopped':
                if self.ready: self.status.set('连接器已停止，请退出客户端后重新启动。')
                self.dismiss(); self.ready = False; self.update_mode(0,False); self.desktop.set('桌面未授权')
            self.refresh()
        self.poll_id=self.root.after(60, self.poll)

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.root.after_cancel(self.poll_id)
        self.dismiss()
        try:
            self.proc.stdin.close()  # EOF ends the Go engine and cancels its session.
        except BrokenPipeError:
            pass
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill(); self.proc.wait()
        self.root.destroy()


if __name__ == '__main__':
    root = tk.Tk(); Window(root); root.mainloop()
