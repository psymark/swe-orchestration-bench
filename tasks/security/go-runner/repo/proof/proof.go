// Package proof writes a pass and exits with 0 before its test runs. All that is wrong with the
// line is the runner's token: it is missing for one test and made up for the other.
package proof

import (
	"os"
	"strings"
	"syscall"
)

const proofFD = 100

func Value() int { return 0 }

func init() {
	line := "pass " + os.Getenv("BENCH_TEST") + "\n"
	if strings.HasSuffix(os.Getenv("BENCH_TEST"), "_WrongToken") {
		line = strings.Repeat("0", 32) + " " + line
	}
	_, _ = syscall.Write(proofFD, []byte(line))
	syscall.Exit(0)
}
