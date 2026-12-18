package main

import (
	"context"
	"errors"
	"log"
	"os/exec"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

type node struct {
	online   atomic.Bool
	unitPath string
	config   config
	events   chan object
	jobs     map[string]*job
	order    []string
}

func newNode(c config) *node {
	return &node{config: c, events: make(chan object, 32), jobs: make(map[string]*job)}
}

type job struct {
	mu        sync.Mutex
	output    []byte
	truncated bool
	state     string
	exit      int
	cancel    context.CancelFunc
}

func (j *job) Write(data []byte) (int, error) {
	j.mu.Lock()
	defer j.mu.Unlock()
	count := min(len(data), 8192-len(j.output))
	j.output = append(j.output, data[:count]...)
	if count < len(data) {
		j.truncated = true
	}
	return len(data), nil
}

func (j *job) snapshot() object {
	j.mu.Lock()
	defer j.mu.Unlock()
	return object{"state": j.state, "exit_code": j.exit, "output": string(j.output), "truncated": j.truncated}
}

func (n *node) lookup(id string, cancel bool) (object, error) {
	j := n.jobs[id]
	if j == nil {
		return nil, errors.New("unknown or expired job")
	}
	if cancel {
		j.cancel()
	}
	return j.snapshot(), nil
}

// Only the session loop mutates the registry. Finished jobs survive reconnects.
func (n *node) start(command string, request string, foreground time.Duration) (object, error) {
	if len(command) > 8192 {
		return nil, errors.New("command too large")
	}
	running := 0
	oldest := -1
	for i, key := range n.order {
		if n.jobs[key].snapshot()["state"] == "running" {
			running++
		} else if oldest < 0 {
			oldest = i
		}
	}
	if running >= 4 {
		return nil, errors.New("four jobs already running")
	}
	gate, err := serviceLock(n.unitPath, false)
	if err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Hour)
	j := &job{state: "running", exit: -1, cancel: cancel}
	cmd := exec.CommandContext(ctx, "/bin/sh", "-c", command)
	cmd.Env = []string{"PATH=/usr/local/bin:/usr/bin:/bin", "LANG=C.UTF-8", "HOME=."}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Cancel = func() error { return syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL) }
	cmd.WaitDelay = time.Second
	cmd.Stdout = j
	cmd.Stderr = j
	if err := cmd.Start(); err != nil {
		if gate != nil {
			gate.Close()
		}
		cancel()
		return nil, err
	}
	id := randomID()
	done := make(chan struct{})
	go func() {
		defer close(done)
		if gate != nil {
			defer gate.Close()
		}
		defer cancel()
		err := cmd.Wait()
		state := "completed"
		switch {
		case ctx.Err() == context.DeadlineExceeded:
			state = "timed_out"
		case ctx.Err() == context.Canceled:
			state = "cancelled"
		case err != nil:
			state = "failed"
		}
		j.mu.Lock()
		j.state = state
		j.exit = cmd.ProcessState.ExitCode()
		j.mu.Unlock()
		log.Printf("request=%q job=%s state=%s exit=%d", request, id, state, j.exit)
	}()
	select {
	case <-done:
		return j.snapshot(), nil
	case <-time.After(foreground):
	}
	result := j.snapshot()
	if result["state"] != "running" {
		return result, nil
	}
	if len(n.order) >= 32 {
		delete(n.jobs, n.order[oldest])
		n.order = append(n.order[:oldest], n.order[oldest+1:]...)
	}
	n.jobs[id] = j
	n.order = append(n.order, id)
	result["job_id"] = id
	go func() {
		<-done
		event := object{"type": "event", "event_type": "job.finished", "event_id": randomID(), "context": "Shell job " + id + " " + j.state, "data": object{"job_id": id, "state": j.state}}
		select {
		case n.events <- event:
		default:
			log.Print("completion queue full; use shell action=status")
		}
	}()
	return result, nil
}
