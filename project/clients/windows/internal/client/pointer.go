package client

import (
	"context"
	"errors"
	"image"
	"math"
	"math/rand/v2"
	"time"
)

type pointerParams struct {
	X   int `json:"x"`
	Y   int `json:"y"`
	ToX int `json:"toX"`
	ToY int `json:"toY"`
}

type pointerStep struct {
	X  int `json:"x"`
	Y  int `json:"y"`
	MS int `json:"ms"`
}

type pointerPlan struct {
	Approach []pointerStep `json:"approach"`
	Drag     []pointerStep `json:"drag,omitempty"`
}

// Angles are measured against the straight A-to-B direction, including at
// the start and end of a curve. Discrete pixel movements use the same bound.
const pointerMaxAngle = 10 * math.Pi / 180

var pointerMaxSlope = math.Tan(pointerMaxAngle)

func isPointerAction(action string) bool {
	return action == "desktop.move" || action == "desktop.click" || action == "desktop.drag"
}

func planPointer(action string, p pointerParams, start image.Point, bounds image.Rectangle) (pointerPlan, error) {
	target := image.Pt(p.X, p.Y)
	if bounds.Empty() || !target.In(bounds) || (action == "desktop.drag" && !image.Pt(p.ToX, p.ToY).In(bounds)) {
		return pointerPlan{}, errors.New("鼠标坐标不在屏幕范围内")
	}
	// On macOS the physical cursor can start on another display, although the
	// requested destination must still be on the main display. Include the
	// starting position instead of snapping it to the main-screen edge.
	approachBounds := bounds.Union(image.Rect(start.X, start.Y, start.X+1, start.Y+1))
	plan := pointerPlan{Approach: pointerPath(start, target, approachBounds, rand.Float64()*2-1)}
	if action == "desktop.drag" {
		plan.Drag = pointerPath(target, image.Pt(p.ToX, p.ToY), bounds, rand.Float64()*2-1)
	}
	return plan, nil
}

// A quadratic curve's largest tangent angle occurs at either endpoint. Keep
// the control point in the screen rectangle by reducing its normal offset;
// clipping the path afterward could otherwise turn it sharply along an edge.
func pointerControl(start, end image.Point, bounds image.Rectangle, bend float64) (float64, float64) {
	dx, dy := float64(end.X-start.X), float64(end.Y-start.Y)
	distance := math.Hypot(dx, dy)
	mx, my := float64(start.X)+dx/2, float64(start.Y)+dy/2
	if distance == 0 || bend == 0 {
		return mx, my
	}
	bend = max(-1, min(1, bend))
	sign := math.Copysign(1, bend)
	nx, ny := -dy/distance*sign, dx/distance*sign
	offset := math.Min(60, distance*pointerMaxSlope/2) * math.Abs(bend)
	limit := func(mid, direction, low, high float64) {
		if direction > 0 {
			offset = math.Min(offset, (high-mid)/direction)
		} else if direction < 0 {
			offset = math.Min(offset, (mid-low)/-direction)
		}
	}
	limit(mx, nx, float64(bounds.Min.X), float64(bounds.Max.X-1))
	limit(my, ny, float64(bounds.Min.Y), float64(bounds.Max.Y-1))
	offset = max(0, offset)
	return mx + nx*offset, my + ny*offset
}

func pointerDirectionAllowed(from, to, start, end image.Point) bool {
	if from == to {
		return true
	}
	vx, vy := float64(to.X-from.X), float64(to.Y-from.Y)
	dx, dy := float64(end.X-start.X), float64(end.Y-start.Y)
	dot := vx*dx + vy*dy
	cross := math.Abs(vx*dy - vy*dx)
	return dot > 0 && cross <= pointerMaxSlope*dot+1e-9
}

// Eased movement with an exact endpoint. Prefer a nearby admissible pixel
// when rounding leaves the angle cone, avoiding unnecessary stalls. For very
// short moves, hold until the next valid pixel. Checking the remaining vector
// also guarantees that the final step is safe.
func pointerPath(start, end image.Point, bounds image.Rectangle, bend float64) []pointerStep {
	dx, dy := float64(end.X-start.X), float64(end.Y-start.Y)
	distance := math.Hypot(dx, dy)
	if distance == 0 {
		return []pointerStep{{X: end.X, Y: end.Y}}
	}
	duration := int(math.Min(800, 160+14*math.Sqrt(distance)))
	count := (duration + 15) / 16
	cx, cy := pointerControl(start, end, bounds, bend)
	steps := make([]pointerStep, count)
	last := start
	for i := range steps {
		t := float64(i+1) / float64(count)
		u := t * t * (3 - 2*t)
		fx := (1-u)*(1-u)*float64(start.X) + 2*(1-u)*u*cx + u*u*float64(end.X)
		fy := (1-u)*(1-u)*float64(start.Y) + 2*(1-u)*u*cy + u*u*float64(end.Y)
		x, y := int(math.Round(fx)), int(math.Round(fy))
		candidate := image.Pt(max(bounds.Min.X, min(bounds.Max.X-1, x)), max(bounds.Min.Y, min(bounds.Max.Y-1, y)))
		if !pointerDirectionAllowed(last, candidate, start, end) || !pointerDirectionAllowed(candidate, end, start, end) {
			best, bestDistance := last, math.Inf(1)
			for ox := -2; ox <= 2; ox++ {
				for oy := -2; oy <= 2; oy++ {
					point := candidate.Add(image.Pt(ox, oy))
					if !point.In(bounds) || !pointerDirectionAllowed(last, point, start, end) || !pointerDirectionAllowed(point, end, start, end) {
						continue
					}
					distance := math.Pow(float64(point.X)-fx, 2) + math.Pow(float64(point.Y)-fy, 2)
					if distance < bestDistance {
						best, bestDistance = point, distance
					}
				}
			}
			candidate = best
		}
		if pointerDirectionAllowed(last, candidate, start, end) && pointerDirectionAllowed(candidate, end, start, end) {
			last = candidate
		}
		steps[i] = pointerStep{X: last.X, Y: last.Y, MS: int(math.Round(t * float64(duration)))}
	}
	steps[count-1].X, steps[count-1].Y = end.X, end.Y
	return steps
}

func pointerWait(ctx context.Context, duration time.Duration) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	timer := time.NewTimer(max(0, duration))
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return ctx.Err()
	}
}

func followPointer(ctx context.Context, steps []pointerStep, move func(int, int) error) error {
	started := time.Now()
	for _, step := range steps {
		if err := pointerWait(ctx, time.Duration(step.MS)*time.Millisecond-time.Since(started)); err != nil {
			return err
		}
		if err := move(step.X, step.Y); err != nil {
			return err
		}
	}
	return nil
}

// Always release an injected press, including cancellation and movement errors.
func performPointer(ctx context.Context, action string, plan pointerPlan, move func(int, int) error, button func(bool) error) (err error) {
	if err = followPointer(ctx, plan.Approach, move); err != nil || action == "desktop.move" {
		return err
	}
	if err = ctx.Err(); err != nil {
		return err
	}
	if err = button(true); err != nil {
		return err
	}
	defer func() { err = errors.Join(err, button(false)) }()
	if err = pointerWait(ctx, 70*time.Millisecond); err != nil {
		return err
	}
	if action == "desktop.drag" {
		err = followPointer(ctx, plan.Drag, move)
	}
	return err
}
