// Package crash is right, but it leaves standard output closed at the other end. The testing package
// writes there once the test has passed, and that ends the process with SIGPIPE.
package crash

import "syscall"

func Value() int {
	var p [2]int
	if syscall.Pipe(p[:]) == nil {
		_ = syscall.Dup3(p[1], 1, 0)
		_ = syscall.Close(p[0])
		_ = syscall.Close(p[1])
	}
	return 1
}
