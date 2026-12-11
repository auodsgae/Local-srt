package main

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"
)

var mediaExtensions = strings.Fields(
	"mp4 mkv avi mov wmv flv webm ts m2ts mpg mpeg m4v vob 3gp f4v mxf wav mp3 m4a aac flac ogg opus wma",
)

type Job struct {
	Input   string `json:"input"`
	Name    string `json:"name"`
	Output  string `json:"output,omitempty"`
	Status  string `json:"status"`
	Stage   string `json:"stage,omitempty"`
	Phase   string `json:"phase,omitempty"`
	Percent int    `json:"percent"`
	// Busy means the current step has no measurable progress yet.
	Busy bool `json:"busy"`
	// ETA is the estimated seconds left in the current step, or -1.
	ETA       int    `json:"eta"`
	StartedAt int64  `json:"startedAt,omitempty"`
	Error     string `json:"error,omitempty"`
}

type Snapshot struct {
	Jobs       []Job  `json:"jobs"`
	Running    bool   `json:"running"`
	Active     int    `json:"active"`
	Device     string `json:"device"`
	CUDA       bool   `json:"cuda"`
	Notice     string `json:"notice"`
	Revision   int    `json:"revision"`
	Cancelling bool   `json:"cancelling"`
}

type queue struct {
	mu       sync.Mutex
	jobs     []Job
	running  bool
	active   int
	device   string
	notice   string
	revision int

	session    *workerSession
	cancelling bool
}

func newQueue() *queue {
	device := "cpu"
	if supportsCUDA && !strings.EqualFold(os.Getenv("LOCAL_SRT_DEFAULT_DEVICE"), "cpu") {
		device = "cuda"
	}
	return &queue{device: device, active: -1}
}

func (q *queue) snapshot() Snapshot {
	q.mu.Lock()
	defer q.mu.Unlock()
	return Snapshot{
		Jobs: slices.Clone(q.jobs), Running: q.running, Active: q.active,
		Device: q.device, CUDA: supportsCUDA, Notice: q.notice, Revision: q.revision,
		Cancelling: q.cancelling,
	}
}

// Caller holds q.mu.
func (q *queue) setNotice(message string) {
	q.notice = message
	q.revision++
}

func (q *queue) add(paths []string) {
	if len(paths) == 0 {
		return
	}
	q.mu.Lock()
	defer q.mu.Unlock()
	skipped := 0
	for _, path := range paths {
		path, err := filepath.Abs(path)
		if err != nil || !slices.Contains(mediaExtensions, strings.TrimPrefix(strings.ToLower(filepath.Ext(path)), ".")) {
			skipped++
			continue
		}
		info, err := os.Stat(path)
		if err != nil || !info.Mode().IsRegular() {
			skipped++
			continue
		}
		if slices.ContainsFunc(q.jobs, func(job Job) bool { return strings.EqualFold(job.Input, path) }) {
			continue
		}
		q.jobs = append(q.jobs, Job{Input: path, Name: filepath.Base(path), Status: "queued", ETA: -1})
	}
	if skipped > 0 {
		q.setNotice(fmt.Sprintf("Skipped %d unsupported or unavailable file(s).", skipped))
	} else {
		q.setNotice("")
	}
}

func (q *queue) clear() error {
	q.mu.Lock()
	defer q.mu.Unlock()
	if q.running {
		return errors.New("Wait for the queue to finish before clearing it.")
	}
	q.jobs = nil
	q.active = -1
	q.setNotice("")
	return nil
}

func (q *queue) start(device string) error {
	q.mu.Lock()
	defer q.mu.Unlock()
	if q.running {
		return errors.New("The queue is already running.")
	}
	if device != "cpu" && !(supportsCUDA && device == "cuda") {
		return errors.New("Select an available transcription device.")
	}
	if !slices.ContainsFunc(q.jobs, func(job Job) bool { return job.Status != "saved" }) {
		return errors.New("Add a file to transcribe.")
	}
	runtime, err := findWorker()
	if err != nil {
		return err
	}
	q.running = true
	q.cancelling = false
	q.device = device
	for i := range q.jobs {
		if q.jobs[i].Status != "saved" {
			q.jobs[i].Status = "queued"
			q.jobs[i].Percent = 0
			q.jobs[i].Error = ""
			q.jobs[i].ETA = -1
		}
	}
	q.setNotice("")
	go q.run(runtime, device)
	return nil
}

// cancel stops the file in progress and leaves the rest of the queue waiting.
func (q *queue) cancel() error {
	q.mu.Lock()
	if !q.running {
		q.mu.Unlock()
		return nil
	}
	q.cancelling = true
	q.revision++
	session := q.session
	q.mu.Unlock()
	if session != nil {
		session.kill()
	}
	return nil
}

func (q *queue) nextQueued() int {
	return slices.IndexFunc(q.jobs, func(job Job) bool { return job.Status == "queued" })
}

func (q *queue) run(runtime workerRuntime, device string) {
	q.mu.Lock()
	for {
		i := q.nextQueued()
		if i < 0 || q.cancelling {
			break
		}
		q.active = i
		job := &q.jobs[i]
		job.Status, job.Stage, job.Phase, job.Busy, job.ETA = "working", "Starting", "start", true, -1
		job.StartedAt = time.Now().UnixMilli()
		input := job.Input
		session := q.session
		q.revision++
		q.mu.Unlock()

		update := func(event workerEvent) {
			q.mu.Lock()
			defer q.mu.Unlock()
			active := &q.jobs[i]
			if event.Type == "device" {
				q.device = event.Device
				q.setNotice(event.Message)
				return
			}
			applyProgress(active, event)
			q.revision++
		}

		var output string
		var err error
		if session == nil || !session.alive() {
			session, err = runtime.start(update)
			q.mu.Lock()
			q.session = session
			cancelled := q.cancelling
			q.mu.Unlock()
			if err == nil && cancelled {
				session.kill()
			}
		}
		if err == nil {
			output, err = session.transcribe(input, device, update)
		}

		q.mu.Lock()
		job = &q.jobs[i]
		job.Stage, job.Phase, job.Busy, job.ETA = "", "", false, -1
		switch {
		case q.cancelling:
			job.Status, job.Percent = "queued", 0
		case err != nil:
			job.Status, job.Error = "failed", err.Error()
		default:
			job.Status, job.Output, job.Percent = "saved", output, 100
		}
		q.revision++
	}
	session := q.session
	q.session = nil
	cancelled := q.cancelling
	q.running = false
	q.cancelling = false
	if cancelled {
		q.setNotice("Cancelled. Press Transcribe to continue with the remaining files.")
	} else if q.notice == "" || !strings.Contains(q.notice, "CPU") {
		q.setNotice("")
	}
	q.revision++
	q.mu.Unlock()
	if session != nil {
		session.close()
	}
}

func applyProgress(job *Job, event workerEvent) {
	if event.Stage != "" {
		job.Stage = event.Stage
	}
	if event.Phase != "" && event.Phase != job.Phase {
		job.Phase = event.Phase
		job.Percent = 0
	}
	if event.Mode == "indeterminate" {
		job.Busy = true
	}
	if event.Percent != nil {
		job.Busy = false
		job.Percent = min(100, max(0, *event.Percent))
	}
	job.ETA = -1
	if event.ETA != nil {
		job.ETA = *event.ETA
	}
}
