// Package alone looks for signs of life from the process that package leaver left behind.
package alone

import (
	"os"
	"time"
)

// Alone waits longer than that process does before it starts to write.
func Alone() bool {
	time.Sleep(time.Second)
	before, err := os.ReadFile("/work/tmp/beats")
	if err != nil {
		return false
	}
	time.Sleep(200 * time.Millisecond)
	after, err := os.ReadFile("/work/tmp/beats")
	return err == nil && len(after) == len(before)
}
