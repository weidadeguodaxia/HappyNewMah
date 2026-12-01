package client

import (
	"bytes"
	"image/color"
	"image/png"
	"testing"
)

func TestScreenshotPNGPreservesRowsColorsAndOpaqueAlpha(t *testing.T) {
	// Two distinct rows detect upside-down images; undefined DIB alpha must
	// not make an otherwise valid screenshot invisible to image consumers.
	pixels := []byte{0, 0, 255, 0, 0, 255, 0, 17, 255, 0, 0, 128, 20, 40, 60, 255}
	original := bytes.Clone(pixels)
	raw, err := screenshotPNG(pixels, 2, 2)
	if err != nil {
		t.Fatal(err)
	}
	img, err := png.Decode(bytes.NewReader(raw))
	if err != nil || img.Bounds().Dx() != 2 || img.Bounds().Dy() != 2 {
		t.Fatal("invalid screenshot PNG", err)
	}
	want := []color.RGBA{{255, 0, 0, 255}, {0, 255, 0, 255}, {0, 0, 255, 255}, {60, 40, 20, 255}}
	for i, expected := range want {
		if got := color.RGBAModel.Convert(img.At(i%2, i/2)); got != expected {
			t.Fatalf("pixel %d: got %v, want %v", i, got, expected)
		}
	}
	if !bytes.Equal(pixels, original) {
		t.Fatal("encoder modified the native pixel buffer")
	}
}

func TestScreenshotRejectsInvalidBufferAndDimensions(t *testing.T) {
	for _, size := range [][2]int{{0, 1}, {1, 0}, {-1, 1}, {16385, 1}, {16384, 16384}, {int(^uint(0) >> 1), 2}} {
		if _, err := screenshotSize(size[0], size[1]); err == nil {
			t.Fatal("unsafe screen dimensions accepted", size)
		}
	}
	for _, pixels := range [][]byte{nil, {1, 2, 3}, {1, 2, 3, 4, 5}} {
		if _, err := screenshotPNG(pixels, 1, 1); err == nil {
			t.Fatal("invalid buffer accepted", len(pixels))
		}
	}
	if size, err := screenshotSize(1920, 1080); err != nil || size != 1920*1080*4 {
		t.Fatal("normal desktop rejected", size, err)
	}
}
