//go:build windows

package client

import (
	"context"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf16"
)

func (NativePlatform) ControlRisk(parent context.Context, c Command) (string, error) {
	if !desktopReady() {
		return "", errors.New("桌面不可访问")
	}
	var p struct {
		X int `json:"x"`
		Y int `json:"y"`
	}
	_ = json.Unmarshal(c.Params, &p)
	target := "[System.Windows.Automation.AutomationElement]::FocusedElement"
	if c.Action == "desktop.click" {
		target = "[System.Windows.Automation.AutomationElement]::FromPoint([System.Windows.Point]::new(" + strconv.Itoa(p.X) + "," + strconv.Itoa(p.Y) + "))"
	}
	script := `$ErrorActionPreference='Stop';Add-Type -AssemblyName UIAutomationClient;Add-Type -AssemblyName UIAutomationTypes;Add-Type -AssemblyName WindowsBase;$e=` + target + `;if($null -eq $e){exit 2};$names=@();$password=$false;$pidValue=$e.Current.ProcessId;for($i=0;$i -lt 4 -and $null -ne $e;$i++){$names+=($e.Current.Name+' '+$e.Current.AutomationId);$password=$password -or $e.Current.IsPassword;$e=[System.Windows.Automation.TreeWalker]::ControlViewWalker.GetParent($e)};$proc=Get-Process -Id $pidValue;[Console]::OutputEncoding=[Text.UTF8Encoding]::new();@{description=($names -join ' ');password=$password;process=$proc.ProcessName;pid=$pidValue}|ConvertTo-Json -Compress`
	units := utf16.Encode([]rune(script))
	raw := make([]byte, 2*len(units))
	for i, u := range units {
		binary.LittleEndian.PutUint16(raw[2*i:], u)
	}
	ctx, cancel := context.WithTimeout(parent, 5*time.Second)
	defer cancel()
	command := exec.CommandContext(ctx, os.Getenv("SystemRoot")+`\System32\WindowsPowerShell\v1.0\powershell.exe`, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", base64.StdEncoding.EncodeToString(raw))
	hideProcess(command)
	var output cappedOutput
	command.Stdout = &output
	command.Stderr = &output
	if command.Run() != nil || output.truncated {
		return "", errors.New("无法核验桌面元素")
	}
	var value struct {
		Description string `json:"description"`
		Password    bool   `json:"password"`
		Process     string `json:"process"`
		PID         int    `json:"pid"`
	}
	if json.Unmarshal(output.buf.Bytes(), &value) != nil {
		return "", errors.New("桌面元素数据无效")
	}
	if value.PID == os.Getpid() {
		return "客户端自身的控制和授权只能在本机操作", nil
	}
	if strings.TrimSpace(value.Description) == "" {
		return "无法识别桌面控件含义，需要授权", nil
	}
	if value.Password || dangerousLabel(value.Description) || regexp.MustCompile(`(?i)(运行|(^|\s)run($|\s))`).MatchString(value.Description) {
		return "桌面控件涉及删除、凭据或高风险确认，需要授权", nil
	}
	switch strings.ToLower(value.Process) {
	case "cmd", "powershell", "pwsh", "windowsterminal", "conhost", "regedit", "mmc", "taskmgr", "rundll32", "securityhealthsystray":
		return "终端或系统管理窗口输入需要核对授权", nil
	}
	return "", nil
}
