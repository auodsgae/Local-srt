package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// TestHelperWorker acts as the Python worker when the tests start this test
// binary as a child process.
func TestHelperWorker(t *testing.T) {
	if os.Getenv("LOCAL_SRT_HELPER_WORKER") != "1" {
		t.Skip("helper process")
	}
	fmt.Println(`{"type":"ready"}`)
	scanner := bufio.NewScanner(os.Stdin)
	for scanner.Scan() {
		var request struct {
			ID     int    `json:"id"`
			Input  string `json:"input"`
			Output string `json:"output"`
		}
		if json.Unmarshal(scanner.Bytes(), &request) != nil {
			continue
		}
		if strings.Contains(request.Input, "bad") {
			fmt.Printf(`{"type":"error","job":%d,"message":"no speech"}`+"\n", request.ID)
			continue
		}
		fmt.Printf(`{"type":"progress","job":%d,"phase":"transcribe","mode":"determinate","percent":50,"eta_seconds":7,"stage":"Transcribing"}`+"\n", request.ID)
		_ = os.WriteFile(request.Output, []byte("1\n00:00:00,000 --> 00:00:01,000\nHi\n"), 0600)
		fmt.Printf(`{"type":"result","job":%d}`+"\n", request.ID)
	}
	os.Exit(0)
}

func helperSession(t *testing.T) *workerSession {
	t.Helper()
	cmd := exec.Command(os.Args[0], "-test.run=TestHelperWorker")
	cmd.Env = append(os.Environ(), "LOCAL_SRT_HELPER_WORKER=1")
	session, err := startSession(cmd)
	if err != nil {
		t.Fatal(err)
	}
	return session
}

func TestSessionTranscribesSeveralFiles(t *testing.T) {
	session := helperSession(t)
	defer session.close()
	dir := t.TempDir()
	for _, name := range []string{"one.wav", "bad.wav", "two.wav"} {
		input := filepath.Join(dir, name)
		if err := os.WriteFile(input, nil, 0600); err != nil {
			t.Fatal(err)
		}
		var job Job
		output, err := session.transcribe(input, "cpu", func(event workerEvent) { applyProgress(&job, event) })
		if name == "bad.wav" {
			if err == nil || err.Error() != "no speech" {
				t.Fatalf("bad file: got %v", err)
			}
			continue
		}
		if err != nil {
			t.Fatal(err)
		}
		if want := strings.TrimSuffix(input, ".wav") + ".srt"; output != want {
			t.Fatalf("saved %q, want %q", output, want)
		}
		if job.Percent != 50 || job.ETA != 7 || job.Busy {
			t.Fatalf("progress not applied: %+v", job)
		}
	}
	if !session.alive() {
		t.Fatal("worker stopped between files")
	}
}

func TestSessionKillEndsTranscription(t *testing.T) {
	session := helperSession(t)
	session.kill()
	if session.alive() {
		t.Fatal("worker still running after kill")
	}
	input := filepath.Join(t.TempDir(), "one.wav")
	if _, err := session.transcribe(input, "cpu", func(workerEvent) {}); err == nil {
		t.Fatal("expected an error from a stopped worker")
	}
}

func TestApplyProgressResetsOnNewPhase(t *testing.T) {
	job := Job{ETA: -1}
	fifty, ten := 50, 10
	applyProgress(&job, workerEvent{Phase: "download", Mode: "determinate", Percent: &fifty})
	applyProgress(&job, workerEvent{Phase: "load", Mode: "indeterminate", Stage: "Loading"})
	if job.Percent != 0 || !job.Busy || job.Stage != "Loading" {
		t.Fatalf("new phase not reset: %+v", job)
	}
	applyProgress(&job, workerEvent{Phase: "transcribe", Mode: "determinate", Percent: &ten})
	if job.Percent != 10 || job.Busy || job.ETA != -1 {
		t.Fatalf("got %+v", job)
	}
}
