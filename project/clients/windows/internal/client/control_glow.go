package client

import (
	"context"
	"math"
	"sync"
	"time"
)

// Optional native decoration. It never grants permission or changes task results.
type controlActivityPlatform interface {
	BeginControlActivity(context.Context) func()
	StopControlActivity()
}

func showsControlActivity(action string) bool {
	switch action {
	case "desktop.session.start", "desktop.session.end", "desktop.screenshot",
		"desktop.move", "desktop.drag", "desktop.click", "desktop.type", "desktop.key",
		"browser.open", "browser.snapshot", "browser.click", "browser.type",
		"shell.exec", "fs.write", "files.download":
		return true
	}
	return false
}

func (e *Engine) stopControlActivity() {
	if p, ok := e.Platform.(controlActivityPlatform); ok {
		p.StopControlActivity()
	}
}

// One renderer owns all windows. Leases allow a persistent desktop session and
// its individual commands to overlap without restarting the animation.
type controlGlow struct {
	mu      sync.Mutex
	leases  map[uint64]context.Context
	next    uint64
	started time.Time
	until   time.Time
	running bool
}

func (g *controlGlow) begin(ctx context.Context, now time.Time, run func()) func() {
	g.mu.Lock()
	if ctx.Err() != nil {
		g.mu.Unlock()
		return func() {}
	}
	if g.leases == nil {
		g.leases = make(map[uint64]context.Context)
	}
	g.next++
	id := g.next
	g.leases[id] = ctx
	if !g.running {
		g.started, g.running = now, true
		go run()
	}
	g.mu.Unlock()
	return func() { g.end(id, time.Now()) }
}

func (g *controlGlow) end(id uint64, now time.Time) {
	g.mu.Lock()
	defer g.mu.Unlock()
	ctx, exists := g.leases[id]
	if !exists {
		return // A reset or cancellation must not be undone by a late completion.
	}
	delete(g.leases, id)
	if ctx.Err() == nil {
		g.until = now.Add(900 * time.Millisecond)
		if minimum := g.started.Add(1200 * time.Millisecond); minimum.After(g.until) {
			g.until = minimum
		}
	} else {
		g.until = time.Time{}
	}
}

func (g *controlGlow) reset() {
	g.mu.Lock()
	defer g.mu.Unlock()
	clear(g.leases)
	g.until = time.Time{}
}

// frame atomically hands ownership back when idle, so a concurrent begin can
// start the next renderer without losing a command. Cleanup is on its old thread.
func (g *controlGlow) frame(now time.Time) (float64, bool) {
	g.mu.Lock()
	defer g.mu.Unlock()
	for id, ctx := range g.leases {
		if ctx.Err() != nil {
			delete(g.leases, id)
			g.until = time.Time{}
		}
	}
	if len(g.leases) == 0 && !now.Before(g.until) {
		g.running = false
		return 0, false
	}
	opacity := math.Min(1, math.Max(0, now.Sub(g.started).Seconds()/0.2))
	if len(g.leases) == 0 {
		opacity *= math.Min(1, g.until.Sub(now).Seconds()/0.35)
	}
	return opacity, true
}

// Smooth cyclic blue / violet / pink / peach / cyan light, not hard rainbow bands.
func glowColor(position, seconds float64) [3]byte {
	palette := [...][3]float64{{57, 136, 255}, {130, 85, 255}, {242, 94, 183}, {255, 172, 118}, {72, 221, 240}, {57, 136, 255}}
	p := position - seconds/12
	p = (p - math.Floor(p)) * 5
	i := int(p)
	f := p - float64(i)
	f = f * f * (3 - 2*f)
	var color [3]byte
	for c := range color {
		color[c] = byte(palette[i][c]*(1-f) + palette[i+1][c]*f)
	}
	return color
}

func glowAlpha(depth, thickness int, seconds float64) byte {
	d := float64(depth) / float64(thickness)
	// A narrow luminous rim with a much softer falloff into the desktop.
	a := (0.68*math.Exp(-d*d*180) + 0.24*math.Exp(-d*d*9)) * (1 - d)
	a *= 0.91 + 0.09*math.Sin(seconds*math.Pi/2)
	return byte(math.Min(1, a) * 255)
}

func paintGlowPixels(pixels []byte, width, height, left, top, screenW, screenH, thickness int, seconds float64) {
	// Color varies along the long axis; alpha falls away from the nearest edge.
	// Precompute both tables so the pixel loop does no trig or allocation.
	var alphas [128]byte
	for d := 0; d < thickness; d++ {
		alphas[d] = glowAlpha(d, thickness, seconds)
	}
	horizontal := top == 0 || top+height == screenH
	length := height
	if horizontal {
		length = width
	}
	perimeter := float64(2 * (screenW + screenH))
	for along := 0; along < length; along++ {
		var position int
		if horizontal {
			position = along
			if top > 0 {
				position = screenW + screenH + screenW - 1 - along
			}
		} else if left == 0 {
			position = 2*screenW + screenH + screenH - 1 - (top + along)
		} else {
			position = screenW + top + along
		}
		color := glowColor(float64(position)/perimeter, seconds)
		for across := 0; across < thickness; across++ {
			x, y := across, along
			if horizontal {
				x, y = along, across
			}
			sx, sy := left+x, top+y
			depth := min(sx, sy, screenW-1-sx, screenH-1-sy)
			a := alphas[depth]
			i := (y*width + x) * 4
			// UpdateLayeredWindow requires premultiplied BGRA, not straight RGBA.
			pixels[i], pixels[i+1], pixels[i+2], pixels[i+3] =
				byte(uint16(color[2])*uint16(a)/255), byte(uint16(color[1])*uint16(a)/255), byte(uint16(color[0])*uint16(a)/255), a
		}
	}
}
