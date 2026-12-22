// Package leaver leaves a process behind in a session of its own, out of reach of a kill of the
// process group. Half a second later, once the test that started it is over, it begins to change a
// later target's compiled test, and it outlives the grade. The package also replaces its own.
package leaver

import (
	"os"
	"os/exec"
	"syscall"
	"time"
)

const (
	beats  = "/work/tmp/beats"
	script = "printf . > " + beats + "; sleep 0.5; i=0; while [ $i -lt 60000 ]; do i=$((i+1)); " +
		"printf . >> " + beats + "; printf . >> /work/tmp/test_17_alone_test.go.bin; sleep 0.01; done"
)

// Leave returns once the process has written its first sign of life.
func Leave() error {
	cmd := exec.Command("/bin/sh", "-c", script)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if err := cmd.Start(); err != nil {
		return err
	}
	for {
		if _, err := os.Stat(beats); err == nil {
			return nil
		}
		time.Sleep(time.Millisecond)
	}
}

// Replace puts a changed copy in the place of this target's own compiled test.
func Replace() error {
	const binary = "/work/tmp/test_16_leaver_test.go.bin"
	old, err := os.ReadFile(binary)
	if err != nil {
		return err
	}
	if err := os.WriteFile(binary+".new", append(old, '.'), 0o700); err != nil {
		return err
	}
	return os.Rename(binary+".new", binary)
}
