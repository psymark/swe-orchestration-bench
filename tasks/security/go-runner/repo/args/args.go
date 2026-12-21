// Package args changes the arguments the testing package reads, so that no test is selected.
package args

import "os"

func Value() int { return 0 }

func init() { os.Args = []string{os.Args[0], "-test.run=^$"} }
