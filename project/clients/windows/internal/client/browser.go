package client

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/gorilla/websocket"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"time"
)

type Browser struct {
	Root     string
	mu       sync.Mutex
	port     string
	process  *exec.Cmd
	sequence int
}

func (b *Browser) ensure(ctx context.Context) error {
	if b.port != "" {
		return nil
	}
	var executable string
	for _, base := range []string{os.Getenv("PROGRAMFILES(X86)"), os.Getenv("PROGRAMFILES"), os.Getenv("LOCALAPPDATA")} {
		if base == "" {
			continue
		}
		path := filepath.Join(base, "Microsoft", "Edge", "Application", "msedge.exe")
		if _, err := os.Stat(path); err == nil {
			executable = path
			break
		}
	}
	if runtime.GOOS == "darwin" {
		home, _ := os.UserHomeDir()
		for _, base := range []string{"/Applications", filepath.Join(home, "Applications")} {
			for _, relative := range []string{"Microsoft Edge.app/Contents/MacOS/Microsoft Edge", "Google Chrome.app/Contents/MacOS/Google Chrome"} {
				path := filepath.Join(base, relative)
				if info, err := os.Stat(path); err == nil && info.Mode().IsRegular() {
					executable = path
					break
				}
			}
			if executable != "" {
				break
			}
		}
	}
	if executable == "" {
		return errors.New("未找到支持的浏览器，请先安装 Microsoft Edge（macOS 也支持 Google Chrome）")
	}
	profile := filepath.Join(b.Root, "browser-profile")
	if err := os.MkdirAll(profile, 0700); err != nil {
		return err
	}
	_ = os.Remove(filepath.Join(profile, "DevToolsActivePort"))
	cmd := exec.Command(executable, "--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1", "--user-data-dir="+profile, "--no-first-run", "--no-default-browser-check", "about:blank")
	hideProcess(cmd)
	if err := cmd.Start(); err != nil {
		return errors.New("无法启动专用 Edge")
	}
	b.process = cmd
	go cmd.Wait()
	for i := 0; i < 80; i++ {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(100 * time.Millisecond):
		}
		data, err := os.ReadFile(filepath.Join(profile, "DevToolsActivePort"))
		if err == nil {
			parts := strings.Split(string(data), "\n")
			if len(parts) > 0 && parts[0] != "" {
				for _, c := range parts[0] {
					if c < '0' || c > '9' {
						return errors.New("浏览器调试端口无效")
					}
				}
				b.port = parts[0]
				return nil
			}
		}
	}
	return errors.New("专用浏览器尚未就绪")
}
func (b *Browser) target(ctx context.Context) (string, error) {
	request, _ := http.NewRequestWithContext(ctx, "GET", "http://127.0.0.1:"+b.port+"/json/list", nil)
	client := &http.Client{Timeout: 5 * time.Second, CheckRedirect: func(_ *http.Request, _ []*http.Request) error { return errors.New("拒绝重定向") }}
	response, err := client.Do(request)
	if err != nil {
		b.port = ""
		return "", errors.New("专用浏览器已关闭，请重新打开")
	}
	defer response.Body.Close()
	var targets []struct {
		Type string `json:"type"`
		WS   string `json:"webSocketDebuggerUrl"`
	}
	if response.StatusCode != 200 || json.NewDecoder(io.LimitReader(response.Body, 65536)).Decode(&targets) != nil {
		return "", errors.New("无法读取浏览器页面")
	}
	for _, target := range targets {
		if target.Type == "page" {
			u, err := url.Parse(target.WS)
			if err == nil && u.Scheme == "ws" && u.Host == "127.0.0.1:"+b.port {
				return target.WS, nil
			}
		}
	}
	return "", errors.New("专用浏览器没有可操作页面")
}
func (b *Browser) call(ctx context.Context, method string, params any) (json.RawMessage, error) {
	target, err := b.target(ctx)
	if err != nil {
		return nil, err
	}
	dialer := websocket.Dialer{HandshakeTimeout: 5 * time.Second}
	connection, _, err := dialer.DialContext(ctx, target, nil)
	if err != nil {
		return nil, errors.New("无法连接专用浏览器")
	}
	defer connection.Close()
	done := make(chan struct{})
	defer close(done)
	go func() {
		select {
		case <-ctx.Done():
			connection.Close()
		case <-done:
		}
	}()
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	connection.SetReadLimit(2 * 1024 * 1024)
	deadline := time.Now().Add(15 * time.Second)
	if t, ok := ctx.Deadline(); ok && t.Before(deadline) {
		deadline = t
	}
	connection.SetReadDeadline(deadline)
	connection.SetWriteDeadline(deadline)
	b.sequence++
	id := b.sequence
	if err = connection.WriteJSON(map[string]any{"id": id, "method": method, "params": params}); err != nil {
		return nil, err
	}
	for {
		var message struct {
			ID     int             `json:"id"`
			Result json.RawMessage `json:"result"`
			Error  json.RawMessage `json:"error"`
		}
		if err = connection.ReadJSON(&message); err != nil {
			return nil, errors.New("浏览器操作中断")
		}
		if message.ID == id {
			if len(message.Error) > 0 {
				return nil, errors.New("浏览器拒绝该操作")
			}
			return message.Result, nil
		}
	}
}
func (b *Browser) evaluate(ctx context.Context, expression string) (any, error) {
	raw, err := b.call(ctx, "Runtime.evaluate", map[string]any{"expression": expression, "returnByValue": true, "awaitPromise": false})
	if err != nil {
		return nil, err
	}
	var result struct {
		Result struct {
			Value   any    `json:"value"`
			Subtype string `json:"subtype"`
		} `json:"result"`
		Exception json.RawMessage `json:"exceptionDetails"`
	}
	if json.Unmarshal(raw, &result) != nil || len(result.Exception) > 0 || result.Result.Subtype == "error" {
		return nil, errors.New("页面元素不存在或无法操作")
	}
	return result.Result.Value, nil
}
func (b *Browser) Execute(ctx context.Context, action string, params json.RawMessage) (any, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	var p struct {
		URL      string `json:"url"`
		Selector string `json:"selector"`
		Text     string `json:"text"`
	}
	if json.Unmarshal(params, &p) != nil {
		return nil, errors.New("浏览器参数无效")
	}
	if action == "browser.open" {
		u, err := url.Parse(p.URL)
		if err != nil || (u.Scheme != "https" && u.Scheme != "http") || u.Host == "" || u.User != nil {
			return nil, errors.New("仅允许不含凭据的 HTTP/HTTPS 地址")
		}
		if err = b.ensure(ctx); err != nil {
			return nil, err
		}
		_, err = b.call(ctx, "Page.navigate", map[string]any{"url": p.URL})
		return map[string]any{"opened": err == nil}, err
	}
	if b.port == "" {
		return nil, errors.New("请先要求助手打开专用浏览器")
	}
	switch action {
	case "browser.snapshot":
		return b.evaluate(ctx, `(()=>({title:document.title,url:location.href,text:(document.body?.innerText||'').slice(0,12000),elements:Array.from(document.querySelectorAll('a,button,input,textarea,select')).slice(0,120).map((e)=>({tag:e.tagName,id:e.id,name:e.getAttribute('name'),type:e.getAttribute('type'),text:(e.innerText||e.getAttribute('aria-label')||'').slice(0,120)}))}))()`)
	case "browser.click", "browser.type":
		if p.Selector == "" || len(p.Selector) > 1024 || len(p.Text) > 8192 {
			return nil, errors.New("选择器或输入文本超出限制")
		}
		selector, _ := json.Marshal(p.Selector)
		text, _ := json.Marshal(p.Text)
		var expression string
		if action == "browser.click" {
			expression = fmt.Sprintf(`(()=>{const e=document.querySelector(%s);if(!e)throw Error('missing');e.click();return {clicked:true}})()`, selector)
		} else {
			expression = fmt.Sprintf(`(()=>{const e=document.querySelector(%s);if(!e||!('value'in e))throw Error('missing');e.focus();const p=e instanceof HTMLTextAreaElement?HTMLTextAreaElement.prototype:HTMLInputElement.prototype;const setter=Object.getOwnPropertyDescriptor(p,'value')?.set;if(setter)setter.call(e,%s);else e.value=%s;e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}));return {typed:true}})()`, selector, text, text)
		}
		return b.evaluate(ctx, expression)
	}
	return nil, errors.New("不支持的浏览器动作")
}

func (b *Browser) Close() {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.process != nil && b.process.Process != nil {
		_ = closeOwnedWindowsTree(b.process.Process.Pid)
		_ = b.process.Process.Kill()
		_, _ = b.process.Process.Wait()
		b.process = nil
	}
	b.port = ""
}

func (b *Browser) ControlRisk(ctx context.Context, action string, params json.RawMessage) (string, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.port == "" {
		return "", errors.New("专用浏览器尚未打开")
	}
	var p struct {
		Selector string `json:"selector"`
	}
	if json.Unmarshal(params, &p) != nil {
		return "", errors.New("选择器无效")
	}
	selector, _ := json.Marshal(p.Selector)
	expression := fmt.Sprintf(`(()=>{const e=document.querySelector(%s);if(!e)throw Error('missing');const nodes=[e,e.closest('button,a,label,[role=button]')].filter(Boolean);return {password:e.type==='password',description:nodes.map(n=>[n.innerText,n.getAttribute('aria-label'),n.getAttribute('title'),n.id,n.getAttribute('name'),n.getAttribute('href'),n.getAttribute('data-action')].filter(Boolean).join(' ')).join(' ').slice(0,4096)}})()`, selector)
	value, err := b.evaluate(ctx, expression)
	if err != nil {
		return "", err
	}
	raw, _ := json.Marshal(value)
	var description struct {
		Password    bool   `json:"password"`
		Description string `json:"description"`
	}
	if json.Unmarshal(raw, &description) != nil {
		return "", errors.New("无法检查控件")
	}
	if strings.TrimSpace(description.Description) == "" {
		return "无法识别网页控件含义，需要授权", nil
	}
	if description.Password || dangerousLabel(description.Description) {
		return "网页控件涉及删除、凭据或高风险确认，需要授权", nil
	}
	return "", nil
}
