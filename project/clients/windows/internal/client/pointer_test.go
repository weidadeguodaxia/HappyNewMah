package client

import (
	"context"
	"encoding/json"
	"errors"
	"image"
	"math"
	"math/rand/v2"
	"testing"
	"time"
)

func TestPointerPathCurveTimingAndExactLanding(t *testing.T) {
	bounds := image.Rect(-1920, -1080, 1920, 1080)
	start, end := image.Pt(-800, 200), image.Pt(1000, 200)
	steps := pointerPath(start, end, bounds, 0.8)
	last := steps[len(steps)-1]
	if last.X != end.X || last.Y != end.Y || last.MS > 800 || last.MS < 160 || len(steps) < 10 {
		t.Fatal("bad endpoint or timing", last, len(steps))
	}
	curved, lastMS := false, 0
	for _, step := range steps {
		if !image.Pt(step.X, step.Y).In(bounds) || step.MS <= lastMS {
			t.Fatal("out of bounds or non-increasing timing", step)
		}
		curved = curved || step.Y != start.Y
		lastMS = step.MS
	}
	if !curved {
		t.Fatal("path is a straight line")
	}
	firstDistance := steps[0].X - start.X
	middleDistance := steps[len(steps)/2].X - steps[len(steps)/2-1].X
	lastDistance := end.X - steps[len(steps)-2].X
	if firstDistance >= middleDistance || lastDistance >= middleDistance {
		t.Fatal("path does not accelerate and decelerate")
	}
	for _, pair := range [][2]image.Point{{image.Pt(-1920, -1080), image.Pt(1919, 1079)}, {image.Pt(0, 0), image.Pt(1, 0)}, {image.Pt(10, 10), image.Pt(10, 10)}} {
		for _, bend := range []float64{-1, 1} {
			path := pointerPath(pair[0], pair[1], bounds, bend)
			for _, step := range path {
				if !image.Pt(step.X, step.Y).In(bounds) {
					t.Fatal("edge path left screen", step)
				}
			}
			if got := path[len(path)-1]; image.Pt(got.X, got.Y) != pair[1] {
				t.Fatal("missed edge endpoint", got)
			}
		}
	}
}

func TestPointerCurvesAndPixelStepsStayWithinTenDegrees(t *testing.T) {
	bounds := image.Rect(-1920, -1080, 1920, 1080)
	cases := [][2]image.Point{
		{image.Pt(-1800, 0), image.Pt(1800, 0)},
		{image.Pt(0, -1000), image.Pt(0, 1000)},
		{image.Pt(-1919, -1079), image.Pt(1919, 1079)},
		{image.Pt(-1920, -1080), image.Pt(1919, -1080)},
		{image.Pt(1919, 1079), image.Pt(-1920, 1079)},
		{image.Pt(0, 0), image.Pt(1, 2)},
		{image.Pt(0, 0), image.Pt(0, 0)},
	}
	random := rand.New(rand.NewPCG(2026, 1110))
	for i := 0; i < 1000; i++ {
		point := func() image.Point {
			return image.Pt(random.IntN(bounds.Dx())+bounds.Min.X, random.IntN(bounds.Dy())+bounds.Min.Y)
		}
		cases = append(cases, [2]image.Point{point(), point()})
	}
	angle := func(vx, vy, dx, dy float64) float64 {
		return math.Atan2(math.Abs(vx*dy-vy*dx), vx*dx+vy*dy) * 180 / math.Pi
	}
	for _, pair := range cases {
		start, end := pair[0], pair[1]
		for _, bend := range []float64{-1, -0.5, 0, 0.5, 1} {
			steps := pointerPath(start, end, bounds, bend)
			previous, previousMS := start, -1
			for _, step := range steps {
				point := image.Pt(step.X, step.Y)
				if !point.In(bounds) || step.MS <= previousMS {
					t.Fatalf("out of bounds or unordered: %v -> %v, bend %v, step %+v", start, end, bend, step)
				}
				if point != previous {
					got := angle(float64(point.X-previous.X), float64(point.Y-previous.Y), float64(end.X-start.X), float64(end.Y-start.Y))
					if got > 10+1e-8 {
						t.Fatalf("pixel step %.4f°: %v -> %v, bend %v, step %v -> %v", got, start, end, bend, previous, point)
					}
				}
				previous, previousMS = point, step.MS
			}
			if previous != end {
				t.Fatalf("missed endpoint %v -> %v: got %v", start, end, previous)
			}
			if start == end {
				continue
			}
			cx, cy := pointerControl(start, end, bounds, bend)
			for _, u := range []float64{0, 0.25, 0.5, 0.75, 1} {
				vx := (1-u)*(cx-float64(start.X)) + u*(float64(end.X)-cx)
				vy := (1-u)*(cy-float64(start.Y)) + u*(float64(end.Y)-cy)
				if got := angle(vx, vy, float64(end.X-start.X), float64(end.Y-start.Y)); got > 10+1e-8 {
					t.Fatalf("curve tangent %.4f°: %v -> %v, bend %v", got, start, end, bend)
				}
			}
		}
	}
}

func TestPointerApproachDoesNotSnapWhenStartingOutsideMainScreen(t *testing.T) {
	bounds := image.Rect(0, 0, 1000, 700)
	start, end := image.Pt(-800, 300), image.Pt(500, 400)
	plan, err := planPointer("desktop.move", pointerParams{X: end.X, Y: end.Y}, start, bounds)
	if err != nil {
		t.Fatal(err)
	}
	last := start
	for _, step := range plan.Approach {
		point := image.Pt(step.X, step.Y)
		if !pointerDirectionAllowed(last, point, start, end) {
			t.Fatalf("approach left angle bound: %v -> %v", last, point)
		}
		last = point
	}
	if last != end {
		t.Fatal("missed main-screen destination", last)
	}
}

func TestPointerRoundingDoesNotStallAndLeapOnShallowCurve(t *testing.T) {
	start, end := image.Pt(1100, 594), image.Pt(1754, 657)
	for _, bend := range []float64{-1, 1} {
		previous := start
		for _, step := range pointerPath(start, end, image.Rect(0, 0, 1920, 1080), bend) {
			point := image.Pt(step.X, step.Y)
			// This path used to wait for several rounded samples, then leap
			// 75 pixels. Its eased peak speed is about 30 pixels per frame.
			if distance := math.Hypot(float64(point.X-previous.X), float64(point.Y-previous.Y)); distance > 45 {
				t.Fatalf("rounding caused a %.2f-pixel leap: %v -> %v", distance, previous, point)
			}
			previous = point
		}
	}
}

func TestPointerPlanValidatesEntireDragBeforeMoving(t *testing.T) {
	bounds := image.Rect(0, 0, 100, 100)
	for _, p := range []pointerParams{{X: -1}, {X: 50, Y: 50, ToX: 100}, {X: 50, Y: 50, ToY: -1}} {
		if _, err := planPointer("desktop.drag", p, image.Pt(0, 0), bounds); err == nil {
			t.Fatal("invalid drag accepted", p)
		}
	}
	plan, err := planPointer("desktop.drag", pointerParams{X: 20, Y: 30, ToX: 80, ToY: 90}, image.Pt(1, 1), bounds)
	if err != nil || len(plan.Approach) < 2 || len(plan.Drag) < 2 {
		t.Fatal("missing approach or drag", err)
	}
}

func TestPointerPressOrderAndReleaseOnInterruption(t *testing.T) {
	for _, mode := range []string{"success", "cancel", "move-error", "release-error"} {
		t.Run(mode, func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			plan := pointerPlan{Approach: []pointerStep{{X: 10}}, Drag: []pointerStep{{X: 20}, {X: 30}}}
			pressed, down, up, x := false, 0, 0, 0
			sentinel := errors.New("injected input failure")
			err := performPointer(ctx, "desktop.drag", plan, func(px, _ int) error {
				if (px == 10 && pressed) || (px != 10 && !pressed) {
					t.Fatal("wrong press state", px, pressed)
				}
				x = px
				if px == 20 && mode == "move-error" {
					return sentinel
				}
				return nil
			}, func(value bool) error {
				pressed = value
				if value {
					down++
					if mode == "cancel" {
						cancel()
					}
				} else {
					up++
					if mode == "release-error" {
						return sentinel
					}
				}
				return nil
			})
			if down != 1 || up != 1 || pressed {
				t.Fatal("mouse not released", down, up, pressed)
			}
			if mode == "cancel" && (!errors.Is(err, context.Canceled) || x != 10) {
				t.Fatal("cancelled drag kept moving", x, err)
			}
			if (mode == "move-error" || mode == "release-error") && !errors.Is(err, sentinel) {
				t.Fatal("lost input failure", err)
			}
			if mode == "success" && (err != nil || x != 30) {
				t.Fatal("drag missed endpoint", x, err)
			}
		})
	}
}

func TestPointerMoveDoesNotClickAndCancelDoesNotJump(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	moves, presses := 0, 0
	move := func(int, int) error { moves++; return nil }
	button := func(bool) error { presses++; return nil }
	plan := pointerPlan{Approach: []pointerStep{{X: 10, MS: 500}}}
	started := time.Now()
	if err := performPointer(ctx, "desktop.click", plan, move, button); !errors.Is(err, context.Canceled) || moves != 0 || presses != 0 || time.Since(started) > 100*time.Millisecond {
		t.Fatal("cancelled action moved or clicked", moves, presses, err)
	}
	plan.Approach[0].MS = 0
	if err := performPointer(context.Background(), "desktop.move", plan, move, button); err != nil || moves != 1 || presses != 0 {
		t.Fatal("move clicked", moves, presses, err)
	}
}

func TestPointerContractsAndApprovalModes(t *testing.T) {
	for _, action := range []string{"desktop.session.start", "desktop.session.end"} {
		command := command(action, map[string]any{})
		if err := Validate(command); err != nil || Sensitive(command) {
			t.Fatalf("pointer session lifecycle should be a safe, parameterless desktop indicator action: %s, %v", action, err)
		}
	}
	for _, action := range []string{"desktop.move", "desktop.drag"} {
		params := map[string]any{"x": 10, "y": 20}
		if action == "desktop.drag" {
			params["toX"], params["toY"] = 30, 40
		}
		if err := Validate(command(action, params)); err != nil {
			t.Fatal(err)
		}
		for _, full := range []bool{false, true} {
			store, _ := NewStore(t.TempDir())
			platform, ui := &testPlatform{}, &testUI{}
			e := NewEngine(store, ui, platform)
			e.SetEnabled(true)
			e.SetFullControl(full)
			e.dispatch(context.Background(), command(action, params))
			event := waitTerminal(t, store)
			allowed := full && action == "desktop.move"
			if (event.State == "succeeded") != allowed || (ui.requested.Load() == 0) != allowed || (platform.runs.Load() == 1) != allowed {
				t.Fatal(action, full, event, ui.requested.Load(), platform.runs.Load())
			}
		}
	}
	for _, raw := range []string{`{"x":null,"y":1}`, `{"x":1,"y":2,"toX":null,"toY":4}`, `{"x":1,"y":2,"toY":4}`, `{"x":1,"y":2,"toX":3.5,"toY":4}`, `{"x":1,"y":2,"toX":3,"toY":65537}`} {
		if err := Validate(Command{Action: "desktop.drag", Params: json.RawMessage(raw)}); err == nil {
			t.Fatal("invalid coordinates accepted", raw)
		}
	}
}

func TestPointerSessionActionsDoNotRequireSensitiveApproval(t *testing.T) {
	platform, ui := &testPlatform{}, &testUI{}
	for _, action := range []string{"desktop.session.start", "desktop.session.end"} {
		store, _ := NewStore(t.TempDir())
		e := NewEngine(store, ui, platform)
		e.SetEnabled(true)
		e.dispatch(context.Background(), command(action, map[string]any{}))
		if event := waitTerminal(t, store); event.State != "succeeded" {
			t.Fatalf("%s did not complete: %+v", action, event)
		}
	}
	if ui.requested.Load() != 0 || platform.runs.Load() != 2 {
		t.Fatalf("indicator lifecycle unexpectedly required authorization or skipped execution: confirmations=%d, executions=%d", ui.requested.Load(), platform.runs.Load())
	}
}
