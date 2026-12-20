package webcheck

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"image"
	"image/jpeg"
	"image/png"
)

func (host *engine) capture(p *page) (int, error) {
	if len(p.images) >= 16 {
		return 0, errors.New("网页截图数量超出限制")
	}
	var screenshot struct{ Data string }
	err := host.cdp.call(host.ctx, p.session, "Page.captureScreenshot",
		fields{"format": "png", "fromSurface": true, "captureBeyondViewport": false}, &screenshot)
	if err != nil {
		return 0, err
	}
	data, err := base64.StdEncoding.DecodeString(screenshot.Data)
	if err != nil {
		return 0, err
	}
	frame, err := png.Decode(bytes.NewReader(data))
	if err != nil {
		return 0, err
	}
	p.images = append(p.images, frame)
	return len(p.images) - 1, nil
}

type rectangle struct{ X, Y, Width, Height float64 }

func screenshotProbe(p *page, request probeRequest) (any, error) {
	var args struct {
		Image int
		Rect  *rectangle
		Limit int
	}
	if err := json.Unmarshal(request.Params, &args); err != nil {
		return nil, err
	}
	if args.Image < 0 || args.Image >= len(p.images) {
		return nil, errors.New("找不到网页验收截图")
	}
	frame := p.images[args.Image]
	if request.Action == "jpeg" {
		return encodeJPEG(frame, args.Limit)
	}
	return sample(frame, args.Rect), nil
}

func sample(frame image.Image, rect *rectangle) fields {
	const width, height = 240, 160
	samples := make([]uint32, 0, width*height)
	colors := make(map[uint32]struct{})
	bounds := frame.Bounds()
	for y := range height {
		for x := range width {
			px := float64(x*bounds.Dx()) / width
			py := float64(y*bounds.Dy()) / height
			if rect != nil && (px < rect.X+3 || py < rect.Y+3 ||
				px >= rect.X+rect.Width-3 || py >= rect.Y+rect.Height-3) {
				continue
			}
			red, green, blue, alpha := frame.At(bounds.Min.X+int(px), bounds.Min.Y+int(py)).RGBA()
			color := red>>8 | (green>>8)<<8 | (blue>>8)<<16 | (alpha>>8)<<24
			samples = append(samples, color)
			colors[color] = struct{}{}
		}
	}
	return fields{"samples": samples, "colors": len(colors)}
}

func encodeJPEG(frame image.Image, limit int) (string, error) {
	for _, attempt := range [...]struct{ width, quality int }{{1000, 90}, {1000, 78}, {800, 75}, {640, 60}} {
		target := frame
		bounds := frame.Bounds()
		if bounds.Dx() > attempt.width {
			height := attempt.width * bounds.Dy() / bounds.Dx()
			resized := image.NewRGBA(image.Rect(0, 0, attempt.width, height))
			for y := range height {
				for x := range attempt.width {
					resized.Set(x, y, frame.At(bounds.Min.X+x*bounds.Dx()/attempt.width, bounds.Min.Y+y*bounds.Dy()/height))
				}
			}
			target = resized
		}
		var data bytes.Buffer
		if err := jpeg.Encode(&data, target, &jpeg.Options{Quality: attempt.quality}); err != nil {
			return "", err
		}
		if data.Len() <= limit {
			return base64.StdEncoding.EncodeToString(data.Bytes()), nil
		}
	}
	return "", errors.New("网页截图超出大小限制")
}
