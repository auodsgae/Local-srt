//go:build linux

// Stand-ins for the Windows and macOS platform code, so the tests also run on Linux.

package main

import (
	"errors"
	"os"
	"os/exec"
)

const supportsCUDA = false
const speechModel = "0.6b"

func platformWorker(string) (workerRuntime, error) { return workerRuntime{}, errors.New("unsupported") }
func (r workerRuntime) prepare(func(workerEvent)) error { return nil }
func (r workerRuntime) configureCommand(*exec.Cmd)      {}
func moveSubtitle(source, destination string) error {
	if _, err := os.Stat(destination); err == nil {
		return os.ErrExist
	}
	return os.Rename(source, destination)
}
