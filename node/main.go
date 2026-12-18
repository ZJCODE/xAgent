// xagent-node is an outbound-only Linux and macOS Device client.
package main

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"net/url"
	"os"
	"runtime"
	"strings"
	"time"

	"github.com/gorilla/websocket"
)

type object = map[string]any
type config struct {
	URL   string `json:"url"`
	ID    string `json:"id"`
	Token string `json:"token"`
	Mode  string `json:"mode"`
}

func (c config) validate() error {
	u, err := url.Parse(c.URL)
	if err != nil || u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" ||
		(u.Scheme != "wss" && !(u.Scheme == "ws" && (u.Hostname() == "127.0.0.1" || u.Hostname() == "::1" || u.Hostname() == "localhost"))) {
		return errors.New("use wss:// or a loopback WebSocket through an SSH tunnel")
	}
	if c.Mode != "observer" && c.Mode != "operator" && c.Mode != "full" {
		return errors.New("invalid mode")
	}
	return nil
}

func randomID() string {
	var b [16]byte
	rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

func (c config) dial() (*websocket.Conn, *http.Response, error) {
	dialer := websocket.Dialer{HandshakeTimeout: 10 * time.Second}
	return dialer.Dial(strings.TrimRight(c.URL, "/")+"/ws/devices/"+c.ID, http.Header{"Authorization": {"Bearer " + c.Token}})
}

func (c config) connect() (*websocket.Conn, error) {
	ws, _, err := c.dial()
	if err != nil {
		return nil, err
	}
	ws.SetReadLimit(65536)
	name, _ := os.Hostname()
	if len(name) > 240 {
		name = name[:240]
	}
	caps := capabilities(c.Mode)
	metadata := object{"kind": platform + "-node", "version": nodeVersion, "mode": c.Mode, "arch": runtime.GOARCH, "metrics": metrics()}
	err = send(ws, object{"type": "register", "device_id": c.ID, "name": name, "capabilities": caps,
		"metadata": metadata})
	if err != nil {
		ws.Close()
		return nil, err
	}
	return ws, nil
}

func send(ws *websocket.Conn, v object) error {
	data, err := json.Marshal(v)
	if err != nil || len(data) > 65536 {
		return errors.New("invalid or oversized frame")
	}
	ws.SetWriteDeadline(time.Now().Add(8 * time.Second))
	return ws.WriteMessage(websocket.TextMessage, data)
}

func (c config) pair() (config, error) {
	ws, err := c.connect()
	if err != nil {
		return c, err
	}
	defer ws.Close()
	ws.SetReadDeadline(time.Now().Add(10 * time.Second))
	var reply struct {
		Type, Credential string
		ID               string `json:"device_id"`
	}
	if err = ws.ReadJSON(&reply); err != nil {
		return c, err
	}
	if reply.Type != "paired" || reply.ID != c.ID || !strings.HasPrefix(reply.Credential, "dvc_") {
		return c, errors.New("invalid pairing response")
	}
	c.Token = reply.Credential
	return c, nil
}

type command struct {
	Type       string
	ID         string `json:"command_id"`
	Capability string
	Params     json.RawMessage
}

func (n *node) session(ws *websocket.Conn) error {
	defer ws.Close()
	// Only a successful registration can make an update healthy.
	ws.SetReadDeadline(time.Now().Add(10 * time.Second))
	var ready struct {
		Media mediaLimits `json:"media"`
		Type  string
		ID    string `json:"device_id"`
	}
	if err := ws.ReadJSON(&ready); err != nil {
		return fmt.Errorf("Agent registration acknowledgement: %w", err)
	}
	if ready.Type != "node_ready" || ready.ID != n.config.ID {
		return errors.New("invalid Node registration acknowledgement")
	}
	n.media = ready.Media
	n.online.Store(true)
	defer n.online.Store(false)
	log.Printf("connected id=%s mode=%s", n.config.ID, n.config.Mode)
	done := make(chan struct{})
	defer close(done)
	// Never block the reader on command execution: it also services ping/pong.
	input := make(chan command, 8)
	go keepAlive(ws, done, 20*time.Second)
	go func() {
		defer close(input)
		refresh := func(string) error { return ws.SetReadDeadline(time.Now().Add(75 * time.Second)) }
		ws.SetPongHandler(refresh)
		refresh("")
		for {
			var cmd command
			if ws.ReadJSON(&cmd) != nil || cmd.Type != "command" || cmd.ID == "" || len(cmd.ID) > 128 {
				return
			}
			select {
			case input <- cmd:
			case <-done:
				return
			default:
				// Backpressure must not stall the control channel.
				ws.Close()
				return
			}
		}
	}()
	tick := time.NewTicker(20 * time.Second)
	defer tick.Stop()
	for {
		var msg object
		var gate *os.File
		select {
		case cmd, ok := <-input:
			if !ok {
				return errors.New("connection closed")
			}
			log.Printf("request id=%q capability=%q", cmd.ID, cmd.Capability)
			var data object
			var err error
			gate, err = serviceLock(n.unitPath, false)
			if err == nil {
				data, err = n.execute(cmd)
			}
			msg = object{"type": "result", "command_id": cmd.ID, "ok": err == nil, "data": data}
			if refs, ok := data["attachments"]; ok {
				msg["attachments"] = refs
				delete(data, "attachments")
			}
			if err != nil {
				msg["error"] = err.Error()
			}
			log.Printf("result id=%q ok=%t", cmd.ID, err == nil)
		case <-tick.C:
			msg = object{"type": "node_metrics", "metrics": metrics()}
		case msg = <-n.events:
		}
		err := send(ws, msg)
		if gate != nil {
			gate.Close()
		}
		if err != nil {
			return err
		}
	}
}

// Gorilla permits WriteControl concurrently with the single data writer.
func keepAlive(ws *websocket.Conn, done <-chan struct{}, interval time.Duration) {
	tick := time.NewTicker(interval)
	defer tick.Stop()
	for {
		select {
		case <-done:
			return
		case <-tick.C:
			if err := ws.WriteControl(websocket.PingMessage, nil, time.Now().Add(5*time.Second)); err != nil {
				ws.Close()
				return
			}
		}
	}
}

func run() error {
	if os.Geteuid() == 0 {
		return errors.New("refusing to serve commands as root")
	}
	path, err := credentialPath()
	if err != nil {
		return err
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	var c config
	if err = json.Unmarshal(data, &c); err != nil {
		return err
	}
	if err = c.validate(); err != nil {
		return err
	}
	if !strings.HasPrefix(c.Token, "dvc_") || !strings.HasPrefix(c.ID, platform+"-") {
		return errors.New("missing paired identity")
	}
	log.Printf("starting %s node version=%s", platform, nodeVersion)
	n := newNode(c)
	installation, err := localInstallation()
	if err != nil {
		return err
	}
	n.unitPath = installation.unit
	listener, err := n.listenHealth(installation.socket)
	if err != nil {
		return err
	}
	defer listener.Close()
	delay := time.Second
	for {
		ws, err := c.connect()
		if err == nil {
			start := time.Now()
			err = n.session(ws)
			if time.Since(start) > time.Minute {
				delay = time.Second
			}
		}
		log.Printf("disconnected: %v, retry in %s", err, delay)
		time.Sleep(delay)
		delay = min(delay*2, time.Minute)
	}
}

func main() {
	if len(os.Args) == 3 && os.Args[1] == "mode" {
		if err := changeMode(os.Args[2]); err != nil {
			log.Fatal(err)
		}
		return
	}
	if len(os.Args) != 2 {
		fmt.Fprintln(os.Stderr, "usage: xagent-node install|run|version|update|doctor|status|logs|restart|uninstall|mode <observer|operator|full>")
		os.Exit(2)
	}
	var err error
	switch os.Args[1] {
	case "update", "doctor":
		err = maintain(os.Args[1])
	case "version":
		fmt.Printf("xagent-node %s %s/%s\n", nodeVersion, platform, runtime.GOARCH)
	case "run":
		err = run()
	case "install":
		err = install()
	case "status", "restart", "logs", "uninstall":
		err = manage(os.Args[1])
	default:
		err = errors.New("unknown command")
	}
	if err != nil {
		log.Fatal(err)
	}
}
