package client

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"sort"
	"sync"
	"time"
)

type Store struct {
	root    string
	mu      sync.Mutex
	entries map[string]Entry
}

func NewStore(root string) (*Store, error) {
	if err := os.MkdirAll(root, 0700); err != nil {
		return nil, err
	}
	s := &Store{root: root, entries: map[string]Entry{}}
	raw, err := s.read("journal.bin")
	if err == nil {
		if err = json.Unmarshal(raw, &s.entries); err != nil {
			return nil, errors.New("任务记录无法读取，请保留数据并联系管理员")
		}
	}
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	// The process cannot know whether interrupted side effects finished. Never replay.
	changed := false
	for id, e := range s.entries {
		if !Terminal(e.Event.State) {
			e.Event.State = "interrupted"
			e.Event.Error = "客户端上次退出，操作结果需要核对"
			e.Acked = false
			s.entries[id] = e
			changed = true
		}
	}
	if changed {
		if err = s.save(); err != nil {
			return nil, err
		}
	}
	return s, nil
}
func (s *Store) read(name string) ([]byte, error) {
	b, e := os.ReadFile(filepath.Join(s.root, name))
	if e != nil {
		return nil, e
	}
	return unseal(b)
}
func (s *Store) write(name string, raw []byte) error {
	encrypted, err := seal(raw)
	if err != nil {
		return err
	}
	f, err := os.CreateTemp(s.root, ".pending-")
	if err != nil {
		return err
	}
	temp := f.Name()
	defer os.Remove(temp)
	if err = f.Chmod(0600); err == nil {
		_, err = f.Write(encrypted)
	}
	if err == nil {
		err = f.Sync()
	}
	closeErr := f.Close()
	if err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	return replaceFile(temp, filepath.Join(s.root, name))
}
func (s *Store) Credentials() (Credentials, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var c Credentials
	b, e := s.read("credentials.bin")
	if e != nil {
		return c, e
	}
	e = json.Unmarshal(b, &c)
	return c, e
}
func (s *Store) SaveCredentials(c Credentials) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	b, e := json.Marshal(c)
	if e != nil {
		return e
	}
	return s.write("credentials.bin", b)
}
func (s *Store) ClearCredentials() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	e := os.Remove(filepath.Join(s.root, "credentials.bin"))
	if errors.Is(e, os.ErrNotExist) {
		return nil
	}
	return e
}
func (s *Store) save() error {
	ids := make([]string, 0, len(s.entries))
	for id := range s.entries {
		ids = append(ids, id)
	}
	sort.Slice(ids, func(i, j int) bool { return s.entries[ids[i]].UpdatedAt > s.entries[ids[j]].UpdatedAt })
	for _, id := range ids[minimum(256, len(ids)):] {
		entry := s.entries[id]
		if Terminal(entry.Event.State) && entry.Acked {
			entry.Event.Result = nil
			s.entries[id] = entry
		}
	}
	b, e := json.Marshal(s.entries)
	if e != nil {
		return e
	}
	return s.write("journal.bin", b)
}
func commandHash(c Command) string {
	var canonical any
	_ = json.Unmarshal(c.Params, &canonical)
	b, _ := json.Marshal(struct {
		Action string
		Params any
	}{c.Action, canonical})
	h := sha256.Sum256(b)
	return hex.EncodeToString(h[:])
}
func (s *Store) Begin(c Command) (Entry, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	hash := commandHash(c)
	if old, ok := s.entries[c.TaskID]; ok {
		if old.Hash == "unseen-tombstone" {
			return old, false, nil
		}
		if old.Hash != hash {
			return old, false, errors.New("任务编号与原参数不一致")
		}
		return old, false, nil
	}
	// Do not evict old IDs: removing them could permit a stale command to execute twice.
	if len(s.entries) >= 20000 {
		return Entry{}, false, errors.New("任务记录已满，请联系管理员归档，拒绝执行新任务")
	}
	entry := Entry{Hash: hash, UpdatedAt: time.Now().UnixNano(), Event: Event{Type: "task", TaskID: c.TaskID, State: "received"}}
	s.entries[c.TaskID] = entry
	if e := s.save(); e != nil {
		delete(s.entries, c.TaskID)
		return Entry{}, false, e
	}
	return entry, true, nil
}
func (s *Store) Update(e Event) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	old, ok := s.entries[e.TaskID]
	if !ok {
		return errors.New("任务记录不存在")
	}
	previous := old
	old.Event = e
	old.Acked = false
	old.UpdatedAt = time.Now().UnixNano()
	s.entries[e.TaskID] = old
	if err := s.save(); err != nil {
		s.entries[e.TaskID] = previous
		return err
	}
	return nil
}
func (s *Store) Events() []Event {
	s.mu.Lock()
	defer s.mu.Unlock()
	entries := make([]Entry, 0, len(s.entries))
	for _, entry := range s.entries {
		if !entry.Acked {
			entries = append(entries, entry)
		}
	}
	sort.Slice(entries, func(i, j int) bool { return entries[i].UpdatedAt > entries[j].UpdatedAt })
	if len(entries) > 256 {
		entries = entries[:256]
	}
	out := make([]Event, 0, len(entries))
	for _, entry := range entries {
		out = append(out, entry.Event)
	}
	return out
}
func minimum(a, b int) int {
	if a < b {
		return a
	}
	return b
}
func Terminal(s string) bool {
	switch s {
	case "succeeded", "failed", "cancelled", "denied", "interrupted":
		return true
	}
	return false
}

// Verify encryption and an atomic durable write before consuming a binding code.
// Keep all existing IDs and results intact until the new binding is accepted.
func (s *Store) PreparePairing() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.save()
}

func (s *Store) ResetJournal() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	previous := s.entries
	s.entries = map[string]Entry{}
	if err := s.save(); err != nil {
		s.entries = previous
		return err
	}
	return nil
}

func (s *Store) Acknowledge(id, state string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	entry, ok := s.entries[id]
	if !ok {
		return errors.New("服务端确认了未知任务")
	}
	if entry.Event.State != state {
		return nil
	}
	if entry.Acked {
		return nil
	}
	previous := entry
	entry.Acked = true
	s.entries[id] = entry
	if err := s.save(); err != nil {
		s.entries[id] = previous
		return err
	}
	return nil
}
func (s *Store) Reconcile(id string) (Event, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if entry, ok := s.entries[id]; ok {
		return entry.Event, nil
	}
	if !uuidPattern.MatchString(id) || len(s.entries) >= 20000 {
		return Event{}, errors.New("无法安全核对未知任务")
	}
	event := Event{Type: "task", TaskID: id, State: "interrupted", Unseen: true, Error: "本机没有收到该任务，未执行任何操作"}
	s.entries[id] = Entry{Hash: "unseen-tombstone", UpdatedAt: time.Now().UnixNano(), Event: event}
	if err := s.save(); err != nil {
		delete(s.entries, id)
		return Event{}, err
	}
	return event, nil
}
