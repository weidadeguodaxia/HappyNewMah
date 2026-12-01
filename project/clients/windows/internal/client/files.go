package client

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

const chunkSize = 4 * 1024 * 1024
const maxFileSize = int64(2 * 1024 * 1024 * 1024)

func listFiles(ctx context.Context, path string) (any, error) {
	if err := localPath(path); err != nil {
		return nil, err
	}
	items, err := os.ReadDir(path)
	if err != nil {
		return nil, errors.New("无法读取目录")
	}
	out := make([]map[string]any, 0)
	for i, item := range items {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if i >= 200 {
			break
		}
		info, err := item.Info()
		if err != nil {
			continue
		}
		out = append(out, map[string]any{"name": item.Name(), "directory": item.IsDir(), "size": info.Size(), "modifiedAt": info.ModTime().UTC().Format(time.RFC3339)})
	}
	return map[string]any{"entries": out, "truncated": len(items) > 200}, nil
}
func readFile(ctx context.Context, path string, limit int) (any, error) {
	if _, err := regular(path); err != nil {
		return nil, err
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, errors.New("无法读取文件")
	}
	defer f.Close()
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	data, err := io.ReadAll(io.LimitReader(f, int64(limit)+1))
	if err != nil {
		return nil, err
	}
	truncated := len(data) > limit
	if truncated {
		data = data[:limit]
	}
	if bytes.IndexByte(data, 0) >= 0 {
		return nil, errors.New("不是普通文本，请改用文件传输")
	}
	return map[string]any{"content": strings.ToValidUTF8(string(data), "�"), "truncated": truncated}, nil
}
func writeFile(ctx context.Context, path, content string) (any, error) {
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if len(content) > 16384 {
		return nil, errors.New("文本写入超过上限，请改用文件传输")
	}
	if err := localPath(path); err != nil {
		return nil, err
	}
	if info, err := os.Lstat(path); err == nil && !info.Mode().IsRegular() {
		return nil, errors.New("目标不是普通文件")
	} else if err != nil && !os.IsNotExist(err) {
		return nil, errors.New("无法核验目标文件")
	}
	directory := filepath.Dir(path)
	temporary, err := os.CreateTemp(directory, ".hnm-write-")
	if err != nil {
		return nil, errors.New("无法安全创建临时文件")
	}
	name := temporary.Name()
	defer os.Remove(name)
	if err = temporary.Chmod(0600); err == nil {
		_, err = temporary.WriteString(content)
	}
	if err == nil {
		err = temporary.Sync()
	}
	closeErr := temporary.Close()
	if err == nil {
		err = closeErr
	}
	if err != nil {
		return nil, err
	}
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if err = replaceFile(name, path); err != nil {
		return nil, errors.New("无法原子保存目标文件")
	}
	return map[string]any{"bytesWritten": len(content)}, nil
}

type Transfer struct {
	ID        string `json:"id"`
	DeviceID  string `json:"deviceId"`
	Direction string `json:"direction"`
	Name      string `json:"name"`
	Size      int64  `json:"size"`
	SHA256    string `json:"sha256"`
	Offset    int64  `json:"offset"`
	Status    string `json:"status"`
}
type fileResponse struct {
	Transfer  Transfer `json:"transfer"`
	ChunkSize int      `json:"chunkSize"`
}

func retryPause(ctx context.Context, attempt int) error {
	delay := time.Second * time.Duration(attempt+1)
	if delay > 5*time.Second {
		delay = 5 * time.Second
	}
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-time.After(delay):
		return nil
	}
}
func (e *Engine) fileRequest(ctx context.Context, method, path string, body io.Reader, contentType string, headers map[string]string) (*http.Response, error) {
	for attempt := 0; attempt < 12; attempt++ {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if seeker, ok := body.(io.Seeker); ok {
			if _, err := seeker.Seek(0, io.SeekStart); err != nil {
				return nil, err
			}
		}
		request, err := http.NewRequestWithContext(ctx, method, e.endpoint()+path, body)
		if err != nil {
			return nil, err
		}
		creds := e.credentials()
		if creds.Token == "" {
			return nil, errors.New("设备已解绑")
		}
		request.Header.Set("Authorization", "Bearer "+creds.Token)
		if contentType != "" {
			request.Header.Set("Content-Type", contentType)
		}
		for key, value := range headers {
			request.Header.Set(key, value)
		}
		fileHTTP := *e.HTTP
		fileHTTP.Timeout = 30 * time.Minute
		response, err := fileHTTP.Do(request)
		if err == nil && response.StatusCode < 500 && response.StatusCode != 429 {
			return response, nil
		}
		if response != nil {
			response.Body.Close()
		}
		if attempt == 11 {
			return nil, errors.New("文件传输重试次数已达上限，进度已保留")
		}
		if err = retryPause(ctx, attempt); err != nil {
			return nil, err
		}
	}
	return nil, errors.New("文件服务不可用")
}
func (e *Engine) fileJSON(ctx context.Context, method, path string, value any) (Transfer, error) {
	var raw []byte
	if value != nil {
		raw, _ = json.Marshal(value)
	}
	response, err := e.fileRequest(ctx, method, path, bytes.NewReader(raw), "application/json", nil)
	if err != nil {
		return Transfer{}, errors.New("文件服务连接中断，可使用同一传输编号重试")
	}
	defer response.Body.Close()
	if response.StatusCode != 200 && response.StatusCode != 201 {
		return Transfer{}, fmt.Errorf("文件服务拒绝请求（%d）", response.StatusCode)
	}
	var result fileResponse
	if err = json.NewDecoder(io.LimitReader(response.Body, 16384)).Decode(&result); err != nil {
		return Transfer{}, errors.New("文件服务响应无效")
	}
	t := result.Transfer
	if !uuidPattern.MatchString(t.ID) || t.Size < 0 || t.Size > maxFileSize || t.Offset < 0 || t.Offset > t.Size || len(t.SHA256) != 64 {
		return Transfer{}, errors.New("文件元信息无效")
	}
	return t, nil
}
func fileHash(ctx context.Context, f *os.File) (string, error) {
	h := sha256.New()
	buffer := make([]byte, 1024*1024)
	for {
		if ctx.Err() != nil {
			return "", ctx.Err()
		}
		n, err := f.Read(buffer)
		if n > 0 {
			h.Write(buffer[:n])
		}
		if err == io.EOF {
			break
		}
		if err != nil {
			return "", err
		}
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}
func (e *Engine) uploadFile(ctx context.Context, path, id string) (any, error) {
	info, err := regular(path)
	if err != nil {
		return nil, err
	}
	if info.Size() > maxFileSize {
		return nil, errors.New("单文件上限为2GiB")
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, errors.New("无法打开待上传文件")
	}
	defer f.Close()
	hash, err := fileHash(ctx, f)
	if err != nil {
		return nil, err
	}
	return e.upload(ctx, filepath.Base(path), info.Size(), hash, id, f)
}
func (e *Engine) uploadBytes(ctx context.Context, name string, data []byte, id string) (any, error) {
	hash := sha256.Sum256(data)
	return e.upload(ctx, name, int64(len(data)), hex.EncodeToString(hash[:]), id, bytes.NewReader(data))
}
func (e *Engine) upload(ctx context.Context, name string, size int64, hash, id string, source io.ReadSeeker) (any, error) {
	if id == "" {
		var raw [16]byte
		if _, err := rand.Read(raw[:]); err != nil {
			return nil, err
		}
		raw[6] = (raw[6] & 0x0f) | 0x40
		raw[8] = (raw[8] & 0x3f) | 0x80
		hexID := hex.EncodeToString(raw[:])
		id = hexID[:8] + "-" + hexID[8:12] + "-" + hexID[12:16] + "-" + hexID[16:20] + "-" + hexID[20:]
	}
	value := map[string]any{"id": id, "name": name, "size": size, "sha256": hash}
	t, err := e.fileJSON(ctx, "POST", "/files", value)
	if err != nil {
		return nil, err
	}
	if t.Direction != "from_device" || t.Size != size || t.SHA256 != hash {
		return nil, errors.New("上传对象与本机文件不一致")
	}
	buffer := make([]byte, chunkSize)
	for t.Offset < size {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if _, err = source.Seek(t.Offset, io.SeekStart); err != nil {
			return nil, err
		}
		remaining := size - t.Offset
		n := len(buffer)
		if int64(n) > remaining {
			n = int(remaining)
		}
		if _, err = io.ReadFull(source, buffer[:n]); err != nil {
			return nil, err
		}
		response, err := e.fileRequest(ctx, "PUT", "/files/"+t.ID+"/chunks?offset="+strconv.FormatInt(t.Offset, 10), bytes.NewReader(buffer[:n]), "application/octet-stream", nil)
		if err != nil {
			return nil, errors.New("上传中断，文件已保留，可使用同一传输编号续传")
		}
		var result fileResponse
		decodeErr := json.NewDecoder(io.LimitReader(response.Body, 16384)).Decode(&result)
		response.Body.Close()
		if response.StatusCode != 200 || decodeErr != nil {
			return nil, errors.New("上传分块失败，可查询当前进度后续传")
		}
		if result.Transfer.ID != t.ID || result.Transfer.Offset != t.Offset+int64(n) {
			return nil, errors.New("上传进度不符合预期")
		}
		t = result.Transfer
	}
	t, err = e.fileJSON(ctx, "POST", "/files/"+t.ID+"/complete", map[string]any{})
	if err != nil {
		return nil, err
	}
	if t.Status != "complete" || t.SHA256 != hash || t.Size != size {
		return nil, errors.New("上传校验未完成")
	}
	result := map[string]any{"transferId": t.ID, "size": size, "sha256": hash}
	if strings.HasSuffix(name, ".png") {
		result["mimeType"] = "image/png"
	}
	return result, nil
}
func (e *Engine) downloadFile(ctx context.Context, path, id string) (any, error) {
	if err := localPath(path); err != nil {
		return nil, err
	}
	if info, err := os.Lstat(path); err == nil && !info.Mode().IsRegular() {
		return nil, errors.New("目标不是普通文件")
	}
	t, err := e.fileJSON(ctx, "GET", "/files/"+id, nil)
	if err != nil {
		return nil, err
	}
	if t.Status != "complete" || t.Direction != "to_device" {
		return nil, errors.New("文件尚未完成或下载方向不符")
	}
	// Stable UUID-based partial path permits resume without overwriting the destination.
	partial := path + ".hnm-" + id + ".part"
	if info, err := os.Lstat(partial); err == nil && !info.Mode().IsRegular() {
		return nil, errors.New("临时路径不是普通文件")
	}
	f, err := os.OpenFile(partial, os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return nil, errors.New("无法创建下载文件")
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil, err
	}
	offset := info.Size()
	if offset > t.Size {
		return nil, errors.New("现有下载进度与文件不符")
	}
	if _, err = f.Seek(offset, io.SeekStart); err != nil {
		return nil, err
	}
	failures := 0
	for offset < t.Size {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		end := offset + chunkSize - 1
		if end >= t.Size {
			end = t.Size - 1
		}
		headers := map[string]string{"Range": fmt.Sprintf("bytes=%d-%d", offset, end)}
		response, err := e.fileRequest(ctx, "GET", "/files/"+id+"/content", nil, "", headers)
		if err != nil {
			return nil, err
		}
		expectedRange := fmt.Sprintf("bytes %d-%d/%d", offset, end, t.Size)
		if response.StatusCode != 206 || response.Header.Get("Content-Range") != expectedRange {
			response.Body.Close()
			return nil, errors.New("服务端不支持所需续传位置")
		}
		n, copyErr := io.CopyBuffer(f, io.LimitReader(response.Body, end-offset+2), make([]byte, 1024*1024))
		response.Body.Close()
		expected := end - offset + 1
		if n > expected {
			_ = f.Truncate(offset)
			_, _ = f.Seek(offset, io.SeekStart)
			return nil, errors.New("服务端返回的分块超出范围")
		}
		offset += n
		if copyErr != nil || n != expected {
			failures++
			if failures > 12 {
				return nil, errors.New("下载连续中断，续传文件已保留")
			}
			if err = retryPause(ctx, failures-1); err != nil {
				return nil, err
			}
			continue
		}
		failures = 0
	}
	if err = f.Sync(); err != nil {
		return nil, err
	}
	if _, err = f.Seek(0, io.SeekStart); err != nil {
		return nil, err
	}
	hash, err := fileHash(ctx, f)
	if err != nil {
		return nil, err
	}
	if hash != t.SHA256 {
		return nil, errors.New("下载哈希校验失败，未覆盖目标文件")
	}
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if err = f.Close(); err != nil {
		return nil, err
	}
	if err = replaceFile(partial, path); err != nil {
		return nil, errors.New("校验通过但无法保存目标文件")
	}
	return map[string]any{"transferId": id, "size": t.Size, "sha256": hash}, nil
}
