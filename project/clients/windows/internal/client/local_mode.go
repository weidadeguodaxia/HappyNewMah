package client

import "errors"

// Local UI only. Nothing in the device protocol can change the saved preference.
const (
	ModeOff = iota
	ModeStandard
	ModeOrdinary
	ModeUnattended
)

func (e *Engine) LocalMode() int {
	switch {
	case !e.Enabled():
		return ModeOff
	case e.Unattended():
		return ModeUnattended
	case e.FullControl():
		return ModeOrdinary
	default:
		return ModeStandard
	}
}

// 0.9.4 saved unattended as a reminder, not permission to restore control.
func windowsStartupMode(c Credentials) int {
	if c.Token == "" || c.DeviceID == "" {
		return ModeOff
	}
	switch c.WindowsStartupMode {
	case ModeStandard, ModeOrdinary, ModeUnattended:
		return c.WindowsStartupMode
	case ModeOff:
		if c.RememberMode == ModeStandard || c.RememberMode == ModeOrdinary {
			return c.RememberMode
		}
	}
	return ModeOff
}
func (e *Engine) RememberedMode() int { return windowsStartupMode(e.credentials()) }

func (e *Engine) SelectLocalMode(mode int, remember bool) error {
	if remember && mode != ModeUnattended {
		return errors.New("只有无人值守需要单独记住偏好")
	}
	saved := mode
	if mode == ModeUnattended && !remember {
		saved = ModeOrdinary
	}
	return e.selectWindowsMode(mode, saved)
}

// A portable copy shares the binding but must not grant future installed launches control.
func (e *Engine) SelectPortableMode(mode int) error { return e.selectWindowsMode(mode, ModeOff) }

func (e *Engine) selectWindowsMode(mode, saved int) error {
	if mode < ModeOff || mode > ModeUnattended {
		return errors.New("控制模式无效")
	}
	changed := mode != e.LocalMode()
	if changed || mode == ModeOff {
		e.SetEnabled(false)
	}
	e.mu.Lock()
	c := e.creds
	if c.Token == "" || c.DeviceID == "" {
		e.mu.Unlock()
		if mode == ModeOff {
			return nil
		}
		return errors.New("请先绑定设备")
	}
	if c.WindowsStartupMode != saved || c.RememberMode != ModeOff {
		c.WindowsStartupMode, c.RememberMode = saved, ModeOff
		if err := e.Store.SaveCredentials(c); err != nil {
			e.mu.Unlock()
			e.SetEnabled(false)
			return errors.New("无法保存启动偏好，本次控制已关闭；下次仍用原设置，请重试或解绑")
		}
		e.creds = c
	}
	if changed {
		e.restoredLocalControl.Store(false)
	}
	e.fullControl.Store(mode == ModeOrdinary)
	e.unattended.Store(mode == ModeUnattended)
	e.enabled.Store(mode != ModeOff)
	e.mu.Unlock()
	if mode == ModeUnattended {
		e.closeNetworkStreams()
	}
	go func() { _ = e.sendHeartbeat() }()
	return nil
}

// Only the installed Windows UI calls this, before connecting to the device service.
func (e *Engine) RestoreLocalMode() {
	e.mu.Lock()
	defer e.mu.Unlock()
	m := windowsStartupMode(e.creds)
	e.restoredLocalControl.Store(m == ModeOrdinary || m == ModeUnattended)
	e.fullControl.Store(m == ModeOrdinary)
	e.unattended.Store(m == ModeUnattended)
	e.enabled.Store(m != ModeOff)
}

// Reserve the same idle gate used by updates so a migration cannot interrupt a task.
func (e *Engine) ReserveInstall() bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.active != "" || e.updating || e.routeSwitching {
		return false
	}
	e.updating = true
	return true
}
func (e *Engine) CancelInstall() { e.mu.Lock(); defer e.mu.Unlock(); e.updating = false }
