package client

import "testing"

func TestUbuntuStartupMatrix(t *testing.T) {
	s, err := NewStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	binding := Credentials{Token: "test-only", DeviceID: testID}
	if err = s.SaveCredentials(binding); err != nil {
		t.Fatal(err)
	}
	start := func() *Engine { e := NewEngine(s, &testUI{}, &testPlatform{}); e.RestoreUbuntuMode(); return e }
	e := start()
	if e.Enabled() {
		t.Fatal("legacy binding enabled")
	}
	for _, v := range []struct {
		mode     int
		remember bool
		want     int
	}{{1, false, 1}, {2, false, 2}, {3, true, 3}, {3, false, 2}, {3, true, 3}, {0, false, 0}, {2, false, 2}} {
		if err = e.SelectUbuntuMode(v.mode, v.remember); err != nil || e.LocalMode() != v.mode {
			t.Fatal(v, err)
		}
		e.Close()
		e = start()
		if e.LocalMode() != v.want || e.UbuntuRemembered() != v.remember {
			t.Fatalf("restart %+v: mode %d", v, e.LocalMode())
		}
	}
	if e.SelectUbuntuMode(1, true) == nil {
		t.Fatal("unexpected remember")
	}
	if err = s.SaveCredentials(Credentials{DeviceID: "new", Token: "other"}); err != nil {
		t.Fatal(err)
	}
	if start().Enabled() {
		t.Fatal("permission survived rebind")
	}
	binding.UbuntuStartupMode = 9
	s.SaveCredentials(binding)
	if start().Enabled() {
		t.Fatal("corrupted setting enabled")
	}
	s.ClearCredentials()
	if start().Enabled() {
		t.Fatal("revoked binding enabled")
	}
}
