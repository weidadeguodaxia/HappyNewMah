//go:build linux && hnm_ubuntu

package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os/exec"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// Fixed, noninteractive, unprivileged probes. No device paths from callers, shell,
// sudo, raw disk handles, mount attempts or filesystem checks.
type boundedOutput struct {
	buf   bytes.Buffer
	limit int
}

func (b *boundedOutput) Write(p []byte) (int, error) {
	if len(p) > b.limit-b.buf.Len() {
		return 0, errors.New("output limit")
	}
	return b.buf.Write(p)
}
func diskRead(ctx context.Context, path string, args ...string) ([]byte, bool, error) {
	ctx, cancel := context.WithTimeout(ctx, 4*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, path, args...)
	cmd.Env = []string{"LC_ALL=C", "PATH=/usr/bin:/bin", "SYSTEMD_COLORS=0"}
	cmd.WaitDelay = time.Second
	out, warn := &boundedOutput{limit: 512 * 1024}, &boundedOutput{limit: 8192}
	cmd.Stdout = out
	cmd.Stderr = warn
	err := cmd.Run()
	return out.buf.Bytes(), warn.buf.Len() != 0, err
}

type diskRow struct {
	Name          string `json:"name"`
	Parent        string `json:"parent,omitempty"`
	Kind          string `json:"kind"`
	Size          uint64 `json:"bytes"`
	Filesystem    string `json:"filesystem,omitempty"`
	BlockReadOnly bool   `json:"blockReadOnly"`
	Removable     bool   `json:"removable"`
	Mounted       bool   `json:"mounted"`
}

var deviceToken = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._!-]{0,39}$`)

func token(s string) string {
	if deviceToken.MatchString(s) {
		return s
	}
	return ""
}
func inventory(raw []byte) ([]diskRow, bool, error) {
	var v struct {
		BlockDevices []struct {
			Kname, Pkname, Type, Fstype string
			Size                        uint64
			Ro, Rm                      bool
			Mountpoints                 []*string
		} `json:"blockdevices"`
	}
	if err := json.Unmarshal(raw, &v); err != nil || v.BlockDevices == nil {
		return nil, false, errors.New("无法解析块设备列表")
	}
	rows := []diskRow{}
	truncated := false
	for _, d := range v.BlockDevices {
		if token(d.Kname) == "" || d.Type == "loop" {
			continue
		}
		if len(rows) >= 96 {
			truncated = true
			break
		}
		r := diskRow{Name: d.Kname, Parent: token(d.Pkname), Kind: token(d.Type), Size: d.Size, Filesystem: token(d.Fstype), BlockReadOnly: d.Ro, Removable: d.Rm}
		for _, m := range d.Mountpoints {
			if m != nil && *m != "" {
				r.Mounted = true
				break
			}
		}
		rows = append(rows, r)
	}
	return rows, truncated, nil
}

type diskEvent struct {
	UTC      string `json:"utc,omitempty"`
	Device   string `json:"device,omitempty"`
	Category string `json:"category"`
}
type journalView struct {
	Status    string      `json:"status"`
	Events    []diskEvent `json:"events"`
	Truncated bool        `json:"truncated,omitempty"`
}

var issues = []struct {
	code    string
	pattern *regexp.Regexp
}{
	{"mount_rejected_unspecified", regexp.MustCompile(`wrong fs type, bad option|error mounting.*exited with non-zero`)},
	{"io_error", regexp.MustCompile(`i/o error|critical medium error|uncorrectable (read|error)|medium error`)},
	{"windows_hibernation", regexp.MustCompile(`hibernat|unsafe state.*windows|windows.*fast restart`)},
	{"dirty_filesystem", regexp.MustCompile(`volume is dirty|dirty bit|unclean file system|unclean filesystem`)},
	{"filesystem_metadata_error", regexp.MustCompile(`bad superblock|invalid superblock|metadata corruption|ext4-fs error|filesystem corruption`)},
	{"filesystem_unsupported", regexp.MustCompile(`unknown filesystem type|unsupported filesystem|unknown file system`)},
	{"read_only", regexp.MustCompile(`remounting filesystem read-only|write.protect is on|read-only file system`)},
	{"device_busy", regexp.MustCompile(`device or resource busy|target is busy|already mounted`)},
	{"access_denied", regexp.MustCompile(`permission denied|not authorized`)},
	{"mount_failed", regexp.MustCompile(`failed to mount|error mounting|mount failed`)},
}
var kernelStorage = regexp.MustCompile(`(?i)\b(?:nvme[0-9]+(?:n[0-9]+(?:p[0-9]+)?)?|sd[a-z]+[0-9]*|mmcblk[0-9]+(?:p[0-9]+)?|ata[0-9]+|EXT4-fs|ntfs3|exfat|btrfs|xfs|fat-fs)\b`)

func journal(raw []byte, limited bool, err error, kernel bool, known map[string]bool) journalView {
	v := journalView{Status: "no_visible_entries", Events: []diskEvent{}}
	if err != nil {
		v.Status = "unavailable"
		return v
	}
	records := 0
	for _, line := range bytes.Split(raw, []byte{'\n'}) {
		var entry struct {
			Message   string `json:"MESSAGE"`
			Timestamp string `json:"__REALTIME_TIMESTAMP"`
		}
		if json.Unmarshal(line, &entry) != nil {
			continue
		}
		records++
		msg := strings.ToLower(entry.Message)
		dev := ""
		for _, word := range strings.FieldsFunc(msg, func(r rune) bool { return !(r >= 'a' && r <= 'z' || r >= '0' && r <= '9' || r == '-' || r == '_') }) {
			if known[word] {
				dev = word
				break
			}
		}
		if kernel && dev == "" && !kernelStorage.MatchString(msg) {
			continue
		}
		for _, issue := range issues {
			if issue.pattern.MatchString(msg) {
				e := diskEvent{Device: dev, Category: issue.code}
				if us, er := strconv.ParseInt(entry.Timestamp, 10, 64); er == nil && us > 0 && us < 4102444800000000 {
					e.UTC = time.UnixMicro(us).UTC().Format(time.RFC3339)
				}
				if len(v.Events) == 24 {
					v.Truncated = true
					v.Events = v.Events[1:]
				}
				v.Events = append(v.Events, e)
				break
			}
		}
	}
	if records > 0 {
		v.Status = "sampled"
	}
	if limited {
		v.Status = "limited_visibility"
	}
	return v
}
func (ubuntu) DiskDiagnostics(ctx context.Context) (any, error) {
	raw, _, err := diskRead(ctx, "/usr/bin/lsblk", "--json", "--list", "--bytes", "--exclude", "7", "--output", "KNAME,PKNAME,TYPE,SIZE,RO,RM,FSTYPE,MOUNTPOINTS")
	rows, truncated, parseErr := inventory(raw)
	status := "available"
	if err != nil || parseErr != nil {
		status = "unavailable"
		rows = []diskRow{}
	}
	known := map[string]bool{}
	for _, d := range rows {
		known[d.Name] = true
	}
	readJournal := func(kernel bool) journalView {
		args := []string{"--no-pager", "--boot=0", "--since=-2h", "--lines=200", "--output=json", "--output-fields=MESSAGE"}
		if kernel {
			args = append(args, "--dmesg")
		} else {
			args = append(args, "--unit=udisks2.service")
		}
		data, warn, err := diskRead(ctx, "/usr/bin/journalctl", args...)
		return journal(data, warn, err, kernel, known)
	}
	k, u := readJournal(true), readJournal(false)
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if status == "unavailable" && len(k.Events)+len(u.Events) == 0 {
		return nil, errors.New("无法读取块设备列表，也未取得相关错误线索；请提供挂载报错原文，不要据此判断硬盘健康")
	}
	return map[string]any{"inventoryStatus": status, "devices": rows, "devicesTruncated": truncated, "kernel": k, "udisks2": u, "note": "本次启动最近两小时，每个日志源最多检查最近 200 条可见记录。未识别到错误不等于硬盘健康；未读取 SMART 或运行修复。"}, nil
}
