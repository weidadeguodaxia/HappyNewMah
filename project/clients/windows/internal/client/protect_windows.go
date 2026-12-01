//go:build windows

package client

import (
	"syscall"
	"unsafe"
)

var crypt32 = syscall.NewLazyDLL("crypt32.dll")
var cryptProtect = crypt32.NewProc("CryptProtectData")
var cryptUnprotect = crypt32.NewProc("CryptUnprotectData")
var kernel32 = syscall.NewLazyDLL("kernel32.dll")
var localFree = kernel32.NewProc("LocalFree")
var moveFileEx = kernel32.NewProc("MoveFileExW")

type blob struct {
	Size uint32
	Data *byte
}

func protect(b []byte, encrypt bool) ([]byte, error) {
	var in, out blob
	in.Size = uint32(len(b))
	if len(b) > 0 {
		in.Data = &b[0]
	}
	p := cryptProtect
	if !encrypt {
		p = cryptUnprotect
	}
	r, _, err := p.Call(uintptr(unsafe.Pointer(&in)), 0, 0, 0, 0, 1, uintptr(unsafe.Pointer(&out)))
	if r == 0 {
		return nil, err
	}
	defer localFree.Call(uintptr(unsafe.Pointer(out.Data)))
	data := unsafe.Slice(out.Data, int(out.Size))
	return append([]byte(nil), data...), nil
}
func seal(b []byte) ([]byte, error)   { return protect(b, true) }
func unseal(b []byte) ([]byte, error) { return protect(b, false) }
func replaceFile(src, dst string) error {
	s, e := syscall.UTF16PtrFromString(src)
	if e != nil {
		return e
	}
	d, e := syscall.UTF16PtrFromString(dst)
	if e != nil {
		return e
	}
	r, _, e := moveFileEx.Call(uintptr(unsafe.Pointer(s)), uintptr(unsafe.Pointer(d)), 0x1|0x8)
	if r == 0 {
		return e
	}
	return nil
}
