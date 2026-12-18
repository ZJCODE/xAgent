package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"path/filepath"
	"sync/atomic"
	"syscall"
	"time"
)

// The local client never receives credentials, commands, files or screenshots.
// Ask the running service for permissions: a Terminal process has a different
// macOS privacy context from the installed LaunchAgent.
type health struct {
	PID         int
	ID, Version string
	Online      bool
	Desktop     object
}

type installation struct {
	settings, binary, unit, socket string
	definition                     []byte
	restart                        func() error
}

func (n *node) listenHealth(path string) (net.Listener, error) {
	if fi, err := os.Lstat(path); err == nil {
		if fi.Mode()&os.ModeSocket == 0 {
			return nil, errors.New("unexpected file at Node status socket")
		}
		if conn, err := net.DialTimeout("unix", path, time.Second); err == nil {
			conn.Close()
			return nil, errors.New("node already running")
		} else if !errors.Is(err, syscall.ECONNREFUSED) {
			return nil, err
		}
		if err := os.Remove(path); err != nil {
			return nil, err
		}
	}
	listener, err := net.Listen("unix", path)
	if err != nil {
		return nil, err
	}
	if err := os.Chmod(path, 0600); err != nil {
		listener.Close()
		return nil, err
	}
	var requesting atomic.Bool
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			conn.SetDeadline(time.Now().Add(2 * time.Second))
			var action [1]byte
			if _, err := io.ReadFull(conn, action[:]); err == nil {
				s := health{PID: os.Getpid(), Version: nodeVersion, ID: n.config.ID, Online: n.online.Load()}
				if n.config.hasManagedDesktop() {
					s.Desktop = desktopPermissions()
					if action[0] == 'p' && requestPermissions != nil && requesting.CompareAndSwap(false, true) {
						go func() { defer requesting.Store(false); requestPermissions() }()
					}
				}
				json.NewEncoder(conn).Encode(s)
			}
			conn.Close()
		}
	}()
	return listener, nil
}

func (i installation) status(prompt bool) (health, error) {
	var s health
	conn, err := net.DialTimeout("unix", i.socket, time.Second)
	if err != nil {
		return s, err
	}
	defer conn.Close()
	conn.SetDeadline(time.Now().Add(2 * time.Second))
	op := byte('s')
	if prompt {
		op = 'p'
	}
	if _, err = conn.Write([]byte{op}); err != nil {
		return s, err
	}
	err = json.NewDecoder(io.LimitReader(conn, 4096)).Decode(&s)
	return s, err
}

// Both service managers keep the same unit file across binary swaps.
// A running command holds a shared lock, including after promotion to a job.
func serviceLock(path string, exclusive bool) (*os.File, error) {
	if path == "" {
		return nil, nil
	} // Foreground demo and test sessions
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	mode := syscall.LOCK_SH
	if exclusive {
		mode = syscall.LOCK_EX
	}
	if err = syscall.Flock(int(f.Fd()), mode|syscall.LOCK_NB); err != nil {
		f.Close()
		return nil, fmt.Errorf("node busy with a command or maintenance; retry when idle: %w", err)
	}
	return f, nil
}

func maintain(action string) error {
	i, err := localInstallation()
	if err != nil {
		return err
	}
	if platform == "linux" && os.Geteuid() != 0 {
		return fmt.Errorf("run sudo xagent-node %s", action)
	}
	lock, err := lockInstall(i.settings)
	if err != nil {
		return err
	}
	defer lock.Close()
	c, exists, err := existingInstall(i.settings, i.binary, i.unit, i.definition)
	if err != nil {
		return err
	}
	if !exists {
		return errors.New("node not installed; pair from Devices first")
	}
	if action == "update" {
		return i.update(c)
	}
	return i.doctor(c)
}

func (i installation) waitOnline(id, version string, oldPID int, timeout time.Duration) (health, error) {
	end := time.Now().Add(timeout)
	for {
		s, err := i.status(false)
		if err == nil && s.ID == id && s.PID > 0 && s.PID != oldPID && s.Version == version && s.Online {
			return s, nil
		}
		if time.Now().After(end) {
			return health{}, errors.New("node did not reconnect; check the Agent address, pairing and node logs")
		}
		time.Sleep(250 * time.Millisecond)
	}
}

func serviceStopped(err error) bool {
	return errors.Is(err, os.ErrNotExist) || errors.Is(err, syscall.ECONNREFUSED)
}

func (i installation) doctor(c config) error {
	fmt.Printf("Node %s  %s  mode=%s\n", nodeVersion, c.ID, c.Mode)
	s, err := i.status(false)
	if err != nil {
		if !serviceStopped(err) {
			return err
		}
		gate, err := serviceLock(i.unit, true)
		if err != nil {
			return err
		}
		fmt.Println("Starting the local Node service...")
		err = i.restart()
		gate.Close()
		if err != nil {
			return err
		}
		s, err = i.waitOnline(c.ID, nodeVersion, 0, 15*time.Second)
		if err != nil {
			return err
		}
	}
	if s.ID != c.ID || s.Version != nodeVersion {
		return errors.New("running Node differs from installed configuration; restart the service")
	}
	if !s.Online {
		log.Print("Gateway offline or still connecting")
	}
	if c.hasManagedDesktop() {
		if err := i.repairDesktop(s); err != nil {
			return err
		}
	} else if platform == "mac" {
		fmt.Println("Desktop disabled. To opt in locally run ~/.local/bin/xagent-node mode full.")
	}
	if _, err = i.waitOnline(c.ID, nodeVersion, 0, 10*time.Second); err != nil {
		return err
	}
	fmt.Println("Node connected and ready")
	return nil
}

func missingPermission(d object) string {
	if d["accessibility"] != true {
		return "Accessibility"
	}
	if d["screen_recording"] != true {
		return "ScreenCapture"
	}
	return ""
}

func (i installation) repairDesktop(s health) error {
	if s.Desktop["supported"] != true {
		return errors.New("desktop control requires macOS 14 or later and a desktop-enabled build")
	}
	if missingPermission(s.Desktop) == "" {
		fmt.Println("Screen Recording and Accessibility granted")
		return nil
	}
	if _, err := i.status(true); err != nil {
		return err
	}
	fmt.Printf("Grant missing permissions to %s in System Settings. Checking for up to 90 seconds.\n", i.binary)
	opened := ""
	start := time.Now()
	for time.Since(start) < 90*time.Second {
		time.Sleep(time.Second)
		status, err := i.status(false)
		if err != nil {
			continue
		}
		key := missingPermission(status.Desktop)
		if key == "" {
			fmt.Println("Desktop permissions verified")
			return nil
		}
		if key != opened && time.Since(start) > 4*time.Second {
			if opened == "" {
				// Reveal the hidden executable for the Settings file picker.
				if err := system("/usr/bin/open", "-R", i.binary); err != nil {
					log.Print(err)
				}
			}
			opened = key
			fmt.Println("Waiting for", key)
			if err := system("/usr/bin/open", "x-apple.systempreferences:com.apple.preference.security?Privacy_"+key); err != nil {
				log.Print(err)
			}
		}
	}
	// Some macOS versions keep reporting the old permission until relaunch.
	// Only restart on local confirmation and when no work is active.
	tty, err := os.OpenFile("/dev/tty", os.O_RDWR, 0)
	if err == nil {
		defer tty.Close()
		fmt.Fprint(tty, "If you have enabled both permissions, restart Node and verify now? [y/N] ")
		line, _ := bufio.NewReader(tty).ReadString('\n')
		if line == "y\n" || line == "Y\n" {
			gate, err := serviceLock(i.unit, true)
			if err != nil {
				return err
			}
			defer gate.Close()
			if err = i.restart(); err != nil {
				return err
			}
			after, err := i.waitOnline(s.ID, s.Version, s.PID, 20*time.Second)
			if err != nil {
				return err
			}
			if missingPermission(after.Desktop) == "" {
				return nil
			}
		}
	}
	return fmt.Errorf("desktop permissions incomplete; check %s and rerun %s doctor", filepath.Base(i.binary), localCommand)
}
