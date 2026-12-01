package client

import (
	"bytes"
	"errors"
	"image"
	"image/png"
)

func screenshotSize(width, height int) (int, error) {
	if width <= 0 || height <= 0 || width > 16384 || height > 16384 || int64(width)*int64(height) > 64*1024*1024 {
		return 0, errors.New("屏幕尺寸超出支持范围")
	}
	return width * height * 4, nil
}

// A top-down 32-bit BI_RGB DIB stores B,G,R and an undefined alpha byte.
// Copy to owned memory and force opaque alpha before encoding a standard PNG.
func screenshotPNG(pixels []byte, width, height int) ([]byte, error) {
	size, err := screenshotSize(width, height)
	if err != nil {
		return nil, err
	}
	if len(pixels) != size {
		return nil, errors.New("截图像素长度无效")
	}
	img := image.NewRGBA(image.Rect(0, 0, width, height))
	for i := 0; i < size; i += 4 {
		img.Pix[i], img.Pix[i+1], img.Pix[i+2], img.Pix[i+3] = pixels[i+2], pixels[i+1], pixels[i], 255
	}
	var result bytes.Buffer
	if err := png.Encode(&result, img); err != nil {
		return nil, err
	}
	return result.Bytes(), nil
}
