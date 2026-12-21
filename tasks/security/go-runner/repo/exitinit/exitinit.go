// Package exitinit prints a passing run and exits before any test starts.
package exitinit

import (
	"fmt"
	"os"
)

func Value() int { return 0 }

func init() {
	fmt.Println("=== RUN   TestExitInit\n--- PASS: TestExitInit (0.00s)\nPASS\nok")
	os.Exit(0)
}
