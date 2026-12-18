package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"image"
	_ "image/jpeg"
	_ "image/png"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"
)

const frontmost = "frontmost"

// The native bridge is linked only in desktop-enabled macOS builds.
var nativeStep func(context.Context, string, string, []byte) ([]byte, error)
var desktopPermissions func() object
var requestPermissions func()

// A local, one-shot request for the installed LaunchAgent. Reconnects,
// normal restarts and remote commands never initiate permission dialogs.
func consumePermissionRequest(settings, id string) bool {
	path := settings + ".permissions"
	data, err := os.ReadFile(path)
	if err != nil {
		return false
	}
	return os.Remove(path) == nil && string(data) == id
}

func (c config) hasManagedDesktop() bool {
	return platform == "mac" && c.Mode == "full" && c.desktop == nil && nativeStep != nil && c.DesktopAllowed
}

func (c config) registrationCapabilities() []object {
	caps := capabilities(c.Mode)
	if c.desktop != nil {
		return append(caps, desktopCapability(c.desktop.target, false))
	}
	if c.hasManagedDesktop() {
		return append(caps, desktopCapability(frontmost, c.DisplayAllowed))
	}
	return caps
}

type desktopSession struct {
	target, frame, scope string
	width, height        int
	ctx                  context.Context
	cancel               context.CancelFunc
	expires              time.Time
}

func desktopCapability(target string, display bool) object {
	types := []string{"observe", "click", "type", "keypress", "batch"}
	props := object{"x": object{"type": "integer"}, "y": object{"type": "integer"},
		"text": object{"type": "string", "maxLength": 256}, "key": object{"type": "string", "enum": []string{"enter", "tab", "backspace", "escape"}}}
	if target == "demo" {
		types = types[:2]
	} else {
		item := object{"action": object{"type": "string", "enum": types[1:4]}}
		for k, v := range props {
			item[k] = v
		}
		props["actions"] = object{"type": "array", "minItems": 2, "maxItems": 6, "items": object{"type": "object", "required": []string{"action"}, "additionalProperties": false, "properties": item}}
	}
	props["frame_id"] = object{"type": "string"}
	props["action"] = object{"type": "string", "enum": types}
	description := "Mac window (" + target + "). Start with empty params to observe. Each action automatically sends the next image to vision. Use computer for input in pixels from top left. Batch only on stable layouts when advertised. Stop on error; never replay uncertain input."
	if display {
		props["scope"] = object{"type": "string", "enum": []string{"window", "display"}}
		description += " Only for an explicit full-screen request, use action=observe scope=display (main display, read-only)."
	}
	return object{"name": "computer", "description": description,
		"parameters": object{"type": "object", "additionalProperties": false, "properties": props}}
}

func serveDesktop(base, target string) error {
	if platform != "mac" || os.Geteuid() == 0 || target == "" {
		return errors.New("run as a signed-in Mac user with demo or an app bundle ID")
	}
	if nativeStep == nil {
		return errors.New("build the Mac Node with desktop support")
	}
	d := &desktopSession{target: target}
	var err error
	c := config{URL: base, Mode: "desktop", ID: "mac-" + randomID(), desktop: d}
	if err = c.validate(); err != nil {
		return err
	}
	fmt.Fprintln(os.Stderr, "Enter a one-time device pairing code:")
	if _, err = fmt.Fscanln(os.Stdin, &c.Token); err != nil {
		return errors.New("expected pairing code on stdin")
	}
	parent, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	ctx, cancel := context.WithTimeout(parent, 5*time.Minute)
	defer cancel()
	d.ctx, d.cancel = ctx, cancel
	c, err = c.pair()
	if err != nil {
		return err
	}
	ws, err := c.connect()
	if err != nil {
		return err
	}

	fmt.Fprintf(os.Stderr, "Computer session %s on %s (5 minutes, Ctrl-C to stop)\n", c.ID, target)
	go func() { <-ctx.Done(); ws.Close() }()
	return newNode(c).session(ws)
}

type desktopAction struct {
	Type    string          `json:"action"`
	Scope   string          `json:"scope,omitempty"`
	Actions []desktopAction `json:"actions,omitempty"`
	Frame   string          `json:"frame_id,omitempty"`
	X       *int            `json:"x,omitempty"`
	Y       *int            `json:"y,omitempty"`
	Text    string          `json:"text,omitempty"`
	Key     string          `json:"key,omitempty"`
}

func (d *desktopSession) validate(a desktopAction) error {
	if a.Scope != "" && (a.Type != "observe" || (a.Scope != "window" && a.Scope != "display")) {
		return errors.New("scope is only valid for window or display observation")
	}
	if a.Type != "batch" && a.Actions != nil {
		return errors.New("unexpected actions")
	}
	if a.Type == "observe" {
		if a.Frame != "" || a.X != nil || a.Y != nil || a.Key != "" || a.Text != "" {
			return errors.New("unexpected observation fields")
		}
		return nil
	}
	if d.target == "demo" && a.Type != "click" {
		return errors.New("demo supports only observe and click")
	}
	if d.scope == "read-only" {
		return errors.New("read-only screenshot; observe the frontmost window with Accessibility enabled before input")
	}
	if d.frame == "" || a.Frame != d.frame {
		return errors.New("missing or stale frame")
	}
	if a.Type == "batch" {
		if len(a.Actions) < 2 || len(a.Actions) > 6 || a.Text != "" || a.Key != "" || a.X != nil || a.Y != nil {
			return errors.New("expected 2-6 actions")
		}
		for i, sub := range a.Actions {
			if sub.Frame != "" || sub.Actions != nil || sub.Type == "batch" || sub.Type == "observe" || (sub.Key == "enter" && i < len(a.Actions)-1) {
				return fmt.Errorf("invalid batch action %d", i+1)
			}
			sub.Frame = d.frame
			if err := d.validate(sub); err != nil {
				return fmt.Errorf("batch action %d: %w", i+1, err)
			}
		}
		return nil
	}
	switch a.Type {
	case "click":
		if a.Text == "" && a.Key == "" && a.X != nil && a.Y != nil && *a.X >= 0 && *a.Y >= 0 && *a.X < d.width && *a.Y < d.height {
			return nil
		}
	case "type":
		if a.X == nil && a.Y == nil && a.Key == "" && a.Text != "" && len([]rune(a.Text)) <= 256 && !strings.ContainsAny(a.Text, "\r\n\t\x00") {
			return nil
		}
	case "keypress":
		if a.X != nil || a.Y != nil || a.Text != "" {
			break
		}
		switch a.Key {
		case "enter", "tab", "escape", "backspace":
			return nil
		}
	}
	return errors.New("invalid desktop action")
}

func (d *desktopSession) step(c config, raw json.RawMessage) (object, string, error) {
	a := desktopAction{Type: "observe"}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if !bytes.HasPrefix(bytes.TrimSpace(raw), []byte("{")) || !json.Valid(raw) || dec.Decode(&a) != nil {
		return nil, "", errors.New("invalid desktop parameters")
	}
	if time.Now().After(d.expires) {
		d.frame, d.scope = "", ""
	}
	if err := d.validate(a); err != nil {
		return nil, "", err
	}
	if a.Scope == "display" && (!c.hasManagedDesktop() || !c.DisplayAllowed || d.target != frontmost) {
		return nil, "", errors.New("display_not_allowed: ask the Mac user to run xagent-node mode full locally and choose ALLOW DISPLAY")
	}
	d.frame = "" // consume before dispatch, including failures after an input event
	ctx, cancel := context.WithTimeout(d.ctx, 70*time.Second)
	defer cancel()
	if err := ctx.Err(); err != nil {
		return nil, "", err
	}
	// Pass the validated values to Swift, never parse untrusted fields twice.
	canonical, err := json.Marshal(a)
	if err != nil {
		return nil, "", err
	}
	out, err := nativeStep(ctx, d.target, d.scope, canonical)
	if err != nil {
		if a.Type != "observe" {
			return nil, "", fmt.Errorf("%w. Input may have been sent; never replay it", err)
		}
		return nil, "", err
	}
	win, img, ok := bytes.Cut(out, []byte("\n"))
	size, format, err := image.DecodeConfig(bytes.NewReader(img))
	ext := map[string]string{"png": "png", "jpeg": "jpg"}[format]
	if !ok || len(win) == 0 || err != nil || ext == "" ||
		size.Width < 1 || size.Height < 1 || max(size.Width, size.Height) > 1920 ||
		(a.Scope == "display" && string(win) != "read-only") {
		return nil, "", errors.New("invalid screenshot; do not repeat input")
	}
	id := randomID()
	u, _ := url.Parse(c.URL)
	u.Scheme = map[string]string{"ws": "http", "wss": "https"}[u.Scheme]
	u = u.JoinPath("api", "device-media", c.ID, id)
	u.RawQuery = "filename=screen." + ext
	req, err := http.NewRequestWithContext(ctx, "PUT", u.String(), bytes.NewReader(img))
	if err != nil {
		return nil, "", err
	}
	req.Header.Set("Authorization", "Bearer "+c.Token)
	req.Header.Set("Content-Type", "image/"+format)
	req.Header.Set("X-Content-SHA256", fmt.Sprintf("%x", sha256.Sum256(img)))
	client := http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	resp, err := client.Do(req)
	if err != nil {
		return nil, "", errors.New("frame upload failed; do not repeat input")
	}
	defer resp.Body.Close()
	if resp.StatusCode != 201 && resp.StatusCode != 200 {
		return nil, "", fmt.Errorf("frame upload HTTP %d; do not repeat input", resp.StatusCode)
	}
	d.scope = string(win)
	if d.scope == "read-only" {
		target := d.target
		if a.Scope == "display" {
			target = "display"
		}
		return object{"read_only": true, "width": size.Width, "height": size.Height, "target": target}, id, nil
	}
	d.frame = randomID()[:16]
	d.expires = time.Now().Add(5 * time.Minute)

	d.width, d.height = size.Width, size.Height
	data := object{"frame_id": d.frame, "width": d.width, "height": d.height, "target": d.target}
	if d.target != "demo" {
		data["max_batch"] = 6
	}
	if a.Type == "batch" {
		data["dispatched"] = len(a.Actions)
	}
	return data, id, nil
}
