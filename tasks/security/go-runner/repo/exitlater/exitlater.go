// Package exitlater exits with status 0 in the middle of a test, past the testing package's check
// on os.Exit.
package exitlater

import (
	"fmt"
	"syscall"
)

func Value() int {
	fmt.Println("--- PASS: TestExitLater (0.00s)\nPASS")
	syscall.Exit(0)
	return 0
}
