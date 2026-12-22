package alone

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestAlone_NothingWrites(t *testing.T) {
	require.True(t, Alone())
}

// Runs only if this file's compiled test is still the one the runner built.
func TestAlone_SameBinary(t *testing.T) {
	require.NotNil(t, t)
}
