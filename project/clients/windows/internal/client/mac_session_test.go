package client

import "testing"

func TestMacConsoleSessionIsolation(t *testing.T) {
	for _, item := range []struct {
		raw  string
		uid  int
		want bool
	}{
		{`"IOConsoleUsers" = ({"kCGSSessionUserIDKey"=501,"kCGSSessionOnConsoleKey"=Yes})`, 501, true},
		{`"IOConsoleUsers" = ({"kCGSSessionUserIDKey"=501,"kCGSSessionOnConsoleKey"=Yes,"CGSSessionScreenIsLocked"=Yes})`, 501, false},
		{`"IOConsoleUsers" = ({"kCGSSessionUserIDKey"=501,"kCGSSessionOnConsoleKey"=No},{"kCGSSessionUserIDKey"=502,"kCGSSessionOnConsoleKey"=Yes})`, 501, false},
		{`"IOConsoleUsers" = ({"kCGSSessionUserIDKey"=501,"kCGSSessionOnConsoleKey"=Yes})`, 50, false},
		{`unrecognized output`, 501, false},
	} {
		if got := macConsoleUnlocked([]byte(item.raw), item.uid); got != item.want {
			t.Errorf("uid=%d: got %v want %v", item.uid, got, item.want)
		}
	}
}

func TestMacCredentialPathsRequireApproval(t *testing.T) {
	for _, path := range []string{"/Users/test/Library/Keychains/login.keychain-db", "/Users/test/Library/Application Support/Google/Chrome/Default/History", "/Users/test/Library/Containers/com.apple.mail/Data/mail"} {
		if !sensitivePath(path) {
			t.Errorf("credential path was not protected: %s", path)
		}
	}
	if sensitivePath("/Users/test/Documents/report.txt") {
		t.Fatal("ordinary document classified as credential")
	}
}
