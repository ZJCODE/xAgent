package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"syscall"
	"time"
)

// The local client receives only service identity and connection status.
type health struct {
	PID         int
	ID, Version string
	Online      bool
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
				json.NewEncoder(conn).Encode(s)
			}
			conn.Close()
		}
	}()
	return listener, nil
}

func (i installation) status() (health, error) {
	var s health
	conn, err := net.DialTimeout("unix", i.socket, time.Second)
	if err != nil {
		return s, err
	}
	defer conn.Close()
	conn.SetDeadline(time.Now().Add(2 * time.Second))
	if _, err = conn.Write([]byte{'s'}); err != nil {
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
	}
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
		s, err := i.status()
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
	s, err := i.status()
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
	if _, err = i.waitOnline(c.ID, nodeVersion, 0, 10*time.Second); err != nil {
		return err
	}
	fmt.Println("Node connected and ready")
	return nil
}
