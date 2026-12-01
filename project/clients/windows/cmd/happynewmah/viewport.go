package main

const documentWidth, documentHeight = 588, 612

// Reserve room for the first scrollbar so a short but wide screen only scrolls vertically.
func fitWindow(width, height, w, h, barW, barH int) (x, y, fw, fh int) {
	if width > w {
		height += barH
	}
	if height > h {
		width += barW
	}
	fw, fh = min(width, w), min(height, h)
	return (w - fw) / 2, (h - fh) / 2, fw, fh
}
func pageSize(w, h, barW, barH int) [2]int {
	horizontal, vertical := w < documentWidth, h < documentHeight
	if vertical && w-barW < documentWidth {
		horizontal = true
	}
	if horizontal && h-barH < documentHeight {
		vertical = true
	}
	if vertical {
		w -= barW
	}
	if horizontal {
		h -= barH
	}
	return [2]int{max(1, w), max(1, h)}
}
