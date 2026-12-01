package client

import (
	"context"
	"image"
	"image/color"
	"image/png"
	"os"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestControlGlowShortTaskFadesAndSessionPersists(t *testing.T) {
	now := time.Now()
	g := &controlGlow{}
	g.begin(context.Background(), now, func() {})
	g.end(1, now.Add(10*time.Millisecond))
	if alpha, alive := g.frame(now.Add(100 * time.Millisecond)); !alive || alpha <= 0 || alpha >= 1 {
		t.Fatal("short command did not fade in", alpha, alive)
	}
	if alpha, alive := g.frame(now.Add(time.Second)); !alive || alpha <= 0 || alpha >= 1 {
		t.Fatal("short command did not fade out", alpha, alive)
	}
	if _, alive := g.frame(now.Add(2 * time.Second)); alive {
		t.Fatal("short command leaked its light")
	}
	// A session holds the light even while a nested command completes.
	g.begin(context.Background(), now, func() {})
	g.begin(context.Background(), now, func() {})
	g.end(3, now)
	if alpha, alive := g.frame(now.Add(time.Hour)); !alive || alpha != 1 {
		t.Fatal("session light ended between commands", alpha, alive)
	}
	g.end(2, now.Add(time.Hour))
	if _, alive := g.frame(now.Add(time.Hour + 2*time.Second)); alive {
		t.Fatal("session light did not end")
	}
}

func TestControlGlowCancellationAndResetCannotBeRevivedByLateCompletion(t *testing.T) {
	for _, reset := range []bool{false, true} {
		g := &controlGlow{}
		ctx, cancel := context.WithCancel(context.Background())
		now := time.Now()
		finish := g.begin(ctx, now, func() {})
		if reset {
			g.reset()
		} else {
			cancel()
		}
		if _, alive := g.frame(now.Add(time.Second)); alive {
			t.Fatal("cancelled light stayed alive")
		}
		// A new task's light must survive completion of the previous task.
		g.begin(context.Background(), now.Add(time.Second), func() {})
		finish()
		if alpha, alive := g.frame(now.Add(2 * time.Second)); !alive || alpha != 1 {
			t.Fatal("stale completion affected a new task")
		}
		g.reset()
		finish()
		if _, alive := g.frame(now.Add(3 * time.Second)); alive {
			t.Fatal("late completion revived a stopped light")
		}
		cancel()
	}
}

func TestControlGlowConcurrentStopAndCompletion(t *testing.T) {
	g := &controlGlow{}
	var group sync.WaitGroup
	for i := 0; i < 20; i++ {
		group.Add(1)
		go func() {
			defer group.Done()
			for j := 0; j < 30; j++ {
				finish := g.begin(context.Background(), time.Now(), func() {})
				g.frame(time.Now())
				g.reset()
				finish()
			}
		}()
	}
	group.Wait()
	g.reset()
	if _, alive := g.frame(time.Now()); alive {
		t.Fatal("concurrent shutdown leaked a renderer")
	}
}

type glowTestPlatform struct {
	testPlatform
	begins, ends, stops atomic.Int32
}

func (p *glowTestPlatform) BeginControlActivity(context.Context) func() {
	p.begins.Add(1)
	return func() { p.ends.Add(1) }
}
func (p *glowTestPlatform) StopControlActivity() { p.stops.Add(1) }

func TestControlGlowOnlyStartsAfterAuthorizationAndIsNotReplayed(t *testing.T) {
	for _, approved := range []bool{false, true} {
		store, _ := NewStore(t.TempDir())
		ui := &testUI{}
		ui.approved.Store(approved)
		p := &glowTestPlatform{}
		e := NewEngine(store, ui, p)
		e.SetEnabled(true)
		c := command("shell.exec", map[string]any{"command": "whoami"})
		e.dispatch(context.Background(), c)
		event := waitTerminal(t, store)
		want := int32(0)
		if approved {
			want = 1
			if event.State != "succeeded" {
				t.Fatal(event)
			}
		} else if event.State != "denied" {
			t.Fatal(event)
		}
		e.dispatch(context.Background(), c)
		if p.begins.Load() != want || p.ends.Load() != want {
			t.Fatalf("authorization/replay changed decoration: begin=%d end=%d", p.begins.Load(), p.ends.Load())
		}
		e.SetEnabled(false)
		if p.stops.Load() != 1 {
			t.Fatal("local switch did not clear decoration")
		}
	}
}

func TestControlGlowEndsOnExecutionCancellationAndIgnoresQueries(t *testing.T) {
	p := &glowTestPlatform{testPlatform: testPlatform{block: true}}
	e := &Engine{Platform: p}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		e.execute(ctx, command("shell.exec", map[string]any{"command": "whoami"}))
	}()
	deadline := time.Now().Add(time.Second)
	for p.begins.Load() == 0 && time.Now().Before(deadline) {
		time.Sleep(time.Millisecond)
	}
	cancel()
	<-done
	if p.begins.Load() != 1 || p.ends.Load() != 1 {
		t.Fatal("cancelled execution leaked decoration")
	}
	e.execute(ctx, command("desktop.move", map[string]any{"x": 0, "y": 0}))
	e.execute(context.Background(), command("system.info", map[string]any{}))
	if p.begins.Load() != 1 {
		t.Fatal("cancelled command or passive query lit the screen")
	}
}

func TestGlowPaletteContinuityAndFalloff(t *testing.T) {
	for i := 0; i < 60; i++ {
		seconds := float64(i) / 5
		if glowColor(0, seconds) != glowColor(1, seconds) {
			t.Fatal("visible seam in perimeter color")
		}
		previous := byte(255)
		for d := 0; d < 28; d++ {
			a := glowAlpha(d, 28, seconds)
			if a > previous {
				t.Fatal("light must fade into the desktop")
			}
			previous = a
		}
		if previous != 0 {
			t.Fatal("inner edge must be transparent")
		}
	}
}

func TestGlowPixelsArePremultipliedAndConfinedToEdges(t *testing.T) {
	for _, size := range [][3]int{{960, 540, 28}, {3840, 2160, 56}, {1080, 1920, 42}, {140, 60, 28}, {60, 140, 28}} {
		w, h, n := size[0], size[1], size[2]
		var preview *image.RGBA
		if os.Getenv("HNM_GLOW_PREVIEW") != "" && w == 960 {
			preview = image.NewRGBA(image.Rect(0, 0, w, h))
			for y := 0; y < h; y++ {
				for x := 0; x < w; x++ {
					preview.SetRGBA(x, y, color.RGBA{28, 32, 42, 255})
				}
			}
		}
		for _, rect := range [][4]int{{0, 0, w, n}, {0, h - n, w, n}, {0, n, n, h - 2*n}, {w - n, n, n, h - 2*n}} {
			left, top, width, height := rect[0], rect[1], rect[2], rect[3]
			pixels := make([]byte, width*height*4)
			paintGlowPixels(pixels, width, height, left, top, w, h, n, 2.4)
			for y := 0; y < height; y++ {
				for x := 0; x < width; x++ {
					i := (y*width + x) * 4
					a := pixels[i+3]
					if pixels[i] > a || pixels[i+1] > a || pixels[i+2] > a {
						t.Fatal("layered window pixels are not premultiplied")
					}
					depth := min(left+x, top+y, w-1-left-x, h-1-top-y)
					if depth == 0 && a < 180 || depth == n-1 && a != 0 {
						t.Fatal("edge should be luminous and inner boundary transparent", depth, a)
					}
					if preview != nil {
						background := preview.RGBAAt(left+x, top+y)
						blend := func(c, b byte) byte { return byte(int(c) + int(b)*(255-int(a))/255) }
						preview.SetRGBA(left+x, top+y, color.RGBA{blend(pixels[i+2], background.R), blend(pixels[i+1], background.G), blend(pixels[i], background.B), 255})
					}
				}
			}
		}
		if preview != nil {
			file, err := os.Create(os.Getenv("HNM_GLOW_PREVIEW"))
			if err != nil {
				t.Fatal(err)
			}
			err = png.Encode(file, preview)
			file.Close()
			if err != nil {
				t.Fatal(err)
			}
		}
	}
}
