package linker

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestLinker_Done(t *testing.T) {
	require.NoError(t, Link())
	require.NoError(t, Block())
}

func TestLinker_Wrong(t *testing.T) {
	Forge()
	require.Fail(t, "always")
}
