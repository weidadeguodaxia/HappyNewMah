//go:build windows

package client

import (
	"context"
	"errors"
	"runtime"
	"sync"
	"time"
	"unsafe"
)

type desktopPointerSession struct {
	stop  chan struct{}
	done  chan struct{}
	ready chan error
}

var desktopPointerSessionMu sync.Mutex
var activeDesktopPointerSession *desktopPointerSession
var getAsyncKeyState = user32.NewProc("GetAsyncKeyState")

func desktopPointerSessionActive() bool {
	desktopPointerSessionMu.Lock()
	defer desktopPointerSessionMu.Unlock()
	return activeDesktopPointerSession != nil
}

func startDesktopPointerSession() error {
	desktopPointerSessionMu.Lock()
	if activeDesktopPointerSession != nil {
		desktopPointerSessionMu.Unlock()
		return nil
	}
	session := &desktopPointerSession{stop: make(chan struct{}), done: make(chan struct{}), ready: make(chan error, 1)}
	activeDesktopPointerSession = session
	desktopPointerSessionMu.Unlock()
	go session.run()
	select {
	case err := <-session.ready:
		if err != nil {
			stopDesktopPointerSession()
		}
		return err
	case <-time.After(3 * time.Second):
		stopDesktopPointerSession()
		return errors.New("无法启动受控鼠标提示")
	}
}

func (s *desktopPointerSession) run() {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	defer close(s.done)
	var pos struct{ X, Y int32 }
	if ok, _, _ := getCursorPos.Call(uintptr(unsafe.Pointer(&pos))); ok == 0 {
		s.ready <- errors.New("无法读取鼠标位置")
		return
	}
	overlay, err := newPointerOverlay(int(pos.X), int(pos.Y))
	if err != nil {
		s.ready <- err
		return
	}
	defer overlay.close()
	// Keep the edge light alive between commands in an explicit control session.
	glowCtx, cancelGlow := context.WithCancel(context.Background())
	defer cancelGlow()
	endGlow := windowsControlGlow.begin(glowCtx, time.Now(), runWindowsControlGlow)
	defer endGlow()
	pressed := false
	if state, _, _ := getAsyncKeyState.Call(0x01); int16(state) < 0 {
		pressed = true
		overlay.pressed(true)
	}
	s.ready <- nil
	ticker := time.NewTicker(32 * time.Millisecond)
	defer ticker.Stop()
	for {
		select {
		case <-s.stop:
			return
		case <-ticker.C:
			ok, _, _ := getCursorPos.Call(uintptr(unsafe.Pointer(&pos)))
			if !desktopReady() || ok == 0 {
				return
			}
			overlay.move(int(pos.X), int(pos.Y))
			state, _, _ := getAsyncKeyState.Call(0x01)
			down := int16(state) < 0
			if down != pressed {
				overlay.pressed(down)
				pressed = down
			}
		}
	}
}

func stopDesktopPointerSession() {
	desktopPointerSessionMu.Lock()
	session := activeDesktopPointerSession
	activeDesktopPointerSession = nil
	if session != nil {
		select {
		case <-session.done:
		default:
			close(session.stop)
		}
	}
	desktopPointerSessionMu.Unlock()
	if session != nil {
		<-session.done
	}
}
