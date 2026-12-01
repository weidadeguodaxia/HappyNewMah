package main

import "testing"

func TestWorkAreaAndScrollReach(t *testing.T) {
	const borderW, borderH, bar = 16, 39, 17
	for _, tc := range []struct {
		w, h                 int
		horizontal, vertical bool
	}{
		{1366, 728, false, false}, {1024, 560, false, true}, {800, 440, false, true}, {480, 320, true, true}, {540, 900, true, false},
	} {
		x, y, w, h := fitWindow(documentWidth+borderW, documentHeight+borderH, tc.w, tc.h, bar, bar)
		if x < 0 || y < 0 || x+w > tc.w || y+h > tc.h {
			t.Fatalf("window outside work area: %+v", tc)
		}
		page := pageSize(w-borderW, h-borderH, bar, bar)
		if (page[0] < documentWidth) != tc.horizontal || (page[1] < documentHeight) != tc.vertical {
			t.Fatalf("unexpected scroll axes: %+v %v", tc, page)
		}
		// At the bottom-right scroll limit the approval buttons must be fully on screen.
		dx, dy := max(0, documentWidth-page[0]), max(0, documentHeight-page[1])
		if 238-dx < 0 || 560-dx > page[0] || 570-dy < 0 || 600-dy > page[1] {
			t.Fatalf("approval buttons clipped: %+v", tc)
		}
	}
}
