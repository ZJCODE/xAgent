package main

import (
	"bytes"
	"context"
	encodingbinary "encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"image/png"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

const frontmost = "frontmost"

// Populated only in Mac releases built with the Swift helper.
var desktopBinary []byte

func (c config) hasManagedDesktop() bool {
	return platform == "mac" && c.Mode == "full" && c.desktop == nil && len(desktopBinary) != 0
}

func (c config) registrationCapabilities() []object {
	caps := capabilities(c.Mode)
	if c.desktop != nil {
		return append(caps, desktopCapability(c.desktop.target))
	}
	if c.hasManagedDesktop() {
		return append(caps, desktopCapability(frontmost))
	}
	return caps
}

func desktopHelper(dir string) (string, error) {
	path := filepath.Join(dir, "xagent-desktop")
	info, err := os.Lstat(path)
	if err == nil {
		if !info.Mode().IsRegular() {
			return "", errors.New("unsafe desktop helper path")
		}
		data, err := os.ReadFile(path)
		if err != nil {
			return "", err
		}
		if bytes.Equal(data, desktopBinary) && info.Mode().Perm() == 0700 {
			return path, nil
		}
	} else if !os.IsNotExist(err) {
		return "", err
	}
	return path, atomicWrite(path, desktopBinary, 0700)
}

type desktopSession struct {
	helper, target, frame string
	width, height         int
	ctx                   context.Context
	cancel                context.CancelFunc
	worker                *exec.Cmd
	workerCtx             context.Context
	stopWorker            context.CancelFunc
	requests              io.WriteCloser
	responses             io.ReadCloser
}

func desktopCapability(target string) object {
	types := []string{"screenshot", "click", "type", "keypress", "batch"}
	props := object{"x": object{"type": "integer"}, "y": object{"type": "integer"},
		"text": object{"type": "string", "maxLength": 256}, "key": object{"type": "string", "enum": []string{"enter", "tab", "backspace", "escape"}}}
	if target == "demo" {
		types = types[:2]
	} else {
		item := object{"type": object{"type": "string", "enum": types[1:4]}}
		for k, v := range props {
			item[k] = v
		}
		props["actions"] = object{"type": "array", "minItems": 2, "maxItems": 6, "items": object{"type": "object", "required": []string{"type"}, "additionalProperties": false, "properties": item}}
	}
	props["frame_id"] = object{"type": "string"}
	props["type"] = object{"type": "string", "enum": types}
	return object{"name": "computer.step", "description": "Mac window (" + target + "). Requires local approval. Start with screenshot, then use latest frame_id and screenshot pixels from top left. Batch only on stable layouts when advertised. Stop on error; never replay uncertain input.",
		"parameters": object{"type": "object", "additionalProperties": false, "required": []string{"type"}, "properties": props}}
}

func serveDesktop(base, target string) error {
	if platform != "mac" || os.Geteuid() == 0 || target == "" {
		return errors.New("run as a signed-in Mac user with demo or an app bundle ID")
	}
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	d := &desktopSession{helper: filepath.Join(filepath.Dir(exe), "xagent-desktop"), target: target}
	if _, err = os.Stat(d.helper); err != nil {
		return err
	}
	c := config{URL: base, Mode: "observer", ID: "mac-" + randomID(), desktop: d}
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
	Type    string          `json:"type"`
	Actions []desktopAction `json:"actions,omitempty"`
	Frame   string          `json:"frame_id,omitempty"`
	X       *int            `json:"x,omitempty"`
	Y       *int            `json:"y,omitempty"`
	Text    string          `json:"text,omitempty"`
	Key     string          `json:"key,omitempty"`
}

func (d *desktopSession) validate(a desktopAction) error {
	if a.Type != "batch" && a.Actions != nil {
		return errors.New("unexpected actions")
	}
	if a.Type == "screenshot" {
		return nil
	}
	if d.target == "demo" && a.Type != "click" {
		return errors.New("demo supports only screenshot and click")
	}
	if d.frame == "" || a.Frame != d.frame {
		return errors.New("missing or stale frame")
	}
	if a.Type == "batch" {
		if len(a.Actions) < 2 || len(a.Actions) > 6 || a.Text != "" || a.Key != "" || a.X != nil || a.Y != nil {
			return errors.New("expected 2-6 actions")
		}
		for i, sub := range a.Actions {
			if sub.Frame != "" || sub.Actions != nil || sub.Type == "batch" || sub.Type == "screenshot" || (sub.Key == "enter" && i < len(a.Actions)-1) {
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
	var a desktopAction
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if dec.Decode(&a) != nil {
		return nil, "", errors.New("invalid desktop parameters")
	}
	d.expireWorker()
	if err := d.validate(a); err != nil {
		return nil, "", err
	}
	d.frame = "" // consume before dispatch, including failures after an input event
	ctx, cancel := context.WithTimeout(d.ctx, 70*time.Second)
	defer cancel()
	out, err := d.exchange(ctx, a)
	if err != nil {
		d.closeWorker()

		return nil, "", errors.New("desktop stopped or denied; check local helper. Do not repeat input")
	}
	win, img, ok := bytes.Cut(out, []byte("\n"))
	size, err := png.DecodeConfig(bytes.NewReader(img))
	if !ok || len(win) == 0 || err != nil {
		return nil, "", errors.New("invalid screenshot; do not repeat input")
	}
	id := randomID()
	u, _ := url.Parse(c.URL)
	u.Scheme = map[string]string{"ws": "http", "wss": "https"}[u.Scheme]
	u = u.JoinPath("api", "device-media", c.ID, id)
	u.RawQuery = "filename=screen.png"
	req, err := http.NewRequestWithContext(ctx, "PUT", u.String(), bytes.NewReader(img))
	if err != nil {
		return nil, "", err
	}
	req.Header.Set("Authorization", "Bearer "+c.Token)
	req.Header.Set("Content-Type", "image/png")
	client := http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	resp, err := client.Do(req)
	if err != nil {
		return nil, "", errors.New("frame upload failed; do not repeat input")
	}
	defer resp.Body.Close()
	if resp.StatusCode != 201 && resp.StatusCode != 200 {
		return nil, "", fmt.Errorf("frame upload HTTP %d; do not repeat input", resp.StatusCode)
	}
	d.frame = randomID()[:16]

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

// Commands are serialized by node.session. Never retry an interrupted exchange.
func (d *desktopSession) exchange(ctx context.Context, a desktopAction) ([]byte, error) {
	if d.worker == nil {
		if d.target == frontmost && d.helper == "" {
			settings, err := credentialPath()
			if err != nil {
				return nil, err
			}
			helper, err := desktopHelper(filepath.Dir(settings))
			if err != nil {
				return nil, err
			}
			d.helper = helper
		}
		d.workerCtx, d.stopWorker = context.WithTimeout(d.ctx, 5*time.Minute)
		cmd := exec.CommandContext(d.workerCtx, d.helper, d.target, "--session")
		cmd.Stderr = os.Stderr
		in, err := cmd.StdinPipe()
		if err != nil {
			return nil, err
		}
		out, err := cmd.StdoutPipe()
		if err != nil {
			in.Close()
			return nil, err
		}
		if err = cmd.Start(); err != nil {
			return nil, err
		}
		d.worker, d.requests, d.responses = cmd, in, out
	}
	proc := d.worker.Process
	stop := context.AfterFunc(ctx, func() { _ = proc.Kill() })
	defer stop()
	if err := json.NewEncoder(d.requests).Encode(a); err != nil {
		return nil, err
	}
	var size uint32
	if err := encodingbinary.Read(d.responses, encodingbinary.BigEndian, &size); err != nil {
		return nil, err
	}
	if size == 0 || size > 64<<20 {
		return nil, errors.New("invalid desktop response length")
	}
	data := make([]byte, size)
	_, err := io.ReadFull(d.responses, data)
	return data, err
}

func (d *desktopSession) expireWorker() {
	if d.workerCtx != nil && d.workerCtx.Err() != nil {
		d.closeWorker()
	}
}

func (d *desktopSession) closeWorker() {
	d.frame = ""
	if d.stopWorker != nil {
		d.stopWorker()
		d.stopWorker, d.workerCtx = nil, nil
	}
	if d.worker == nil {
		return
	}
	d.requests.Close()
	d.worker.Process.Kill()
	d.worker.Wait()
	d.worker = nil
}
