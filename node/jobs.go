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
	online     atomic.Bool
	media      mediaLimits
	uploadSlot chan struct{}
	unitPath   string
	config     config
	events     chan object
	jobs       map[string]*job
	order      []string
}

func newNode(c config) *node {
	return &node{config: c, uploadSlot: make(chan struct{}, 1), events: make(chan object, 32), jobs: make(map[string]*job)}
}

type job struct {
	mu             sync.Mutex
	refs, failures []object
	output         []byte
	truncated      bool
	state          string
	exit           int
	cancel         context.CancelFunc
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
	data := object{"state": j.state, "exit_code": j.exit, "output": string(j.output), "truncated": j.truncated}
	if len(j.refs) > 0 {
		data["attachments"] = j.refs
	}
	if len(j.failures) > 0 {
		data["attachment_errors"] = j.failures
	}
	return data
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
func (n *node) start(command string, request string, foreground time.Duration, paths ...string) (object, error) {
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
	var cmd *exec.Cmd
	if command != "" {
		cmd = exec.CommandContext(ctx, "/bin/sh", "-c", command)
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
	}
	id := randomID()
	limits := n.media
	done := make(chan struct{})
	go func() {
		defer close(done)
		if gate != nil {
			defer gate.Close()
		}
		defer cancel()
		var err error
		exit := 0
		if cmd != nil {
			err = cmd.Wait()
			exit = cmd.ProcessState.ExitCode()
		}
		state := "completed"
		switch {
		case ctx.Err() == context.DeadlineExceeded:
			state = "timed_out"
		case ctx.Err() == context.Canceled:
			state = "cancelled"
		case err != nil:
			state = "failed"
		}
		var refs, failures []object
		if state == "completed" && len(paths) > 0 {
			refs, failures = n.uploadFiles(ctx, limits, paths)
		}
		j.mu.Lock()
		j.refs, j.failures = refs, failures
		j.state = state
		j.exit = exit
		j.mu.Unlock()
		log.Printf("request=%q job=%s state=%s exit=%d uploaded=%d upload_errors=%d", request, id, state, exit, len(refs), len(failures))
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
