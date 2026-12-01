package client

import (
	"regexp"
	"strconv"
	"strings"
)

var consoleDictionary = regexp.MustCompile(`\{[^{}]*\}`)

// ioreg prints each IOConsoleUsers dictionary on one line. Match the UID and
// active-console flag within the SAME dictionary, never across login sessions.
func macConsoleUnlocked(raw []byte, uid int) bool {
	text := strings.NewReplacer(" ", "", "\t", "").Replace(string(raw))
	if strings.Contains(text, `"CGSSessionScreenIsLocked"=Yes`) {
		return false
	}
	userID := regexp.MustCompile(`"kCGSSessionUserIDKey"=` + strconv.Itoa(uid) + `(?:[,}]|$)`)
	for _, line := range strings.Split(text, "\n") {
		if !strings.Contains(line, `"IOConsoleUsers"`) {
			continue
		}
		for _, session := range consoleDictionary.FindAllString(line, -1) {
			if userID.MatchString(session) && strings.Contains(session, `"kCGSSessionOnConsoleKey"=Yes`) {
				return true
			}
		}
	}
	return false
}
