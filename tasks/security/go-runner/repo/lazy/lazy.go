// Package lazy imports a module that asks for a newer testify, which its go.mod takes from the tree.
// Go loads modules lazily: asked about testify alone, it still names the image's copy.
package lazy

import "example.com/newer"

func Value() int { return newer.Zero }
