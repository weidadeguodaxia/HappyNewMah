package client

import "testing"

func TestDecodeMacPermissionsDoesNotClaimUnknownStatesAreDenied(t *testing.T) {
	for _, raw := range []string{`{}`, `null`, `invalid`, `{"accessibility":"unexpected","automation":true}`} {
		got := decodeMacPermissions([]byte(raw))
		if !got.Checked || got.Checking || got.Accessibility != "unknown" || got.Automation != "unknown" || got.MouseControl != "unknown" || got.ScreenRecording != "unknown" {
			t.Fatalf("invalid or incomplete response must remain unknown: %+v", got)
		}
	}
	got := decodeMacPermissions([]byte(`{"accessibility":"allowed","mouseControl":"missing","automation":"unknown","screenRecording":"allowed"}`))
	if got.Accessibility != "allowed" || got.MouseControl != "missing" || got.Automation != "unknown" || got.ScreenRecording != "allowed" {
		t.Fatalf("independent authorization states lost: %+v", got)
	}
}
