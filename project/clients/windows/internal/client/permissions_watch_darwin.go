package client

import (
	"runtime"
	"syscall"
)

// A second pathname pass alone misses an ABA rename and changes to the first
// item during the last item's review. Subscribe before reading, keep vnodes
// pinned, then poll once after all identity, rule and accessibility checks.
// Exceeding the process fd limit must discard the response, not weaken it.
type macWatch struct {
	queue  int
	held   map[macID]int
	failed bool
}

func newMacWatch() (*macWatch, error) {
	syscall.ForkLock.RLock()
	fd, err := syscall.Kqueue()
	if err == nil {
		syscall.CloseOnExec(fd)
	}
	syscall.ForkLock.RUnlock()
	if err != nil {
		return nil, errMacPath
	}
	return &macWatch{queue: fd, held: map[macID]int{}}, nil
}
func (w *macWatch) close() {
	syscall.Close(w.queue)
	for _, fd := range w.held {
		syscall.Close(fd)
	}
}
func (w *macWatch) subscribe(fd int, notes uint32) bool {
	var change syscall.Kevent_t
	syscall.SetKevent(&change, fd, syscall.EVFILT_VNODE, syscall.EV_ADD|syscall.EV_CLEAR)
	change.Fflags = notes
	_, err := syscall.Kevent(w.queue, []syscall.Kevent_t{change}, nil, nil)
	if err != nil {
		w.failed = true
	}
	return !w.failed
}

const macVnodeChanges = syscall.NOTE_DELETE | syscall.NOTE_RENAME | syscall.NOTE_REVOKE | syscall.NOTE_ATTRIB | syscall.NOTE_LINK

func (w *macWatch) observe(n *macNode) bool {
	if w == nil {
		return true
	}
	if w.failed {
		return false
	}
	id := macIdentity(n.st)
	if _, ok := w.held[id]; ok {
		return true
	}
	if len(w.held) >= 1024 {
		w.failed = true
		return false
	}
	fd, _, e := syscall.Syscall(syscall.SYS_FCNTL, n.f.Fd(), syscall.F_DUPFD_CLOEXEC, 0)
	runtime.KeepAlive(n.f)
	if e != 0 {
		w.failed = true
		return false
	}
	w.held[id] = int(fd)
	notes := uint32(macVnodeChanges)
	if n.st.Mode&syscall.S_IFMT == syscall.S_IFREG {
		notes |= syscall.NOTE_WRITE | syscall.NOTE_EXTEND
	}
	return w.subscribe(int(fd), notes)
}

// Also observe membership changes on the particular directory being listed;
// unrelated creates at filesystem root need not invalidate every request.
func (w *macWatch) listing(n *macNode) bool {
	ok := w.subscribe(int(n.f.Fd()), macVnodeChanges|syscall.NOTE_WRITE)
	runtime.KeepAlive(n.f)
	return ok
}
func (w *macWatch) unchanged() bool {
	var events [1]syscall.Kevent_t
	timeout := syscall.Timespec{}
	n, err := syscall.Kevent(w.queue, nil, events[:], &timeout)
	w.failed = w.failed || err != nil || n != 0
	return !w.failed
}
