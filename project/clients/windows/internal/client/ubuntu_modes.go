package client

import "errors"

// Stored in the encrypted binding, not in global settings. Only the Ubuntu UI calls this.
func (e *Engine) SelectUbuntuMode(mode int, remember bool) error {
	if mode < ModeOff || mode > ModeUnattended || (remember && mode != ModeUnattended) {
		return errors.New("控制模式无效")
	}
	saved := mode
	if mode == ModeUnattended && !remember {
		saved = ModeOrdinary
	}
	changed := mode != e.LocalMode()
	if changed || mode == ModeOff {
		e.SetEnabled(false)
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	c := e.creds
	if c.Token == "" || c.DeviceID == "" {
		return errors.New("设备尚未绑定")
	}
	if c.UbuntuStartupMode != saved {
		c.UbuntuStartupMode = saved
		if err := e.Store.SaveCredentials(c); err != nil {
			e.enabled.Store(false)
			return errors.New("无法保存启动偏好，本次控制已关闭；下次仍用原设置，请重试或解绑")
		}
		e.creds = c
	}
	e.fullControl.Store(mode == ModeOrdinary)
	e.unattended.Store(mode == ModeUnattended)
	e.enabled.Store(mode != ModeOff)
	go func() { _ = e.sendHeartbeat() }()
	return nil
}
func (e *Engine) ConnectedAndEnabled() bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.ready && e.Enabled()
}
func (e *Engine) UbuntuRemembered() bool { return e.credentials().UbuntuStartupMode == ModeUnattended }
func (e *Engine) RestoreUbuntuMode() {
	e.mu.Lock()
	defer e.mu.Unlock()
	c := e.creds
	m := c.UbuntuStartupMode
	if c.Token != "" && c.DeviceID != "" && m >= ModeStandard && m <= ModeUnattended {
		e.fullControl.Store(m == ModeOrdinary)
		e.unattended.Store(m == ModeUnattended)
		e.enabled.Store(true)
	}
}

// Reuse the existing authenticated heartbeat instead of exposing a new control RPC.
func (e *Engine) NotifyUbuntuDesktopChanged() { _ = e.sendHeartbeat() }
