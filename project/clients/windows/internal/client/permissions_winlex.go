package client

import (
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

var (
	winReserved = regexp.MustCompile(`(?i)^(CON|PRN|AUX|NUL|CON[Iıİ]N\$|CONOUT\$|CLOCK\$|(?:COM|LPT)[0-9¹²³])$`)
	winShort    = regexp.MustCompile(`~[0-9]`)
)

// Matches the manager's Windows wire grammar. Never cleans a path or probes
// a drive here: policy installation must also work for disconnected volumes.
func validWindowsPermissionRule(path string) bool {
	if len(path) < 3 || len(path) > 2048 || !utf8.ValidString(path) || !(path[0] >= 'A' && path[0] <= 'Z' || path[0] >= 'a' && path[0] <= 'z') || path[1:3] != `:\` || strings.IndexFunc(path, unicode.IsControl) >= 0 {
		return false
	}
	if len(path) == 3 {
		return true
	}
	for part := range strings.SplitSeq(path[3:], `\`) {
		base, _, _ := strings.Cut(part, ".")
		if part == "" || part != strings.TrimSpace(part) || strings.HasSuffix(part, ".") || strings.ContainsAny(part, `/<>:"|?*`) || winShort.MatchString(part) || winReserved.MatchString(strings.TrimRight(base, " ")) {
			return false
		}
	}
	return true
}
