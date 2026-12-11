package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

type workerRuntime struct {
	python    string
	root      string
	resources string
}

type workerEvent struct {
	Type    string `json:"type"`
	Job     int    `json:"job"`
	Percent *int   `json:"percent"`
	Mode    string `json:"mode"`
	Phase   string `json:"phase"`
	Stage   string `json:"stage"`
	ETA     *int   `json:"eta_seconds"`
	Message string `json:"message"`
	Device  string `json:"device"`
}

func findWorker() (workerRuntime, error) {
	if override := os.Getenv("LOCAL_SRT_PYTHON"); override != "" {
		if !filepath.IsAbs(override) || !isFile(override) {
			return workerRuntime{}, errors.New("LOCAL_SRT_PYTHON must point to an existing Python executable using an absolute path.")
		}
		return workerRuntime{python: override}, nil
	}
	exe, err := os.Executable()
	if err != nil {
		return workerRuntime{}, err
	}
	return platformWorker(filepath.Dir(exe))
}

func isFile(path string) bool {
	info, err := os.Stat(path)
	return err == nil && info.Mode().IsRegular()
}

// workerSession is one Python worker that keeps the speech models loaded
// while it transcribes every file in the queue.
type workerSession struct {
	cmd     *exec.Cmd
	stdin   io.WriteCloser
	events  chan workerEvent
	stderr  *lastOutput
	done    chan struct{}
	readErr error
	nextID  int
}

var errCancelled = errors.New("Cancelled.")

func (r workerRuntime) start(progress func(workerEvent)) (*workerSession, error) {
	if err := r.prepare(progress); err != nil {
		return nil, err
	}
	cmd := exec.Command(r.python, "-m", "local_srt.worker", "serve")
	cmd.Dir = filepath.Dir(r.python)
	cmd.Env = append(os.Environ(), "PYTHONIOENCODING=utf-8", "PYTHONUNBUFFERED=1")
	r.configureCommand(cmd)
	return startSession(cmd)
}

func startSession(cmd *exec.Cmd) (*workerSession, error) {
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return nil, err
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	s := &workerSession{cmd: cmd, stdin: stdin, events: make(chan workerEvent, 64), stderr: &lastOutput{}, done: make(chan struct{})}
	cmd.Stderr = s.stderr
	if err := cmd.Start(); err != nil {
		return nil, fmt.Errorf("could not start the Local SRT worker: %w", err)
	}
	go func() {
		defer close(s.done)
		defer close(s.events)
		scanner := bufio.NewScanner(stdout)
		scanner.Buffer(make([]byte, 4096), 1024*1024)
		for scanner.Scan() {
			var event workerEvent
			if json.Unmarshal(scanner.Bytes(), &event) == nil {
				s.events <- event
			}
		}
		s.readErr = scanner.Err()
		_, _ = io.Copy(io.Discard, stdout)
		_ = cmd.Wait()
	}()
	return s, nil
}

// transcribe sends one file to the worker and waits for its subtitle.
func (s *workerSession) transcribe(input, device string, progress func(workerEvent)) (string, error) {
	tempDir, err := os.MkdirTemp(filepath.Dir(input), ".localsrt-")
	if err != nil {
		return "", fmt.Errorf("could not create a subtitle in the media folder: %w", err)
	}
	defer os.Remove(tempDir)
	tempSRT := filepath.Join(tempDir, "caption.srt")
	defer os.Remove(tempSRT)

	s.nextID++
	id := s.nextID
	request, err := json.Marshal(map[string]any{
		"id": id, "input": input, "output": tempSRT, "device": device, "language": "auto",
		"model": speechModel, "script": "traditional", "caption_style": "natural",
	})
	if err != nil {
		return "", err
	}
	if _, err := s.stdin.Write(append(request, '\n')); err != nil {
		return "", s.stopped()
	}
	for event := range s.events {
		if event.Job != id {
			continue
		}
		switch event.Type {
		case "progress", "device":
			progress(event)
		case "error":
			return "", errors.New(strings.TrimSpace(event.Message))
		case "result":
			if !isFile(tempSRT) {
				return "", errors.New("The Local SRT worker did not produce a subtitle.")
			}
			return saveSubtitle(tempSRT, input)
		}
	}
	return "", s.stopped()
}

func (s *workerSession) stopped() error {
	<-s.done
	if s.readErr != nil {
		return fmt.Errorf("could not read transcription status: %w", s.readErr)
	}
	if detail := s.stderr.lastLine(); detail != "" {
		return fmt.Errorf("the Local SRT worker stopped: %s", detail)
	}
	return errors.New("The Local SRT worker stopped before the subtitle was finished.")
}

func (s *workerSession) alive() bool {
	select {
	case <-s.done:
		return false
	default:
		return true
	}
}

func (s *workerSession) drain() {
	for range s.events {
	}
}

// close lets the worker exit on its own once its input ends.
func (s *workerSession) close() {
	go s.drain()
	_ = s.stdin.Close()
	select {
	case <-s.done:
	case <-time.After(10 * time.Second):
		s.kill()
	}
}

// kill stops the worker at once, for Cancel.
func (s *workerSession) kill() {
	go s.drain()
	if s.cmd.Process != nil {
		_ = s.cmd.Process.Kill()
	}
	_ = s.stdin.Close()
	<-s.done
}

type lastOutput []byte

func (b *lastOutput) Write(p []byte) (int, error) {
	const limit = 4096
	*b = append(*b, p...)
	if len(*b) > limit {
		*b = append((*b)[:0], (*b)[len(*b)-limit:]...)
	}
	return len(p), nil
}

func (b lastOutput) lastLine() string {
	line := strings.TrimSpace(string(b))
	return line[strings.LastIndexAny(line, "\r\n")+1:]
}

func saveSubtitle(tempSRT, input string) (string, error) {
	stem := strings.TrimSuffix(input, filepath.Ext(input))
	for index := 1; ; index++ {
		output := stem + ".srt"
		if index > 1 {
			output = fmt.Sprintf("%s (%d).srt", stem, index)
		}
		if err := moveSubtitle(tempSRT, output); err == nil {
			return output, nil
		} else if !errors.Is(err, os.ErrExist) {
			return "", fmt.Errorf("could not save subtitle: %w", err)
		}
	}
}
